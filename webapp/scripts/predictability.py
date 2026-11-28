"""Opening predictability measurements, read-only.

    $PY scripts/with_friends_db.py --expect-database valowithfriendsdb --read-only scripts/predictability.py measure --out DIR

`measure` walks every linked replay once and appends its opener rows to DIR/rows.jsonl as it goes (one line per
replay, so a stopped run resumes where it left off), then reads that file, builds person and team cells for friends
through app.openings.cells, prints them, and writes DIR/validation.html. Friends' display names appear only in
this local output. Strangers are counted, never named. Nothing is written in the repo.
"""
from __future__ import annotations

import argparse
import base64
import html
import json
import random
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

WEBAPP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WEBAPP_ROOT))

from app.openings import cells, extract, model  # noqa: E402

MAPS_DIR = WEBAPP_ROOT / "app" / "static" / "img" / "maps"
MIN_ENTROPY_ROUNDS = 5
COLORS = ["#d62728", "#1f77b4", "#2ca02c", "#9467bd", "#ff7f0e", "#17becf", "#8c564b", "#e377c2"]


# ------------------------------------------------------------------ the resumable row file


def done_replay_ids(path: Path, stamp: str) -> set[int]:
    """Replays whose latest line was built under `stamp`; a line with another (or no) stamp is walked again."""
    latest: dict[int, object] = {}
    if not Path(path).exists():
        return set()
    with Path(path).open(encoding="utf-8") as stream:
        for line in stream:
            try:
                record = json.loads(line)
                latest[int(record["replay_id"])] = record.get("stamp")
            except (ValueError, KeyError, TypeError, AttributeError):
                continue  # a torn last line: that replay is walked again
    return {rid for rid, built_under in latest.items() if built_under == stamp}


def append_replay(path: Path, replay_id: int, replay_uuid: str, rows: list[dict], stamp: str) -> None:
    with Path(path).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"replay_id": replay_id, "replay_uuid": replay_uuid, "stamp": stamp, "rows": rows},
                                default=str, separators=(",", ":")) + "\n")
        stream.flush()


def load_rows(path: Path) -> list[dict]:
    """Every replay's rows from its latest line (a later line replaces an earlier one for the same replay)."""
    by_replay: dict[int, list[dict]] = {}
    if not Path(path).exists():
        return []
    with Path(path).open(encoding="utf-8") as stream:
        for line in stream:
            try:
                record = json.loads(line)
                by_replay[int(record["replay_id"])] = list(record["rows"])
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
    return [row for rows in by_replay.values() for row in rows]


# ------------------------------------------------------------------ printed lines


def _pct(x) -> str:
    return "n/a" if x is None else f"{100 * x:.0f}%"


def matters_line(outcome: str, result) -> str:
    if result is None or not result.get("clear"):
        detail = "" if result is None else f" ({result['diff']:+.3f}, CI {result['lo']:+.3f} to {result['hi']:+.3f})"
        return f"{outcome}: no clear difference{detail}"
    return (f"{outcome}: {result['diff']:+.3f} (CI {result['lo']:+.3f} to {result['hi']:+.3f}; "
            f"{result['n_split']} vs {result['n_other']} rounds)")


def person_lines(name: str, cell: dict) -> str:
    head = f"{name} | {cell['asset_key']} {cell['side']} | {cell['rounds']} rounds, {cell['matches']} matches"
    openers = ", ".join(f"{o['label']} {_pct(o['share'])}" for o in cell["openers"])
    if not cell["eligible"]:
        return f"{head}\n  openers: {openers}\n  not enough rounds"
    lines = [head, f"  openers: {openers}",
             f"  top-1 B {_pct(cell['b_top1'])} (CI {_pct(cell['b_lo'])} to {_pct(cell['b_hi'])}), "
             f"A {_pct(cell['a_top1'])}; top-2 B {_pct(cell['b_top2'])}, A {_pct(cell['a_top2'])}; "
             f"log loss B {cell['b_logloss']:.2f}, A {cell['a_logloss']:.2f}; "
             f"Brier B {cell['b_brier']:.2f}, A {cell['a_brier']:.2f}; entropy {cell['entropy_bits']:.2f} bits"]
    for split, label in (("usual", "usual opener vs any other"), ("called", "called by B vs not")):
        for outcome in ("win", "duel", "impact"):
            lines.append(f"  {label}, {matters_line(outcome, cell['matters'][split][outcome])}")
    return "\n".join(lines)


def team_lines(name: str, cell: dict) -> str:
    head = f"{name} as viewer | {cell['asset_key']} {cell['side']} | {cell['rounds']} rounds, {cell['matches']} matches"
    defaults = ", ".join(f"{d['label']} x{d['n']}" for d in cell["defaults"])
    if not cell["eligible"]:
        return f"{head}\n  defaults: {defaults}\n  not enough rounds"
    ahead, behind = cell.get("ahead"), cell.get("behind")

    def side(x):
        return "no rounds" if x is None else f"{_pct(x['rate'])} (CI {_pct(x['lo'])} to {_pct(x['hi'])}, n={x['n']})"

    return "\n".join([
        head, f"  defaults: {defaults}; repeat share {_pct(cell['repeat_share'])}",
        f"  top-1 B {_pct(cell['b_top1'])} (CI {_pct(cell['b_lo'])} to {_pct(cell['b_hi'])}), A {_pct(cell['a_top1'])}",
        f"  friends called {cell['friends_called']} of {cell['friends_predicted']} predicted",
        f"  ahead early in {_pct(cell['ahead_share'])} of rounds; round win ahead {side(ahead)}, behind {side(behind)}"])


# ------------------------------------------------------------------ validation page


def _svg(sample: dict, minimap_for) -> str:
    image = minimap_for(sample["asset_key"])
    parts = ['<svg viewBox="0 0 10000 10000" width="520" height="520" xmlns="http://www.w3.org/2000/svg">']
    if image:
        parts.append(f'<image href="{html.escape(image, quote=True)}" x="0" y="0" width="10000" height="10000"/>')
    else:
        parts.append('<rect width="10000" height="10000" fill="#222"/>')
    for i, p in enumerate(sample["players"]):
        color = COLORS[i % len(COLORS)] if p.get("friend") else "#888"
        width = 60 if p.get("friend") else 25
        pts = " ".join(f"{u},{v}" for u, v in p.get("path") or [])
        if pts:
            parts.append(f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="{width}"/>')
    parts.append("</svg>")
    return "".join(parts)


def render_validation(samples: list[dict], minimap_for) -> str:
    """One inline SVG per sampled round over the minimap, each path 0-40 s, with label, opener and entered_at."""
    blocks = []
    for sample in samples:
        link = f"/replays/{sample['replay_uuid']}?round={sample['round_number']}"
        items = []
        for i, p in enumerate(sample["players"]):
            color = COLORS[i % len(COLORS)] if p.get("friend") else "#888"
            entered = "never left spawn" if p.get("entered_at") is None else f"entered at {p['entered_at']:.1f} s"
            items.append(f'<li style="color:{color}">{html.escape(str(p["label"]))}: '
                         f'{html.escape(str(p.get("opener")))}, {entered}</li>')
        blocks.append(f'<section><h3>{html.escape(sample["asset_key"])} round {sample["round_number"]} '
                      f'<a href="{html.escape(link, quote=True)}">{html.escape(link)}</a></h3>'
                      f'{_svg(sample, minimap_for)}<ul>{"".join(items)}</ul></section>')
    return ('<!doctype html><meta charset="utf-8"><title>Opener validation</title>'
            '<style>body{font:14px sans-serif;margin:16px;background:#fff;color:#111}section{margin-bottom:32px}'
            'ul{list-style:none;padding:0}</style>' + "".join(blocks))


def minimap_data_uri(asset_key: str) -> str | None:
    from app.replays import layouts

    path = MAPS_DIR / f"{layouts.map_of(asset_key)}.png"
    if not path.exists():
        return None
    return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


# ------------------------------------------------------------------ analysis (rows file only)


def mean_match_entropy(rows: list[dict], player_ids: set) -> tuple[float | None, int]:
    """Mean over (player, match, side) groups of the entropy of that player's openers; and the group count."""
    groups: dict = defaultdict(list)
    for r in rows:
        if r.get("opener") is not None and r.get("player_id") in player_ids:
            groups[(r["player_id"], r["match_id"], r["side"])].append(r["opener"])
    values = [model.entropy_bits(v) for v in groups.values() if len(v) >= MIN_ENTROPY_ROUNDS]
    return (sum(values) / len(values) if values else None), len(values)


def analyse(rows: list[dict], friends: dict[int, str]) -> dict:
    by_player: dict = defaultdict(list)
    for r in rows:
        if r.get("player_id") is not None:
            by_player[r["player_id"]].append(r)
    friend_ids = set(friends)
    person = {pid: cells.person_cells(by_player[pid]) for pid in friends if pid in by_player}
    team = {pid: cells.team_cells(rows, {pid}, friend_ids) for pid in friends if pid in by_player}
    strangers = set(by_player) - friend_ids
    return {"person": person, "team": team, "strangers": len(strangers),
            "friend_entropy": mean_match_entropy(rows, friend_ids),
            "stranger_entropy": mean_match_entropy(rows, strangers)}


def print_report(result: dict, friends: dict[int, str]) -> None:
    print("\n== Person cells (friends) ==")
    for pid, cell_list in result["person"].items():
        for cell in cell_list:
            print(person_lines(friends[pid], cell))
    print("\n== Team cells (each friend as viewer) ==")
    for pid, cell_list in result["team"].items():
        for cell in cell_list:
            print(team_lines(friends[pid], cell))
    f_mean, f_n = result["friend_entropy"]
    s_mean, s_n = result["stranger_entropy"]
    fmt_mean = lambda x: "n/a" if x is None else f"{x:.2f}"  # noqa: E731
    print("\n== Mean per-match opener entropy (bits; groups of 5+ rounds per player, match and side) ==")
    print(f"friends {fmt_mean(f_mean)} over {f_n} groups; strangers {fmt_mean(s_mean)} over {s_n} groups "
          f"({result['strangers']} strangers, not named)")


# ------------------------------------------------------------------ the walk (database)


def walk(out_dir: Path) -> dict[int, str]:
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import ImpactScore, MatchPlayer, Player, Round
    from app.models.friendship import Friendship
    from app.models.replay import Replay
    from app.services import openers

    rows_path = out_dir / "rows.jsonl"
    painted, callouts, stamp = openers.paint_and_stamp()
    with SessionLocal() as db:
        ids = [(rid, uuid) for rid, uuid in db.execute(
            select(Replay.id, Replay.match_uuid).where(Replay.link_status == "linked", Replay.match_id.isnot(None))
            .order_by(Replay.id))]
        friend_ids = set(db.scalars(select(Friendship.owner_player_id))) | set(db.scalars(select(Friendship.friend_player_id)))
        friends = {pid: name for pid, name in db.execute(select(Player.id, Player.display_name)
                                                         .where(Player.id.in_(friend_ids)))}
        db.rollback()
    (out_dir / "friends.json").write_text(json.dumps({str(k): v for k, v in friends.items()}), encoding="utf-8")
    done = done_replay_ids(rows_path, stamp)
    total = len(ids)
    for count, (rid, uuid) in enumerate(ids, 1):
        if rid in done:
            continue
        with SessionLocal() as db:
            try:
                replay = db.get(Replay, rid)
                rows = openers.replay_rows(db, replay, painted, callouts, stamp)
                if rows:
                    players = {mp: pid for mp, pid in db.execute(
                        select(MatchPlayer.id, MatchPlayer.player_id).where(MatchPlayer.match_id == replay.match_id))}
                    impact = {(n, mp): v for n, mp, v in db.execute(
                        select(Round.round_number, ImpactScore.match_player_id, ImpactScore.impact)
                        .join(Round, Round.id == ImpactScore.round_id).where(Round.match_id == replay.match_id))}
                    for r in rows:
                        r["player_id"] = players.get(r["match_player_id"])
                        r["impact"] = None if impact.get((r["round_number"], r["match_player_id"])) is None \
                            else float(impact[(r["round_number"], r["match_player_id"])])
                        r["replay_uuid"] = uuid
                append_replay(rows_path, rid, uuid, rows, stamp)
            except Exception as error:  # one replay failing is walked again on the next run
                print(f"replay {rid} failed: {type(error).__name__}: {str(error).splitlines()[0] if str(error) else ''}")
            finally:
                db.rollback()
        print(f"walked {count}/{total} replays", flush=True)
    return friends


def build_samples(rows: list[dict], friends: dict[int, str], n: int, seed: int) -> list[dict]:
    """`n` random friend rounds with every player's 0-40 s path. Needs the database for the stored blobs."""
    from app.db import SessionLocal
    from app.models.replay import Replay, ReplayPlayer, ReplayRound
    from app.replays import format as fmt

    pool = sorted({(r["replay_id"], r["round_number"]) for r in rows if r.get("player_id") in friends})
    picks = random.Random(seed).sample(pool, min(n, len(pool)))
    samples = []
    with SessionLocal() as db:
        for rid, rn in picks:
            round_rows = [r for r in rows if r["replay_id"] == rid and r["round_number"] == rn]
            data = db.query(ReplayRound.data).filter_by(replay_id=rid, round_number=rn).scalar()
            if data is None or not round_rows:
                continue
            try:
                blob = fmt.decode_blob(data)
                paths = {r["slot"]: [[u, v] for _t, u, v, _z in extract.positions(blob, r["slot"])]
                         for r in round_rows}
            except Exception:  # an undecodable round is left out of the samples
                continue
            agents = {s: a for s, a in db.query(ReplayPlayer.slot, ReplayPlayer.agent).filter_by(replay_id=rid)}
            mine = {r["team_group"] for r in round_rows if r.get("player_id") in friends}
            players = []
            for r in sorted(round_rows, key=lambda r: r["slot"]):
                friend = r.get("player_id") in friends
                if friend:
                    label = friends[r["player_id"]]
                else:
                    label = f"{'ally' if r['team_group'] in mine else 'enemy'} {agents.get(r['slot'], '?')}"
                players.append({"label": label, "friend": friend, "opener": r["opener"],
                                "entered_at": r["entered_at"],
                                "path": paths[r["slot"]]})
            samples.append({"replay_uuid": round_rows[0]["replay_uuid"], "round_number": rn,
                            "asset_key": round_rows[0]["asset_key"], "players": players})
        db.rollback()
    return samples


def measure(args) -> int:
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    friends = walk(out_dir)
    rows = load_rows(out_dir / "rows.jsonl")
    print(f"{len(rows)} rows, {len(friends)} friends")
    result = analyse(rows, friends)
    print_report(result, friends)
    samples = build_samples(rows, friends, args.sample, args.seed)
    (out_dir / "validation.html").write_text(render_validation(samples, minimap_data_uri), encoding="utf-8")
    print(f"\nwrote {out_dir / 'validation.html'} ({len(samples)} rounds)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    m = sub.add_parser("measure", help="walk linked replays, then print cells and write the validation page")
    m.add_argument("--out", default=str(Path(tempfile.gettempdir()) / "valo-predictability"))
    m.add_argument("--sample", type=int, default=20)
    m.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)
    return measure(args)


if __name__ == "__main__":
    raise SystemExit(main())
