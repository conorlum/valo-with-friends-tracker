"""Writes and publishes a trend report: what one player does across their last 5 to 10 coached matches.

    $PY scripts/with_friends_db.py --expect-database valowithfriendsdb scripts/coach_trends.py "<player>" ["<player>" ...] [--matches N] [--dry-run | --prompt-only]
    $PY scripts/with_friends_db.py --expect-database valowithfriendsdb scripts/coach_trends.py "<player>" --store-payload FILE

The match set is the player's N newest matches (default 5, at least 5, at most 10) that have a linked replay and a
single-match report for that player, numbered 1..N from oldest to newest. A player with fewer than N refuses the
whole batch before anything is read or called. The model, effort, tools and environment are coach_report's
(`claude_call`); nothing here changes them. Several players run one after another, never at once; one player's
failure leaves the others alone, and the exit is 1 when any failed. `--dry-run` prints the payload and stores
nothing. `--prompt-only` writes prompt.txt and brief.json to the run directory, prints their sizes and calls no
model. Exits 2 when refused, 1 when a run failed. A trend that still fails the checker after its one repair is
dropped and listed, never published. `--store-payload FILE` stores a payload an earlier run wrote (a failed store
or a reviewed dry run) for exactly one rostered player: no model call, no snapshot read; the payload must be a
cross_match one whose matches each have a linked replay the player played in, and must pass the same validation as
a fresh run; any refusal exits 2 and stores nothing.

Run directory: <temp>/valo-coach/trends-p<player id>."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

WEBAPP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WEBAPP_ROOT))

MIN_MATCHES, MAX_MATCHES = 5, 10


def resolve_players(db, names: list[str]) -> list[tuple[int, str]]:
    """Each name to (player id, display name). An unknown or ambiguous name, or a player named twice, is a
    ValueError: the whole batch is refused."""
    from sqlalchemy import func

    from app.models import Player

    out, seen = [], set()
    for name in names:
        found = db.query(Player.id, Player.display_name).filter(
            func.lower(Player.display_name) == name.strip().lower()).all()
        if len(found) != 1:
            raise ValueError(f"{name!r} is not exactly one known player ({len(found)} found)")
        if found[0][0] in seen:
            raise ValueError(f"player {name!r} was requested more than once")
        seen.add(found[0][0])
        out.append((found[0][0], found[0][1]))
    return out


def oldest_first(replays: list[dict]) -> list[dict]:
    """coached_replays gives newest first; the trend numbers them 1..N oldest to newest (ties by match id)."""
    return sorted(replays, key=lambda r: (r["played_at"] is not None, r["played_at"] or datetime.min, r["match_id"]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("players", nargs="+", metavar="player")
    parser.add_argument("--matches", type=int, default=MIN_MATCHES)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--prompt-only", action="store_true",
                      help="write prompt.txt and brief.json to the run directory and stop; no model is called")
    mode.add_argument("--store-payload", metavar="FILE",
                      help="store a payload written by an earlier run (a failed store or a reviewed dry run): "
                           "no model call, no snapshot read; one player")
    args = parser.parse_args(argv)
    from app.coach import playbook
    from app.db import SessionLocal
    from app.services import coach
    from scripts import coach_report
    from scripts.coach_store_report import on_roster

    off = [name for name in args.players if not on_roster(name)]
    if off:     # before any database, model or run-directory work: the whole batch
        print(f"refused: not on the roster (scripts/tracked_players.json): {', '.join(off)}", file=sys.stderr)
        return 2
    if args.store_payload:
        return store_payload(args)
    if not MIN_MATCHES <= args.matches <= MAX_MATCHES:
        print(f"refused: --matches must be from {MIN_MATCHES} to {MAX_MATCHES}", file=sys.stderr)
        return 2
    if not args.prompt_only and coach_report.find_claude() is None:
        print("refused: the claude command is not on PATH", file=sys.stderr)
        return 2
    n = args.matches
    with SessionLocal() as db:
        try:
            book = playbook.load()
            resolved = resolve_players(db, args.players)
        except ValueError as error:
            print(f"refused: {error}", file=sys.stderr)
            return 2
        # Every player's match set is counted before anything is read or called: one short player refuses all.
        found = [(pid, name, coach.coached_replays(db, pid, n)) for pid, name in resolved]
    short = [(name, len(replays)) for _, name, replays in found if len(replays) < n]
    if short:
        for name, count in short:
            print(f"refused: {name} has {count} coached replays; a trend needs at least {n}", file=sys.stderr)
        return 2
    if len(found) == 1:
        return run_player(args, book, *found[0])
    print(f"trends for {len(found)} players, one at a time: {', '.join(name for _, name, _ in found)}", flush=True)
    failed = []
    for at, entry in enumerate(found, start=1):
        name = entry[1]
        print(f"\n== {at} of {len(found)}: {name} ==", flush=True)
        try:
            code = run_player(args, book, *entry)
        except SystemExit as stop:      # a helper's refusal: that player's failure, not the batch's
            print(stop, file=sys.stderr)
            code = stop.code if isinstance(stop.code, int) else 1
        except Exception:      # noqa: BLE001 - one player's crash must not cost the others their runs
            traceback.print_exc()
            code = 1
        if code != 0:
            print(f"== {name}: FAILED (exit {code}) ==", flush=True)
            failed.append(name)
    print(f"\n{len(found) - len(failed)} of {len(found)} runs succeeded"
          + (f"; failed: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


def store_command(name: str, payload_path) -> str:
    return f'coach-trends "{name}" --store-payload "{payload_path}"'


def store_payload(args) -> int:
    """`--store-payload FILE`: stores a payload an earlier run wrote. Roster check (done by the caller), one
    player, the payload's kind, player and matches resolved, `validate_trend_payload`, then the store. No
    model call and no snapshot read. Every refusal exits 2 and stores nothing."""
    import uuid as uuidlib

    from app.db import SessionLocal
    from app.models import MatchPlayer, Replay
    from app.services import coach

    def refuse(message: str) -> int:
        print(f"refused: {message}", file=sys.stderr)
        return 2

    if len(args.players) != 1:
        return refuse("--store-payload takes exactly one player name")
    try:
        payload = json.loads(Path(args.store_payload).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return refuse(f"cannot read the payload {args.store_payload}: {error}")
    if not isinstance(payload, dict) or payload.get("kind") != "cross_match":
        return refuse("the payload is not a cross_match (trend) payload")
    uuids = payload.get("matches")
    if not isinstance(uuids, list) or not uuids or not all(isinstance(u, str) for u in uuids):
        return refuse("the payload's matches must be a non-empty list of match uuids")
    try:
        canonical = [str(uuidlib.UUID(u)) for u in uuids]
    except ValueError as error:
        return refuse(f"the payload names a match that is not a uuid: {error}")
    with SessionLocal() as db:
        try:
            ((player_id, name),) = resolve_players(db, args.players)
        except ValueError as error:
            return refuse(str(error))
        match_ids = []
        for given, u in zip(uuids, canonical):
            row = (db.query(Replay.match_id).filter(Replay.match_uuid == u, Replay.match_id.isnot(None)).first())
            if row is None:
                return refuse(f"match {given} has no linked replay")
            played = db.query(MatchPlayer.id).filter(MatchPlayer.match_id == row[0],
                                                     MatchPlayer.player_id == player_id).first()
            if played is None:
                return refuse(f"{name} did not play in match {given}")
            match_ids.append(row[0])
        try:
            coach.validate_trend_payload(payload)
            if len(set(match_ids)) != len(match_ids):
                return refuse("the payload names the same match twice")
            version = coach.store_trend_report(db, player_id, match_ids, payload).version
        except coach.ReportError as error:
            db.rollback()
            return refuse(f"the payload is not valid: {error}")
    print(f"published version {version}: /players/{quote(name, safe='')}/coach")
    return 0


def run_player(args, book, player_id: int, name: str, newest_first: list[dict]) -> int:
    from app.coach import prompt, runner, snapshot, trends
    from app.db import SessionLocal
    from app.services import coach
    from scripts import _admin_client, coach_report

    replays = oldest_first(newest_first)
    n = len(replays)
    root = Path(tempfile.gettempdir()) / "valo-coach"
    run_dir = root / f"trends-p{player_id}"
    if run_dir.exists():
        if run_dir.resolve().parent != root.resolve():
            print(f"refused: {run_dir} is not directly under {root}", file=sys.stderr)
            return 2
        for file_name in ("payload.json", runner.REFUSED_PAYLOAD):
            stored_away = run_dir / file_name
            if stored_away.exists():       # a finished run whose store failed or was refused: never delete it
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                keep = root / f"trends-p{player_id}-{Path(file_name).stem}-{stamp}.json"
                shutil.move(str(stored_away), str(keep))
                print(f"an unstored report from an earlier run was moved to {keep}")
        shutil.rmtree(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)

    ask = (lambda: _admin_client.request_util_build(_admin_client.DEFAULT_SITE)) \
        if os.environ.get("REPLAY_ADMIN_TOKEN", "").strip() else None
    runs, digests = [], []
    try:
        with SessionLocal() as db:
            data = [snapshot.read(db, r["uuid"], ask=ask) for r in replays]
            hints = coach.trend_hints(db, player_id, [r["match_id"] for r in replays])
        for k, (r, one) in enumerate(zip(replays, data), start=1):
            run, digest = trends.prepare_match(run_dir, k, one, player_id, name)
            runs.append(run)
            digests.append(digest)
    except (ValueError, snapshot.SnapshotError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2
    brief = trends.trend_brief(name, digests, {k: hints[r["match_id"]] for k, r in enumerate(replays, start=1)}, n)
    trends.write_trend_q(run_dir, Path(sys.executable))
    if args.prompt_only:
        text = prompt.trend_prompt(book, brief, n)
        brief_text = json.dumps(brief, indent=1)
        (run_dir / "prompt.txt").write_text(text, encoding="utf-8")
        (run_dir / trends.BRIEF_FILE).write_text(brief_text, encoding="utf-8")
        print(f"{run_dir / 'prompt.txt'}\n{len(text)} characters, about {len(text) // 4} tokens")
        print(f"{run_dir / trends.BRIEF_FILE}\n{len(brief_text)} characters, about {len(brief_text) // 4} tokens")
        for digest in digests:
            size = len(json.dumps(digest))
            print(f"digest {digest['match']}: {size} characters, about {size // 4} tokens")
        return 0
    call = coach_report.claude_call(run_dir)
    usage_entry = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), "kind": "trend",
                   "matches": [run.uuid for run in runs], "player_id": player_id, "player": name,
                   "model": f"{coach_report.MODEL} ({coach_report.EFFORT})", "outcome": "failed",
                   "usage": call.usage}
    try:
        payload = runner.generate_trends(runs, run_dir, book, call, coach_report.MODEL, brief)
        usage_entry["outcome"] = "generated"
    except (runner.RunError, RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
        print(f"run failed: {error}; the run's files are in {run_dir}", file=sys.stderr)
        return 1
    finally:      # a failed run's calls cost the same: always recorded
        if call.usage["calls"]:
            coach_report.record_usage(run_dir, usage_entry)
            print(f"usage: {coach_report.usage_line(call.usage)}", flush=True)
    if call.denials:
        print(f"the model tried {call.denials} command(s) it is not allowed and was refused", file=sys.stderr)
    if call.models:
        payload["model"] = ", ".join(sorted(call.models))[:64]      # what the CLI says it actually used
    (run_dir / "payload.json").write_text(json.dumps(payload, indent=1), encoding="utf-8")
    for dropped in payload.get("dropped") or []:
        print(f"dropped: {dropped.get('title')!r}: {'; '.join(dropped.get('problems') or [])}", file=sys.stderr)
    for cut in payload.get("over_cap") or []:
        print(f"over the cap: {cut.get('polarity')} {cut.get('title')}", file=sys.stderr)
    if args.dry_run:
        print(json.dumps(payload, indent=1))
        print(f"to store it after review: {store_command(name, run_dir / 'payload.json')}", file=sys.stderr)
        return 0
    try:
        with SessionLocal() as db:
            version = coach.store_trend_report(db, player_id, [r["match_id"] for r in replays], payload).version
    except Exception as error:      # noqa: BLE001 - whatever the store raises, the report is still on disk
        print(f"the report was written but not stored: {error}\nIt is in {run_dir / 'payload.json'}; store it with "
              f"{store_command(name, run_dir / 'payload.json')}", file=sys.stderr)
        return 1
    print(f"published version {version}: /players/{quote(name, safe='')}/coach")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
