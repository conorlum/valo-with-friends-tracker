"""Spacing research over the public replays' cache; every writable path must be in system temp.

From webapp::

    python scripts/spacing.py run --limit 10 --jobs 2
    python scripts/spacing.py report
    python scripts/spacing.py agreement labels.json

run fetches (page, every round's blob and control.bin) through peek_probe's cache in one parent pool of four
threads, then workers read the cache only. Each worker writes <out>/matches/<uuid>.json as its match finishes; a
re-run skips a match whose file records no failed round (--fresh redoes all). Match files hold slots and player ids,
never names: run and report apply the roster labels (clutch_stats.labels) over every match file present, so a
stranger's number is the same across all outputs of one report. The report, deaths.csv, moves.csv and the label page
are rebuilt from the match files. report rebuilds them without fetching; agreement scores a labels.json exported
from label.html against <out>/label_items.json. The win model for the value section is the one clutch_review.py
export-win writes (default <temp>/valo-clutch/win_model.json); this script never reads the database.
Exit 1 when any replay or round failed.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
import multiprocessing
from pathlib import Path
import re
import sys
import tempfile

import numpy as np

WEBAPP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WEBAPP_ROOT))
sys.path.insert(0, str(WEBAPP_ROOT / "scripts"))

import clutch_measures as measures  # noqa: E402
import clutch_stats as stats  # noqa: E402
import spacing_label as label_page  # noqa: E402
import spacing_measures as sm  # noqa: E402
import spacing_moves as mv  # noqa: E402
import spacing_stats as ss  # noqa: E402
from app.control import engine, geometry  # noqa: E402
from app.replays import format as replay_format, player_state  # noqa: E402
from clutch_review import probe  # noqa: E402

DWELLS_S = mv.DWELLS_S
LOOKBACKS_S = mv.LOOKBACKS_S
REPLAY_STATUSES = ("measured", "skipped_unlinked", "failed")
ROUND_STATUSES = ("measured", "skipped_unlinked", "skipped_no_winner", "failed")
PLANT_MATCH_S = 0.05                # a plant attempt that stops this close to the planted time is that plant
TEMP = Path(tempfile.gettempdir())
_WORLDS: dict = {}


# --- small helpers ---------------------------------------------------------------------------------------------

def _key(k):
    if isinstance(k, (tuple, list)):
        return "-".join(str(x) for x in k)
    return str(k)


def _jsonable(value):
    """Plain JSON data: dict keys become strings (a float key "5.0", a pair "a-b"), NaN and inf become None."""
    if isinstance(value, dict):
        return {_key(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=1) + "\n", encoding="utf-8")
    temporary.replace(path)


def _match_path(out, uuid):
    return Path(out) / "matches" / f"{uuid}.json"


def _read_stored(path):
    """The stored match file when it exists, is readable and records no failure; else None."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if data.get("status") == "failed" or any(r.get("status") == "failed" for r in (data.get("rounds") or {}).values()):
        return None
    return data


def _phase(plant_t, t):
    return "post_plant" if plant_t is not None and plant_t <= t else "pre_plant"


def _link(uuid, n, t):
    return f"/replays/{uuid}?round={n}&t={round(float(t), 2):g}"


def _planter(rnd, blob):
    """The slot that planted, or None. A real blob's planted spike row is {t, s, u, v} with no slot, so: the engine's
    Bomb util row's `by` (`rnd.planter`), else the player_state plant attempt [t, stop, slot] that stopped at the
    planted time (the nearest within PLANT_MATCH_S). None when the spike was never planted."""
    planted = mv._planted_at(blob)
    if planted is None:
        return None
    if rnd.planter is not None:
        return int(rnd.planter[1])
    best = None
    for entry in (blob.get("player_state") or {}).get("plants") or []:
        attempt = player_state.plant_entry(entry)
        if attempt is None or attempt[1] is None:
            continue
        gap = abs(float(attempt[1]) - planted)
        if gap <= PLANT_MATCH_S and (best is None or gap < best[0]):
            best = (gap, int(attempt[2]))
    return None if best is None else best[1]


# --- the parent: fetching --------------------------------------------------------------------------------------

def _discover(args, pool):
    if args.uuids is not None:
        return sorted(set(args.uuids)), True
    try:
        raw = pool.submit(probe.fetch, probe.SITE + "/replays", args.cache).result()
        return sorted(set(re.findall(r"/replays/(" + probe.UUID_PATTERN + r")", probe._text(raw)))), True
    except Exception as exc:
        print(f"discovery: {probe._error(exc)}", file=sys.stderr)
        return [], False


def _fetch_matches(args, out):
    """The only network phase. Writes a file for an unlinked or failed page; returns tasks for the workers."""
    tasks, ok = [], True
    with ThreadPoolExecutor(max_workers=4) as pool:
        uuids, ok = _discover(args, pool)
        fetch = lambda url: probe.fetch(url, args.cache)  # noqa: E731
        linked, i = 0, 0
        while i < len(uuids) and (args.limit is None or linked < args.limit):
            size = 8 if args.limit is None else max(1, args.limit - linked)
            chunk = []
            while i < len(uuids) and len(chunk) < size and (args.limit is None or linked + len(chunk) < args.limit):
                uuid = uuids[i]
                i += 1
                stored = None if args.fresh else _read_stored(_match_path(out, uuid))
                if stored is not None:
                    linked += stored.get("status") == "measured"
                    continue
                chunk.append(uuid)
            pages = {u: pool.submit(probe.page_data, u, fetch) for u in chunk}
            fetches, chunk_tasks = {}, []
            for uuid, future in pages.items():
                numbers = []
                try:
                    ctx = future.result()
                    numbers = sorted({int(n) for n in ctx["match"].get("rounds", [])} | {int(n) for n in ctx["rounds"]})
                    if not ctx["players"] or ctx["match"].get("linked") is False:
                        _write_json(_match_path(out, uuid), {
                            "uuid": uuid, "status": "skipped_unlinked",
                            "rounds": {str(n): {"status": "skipped_unlinked"} for n in numbers}})
                        continue
                    if any(str(n) not in ctx["rounds"] for n in numbers):
                        raise ValueError("missing linked round metadata")
                    ctx["match"]["uuid"] = uuid
                    stats.labels([ctx], ())
                except Exception as exc:
                    error = probe._error(exc)
                    print(f"{uuid}: {error}", file=sys.stderr)
                    _write_json(_match_path(out, uuid), {
                        "uuid": uuid, "status": "failed", "error": error,
                        "rounds": {str(n): {"status": "failed", "error": error} for n in numbers}})
                    continue
                linked += 1
                task = {"uuid": uuid, "cache": str(args.cache), "geometry_cache": str(args.geometry_cache),
                        "out": str(out), "callouts": str(args.callouts), "regions": str(args.regions),
                        "rounds": [], "missing_control": [], "fetch_failed": {}}
                for n in numbers:
                    if ctx["rounds"][str(n)].get("db", {}).get("winner") not in ("team-1", "team-2"):
                        continue
                    fetches[uuid, n] = (
                        pool.submit(probe.fetch, f"{probe.SITE}/replays/{uuid}/{n}.json", args.cache),
                        pool.submit(probe.fetch, f"{probe.SITE}/replays/{uuid}/{n}/control.bin", args.cache))
                chunk_tasks.append((task, numbers))
            for task, numbers in chunk_tasks:
                for n in numbers:
                    if (task["uuid"], n) not in fetches:
                        continue
                    blob, control = fetches[task["uuid"], n]
                    try:
                        blob.result()
                        try:
                            control.result()
                        except probe.FetchError as exc:
                            if exc.status != 404:
                                raise
                            task["missing_control"].append(n)
                        task["rounds"].append(n)
                    except Exception as exc:
                        task["fetch_failed"][n] = probe._error(exc)
                tasks.append(task)
    return tasks, ok


# --- the workers -----------------------------------------------------------------------------------------------

def _world(task, map_name):
    """(geometry, Paths, regions, snapped callouts) of a map; built once per map per worker."""
    key = (task["geometry_cache"], task["callouts"], task["regions"], map_name)
    if key not in _WORLDS:
        geo = geometry.visibility(geometry.load_geometry(map_name), Path(task["geometry_cache"]))
        paths = sm.Paths(geo)
        callouts = json.loads(Path(task["callouts"]).read_text(encoding="utf-8"))
        regions, snapped = mv.region_map(map_name, geo, paths, callouts, mv.load_overrides(task["regions"]))
        _WORLDS[key] = (geo, paths, regions, snapped)
    return _WORLDS[key]


def _measure_round(task, ctx, n, blob, ctl):
    uuid, page = task["uuid"], ctx["rounds"][str(n)]
    map_name = blob["map"]
    geo, paths, regions, snapped = _world(task, map_name)
    roles = {int(s): side for s, side in measures.sides(ctx, n).items()}
    link = engine.ControlLink(sides=roles, db_deaths=tuple(map(tuple, measures.db_deaths(ctx, n))))
    rnd = engine.RoundInputs(blob, geo, link)
    match_id = ctx["match"]["match_id"]
    offset = ctx["match"].get("clock_offset") or 0
    winner = page["db"]["winner"]
    team_of = {g: ctx["match"]["side_to_team"].get(g) for g in set(rnd.team.values())}
    agents = {int(s): p["agent"] for s, p in ctx["players"].items()}
    t_start, t_decided = rnd.t_start, rnd.t_decided
    plant_t, planter = mv._planted_at(blob), _planter(rnd, blob)

    deaths = sm.deaths(rnd, blob, page.get("kills"), paths)
    for d in deaths:
        d.update(uuid=uuid, round=n, map=map_name, side=rnd.group_side.get(rnd.team[d["victim"]]),
                 phase=_phase(plant_t, d["t"]), link=_link(uuid, n, d["t"]),
                 victim_agent=agents.get(d["victim"]), killer_agent=agents.get(d["killer"]))

    spread = sm.spread(rnd, paths, t_start, t_decided)
    for row in spread:
        row.update(uuid=uuid, match_id=match_id, round=n, won=team_of.get(row["team"]) == winner)
    pairs = sm.pair_spacing(rnd, paths, t_start, t_decided)

    moves, sequences, by_group = [], [], {}
    for slot in sorted(rnd.team):
        group = rnd.team[slot]
        side = rnd.group_side.get(group)
        raw = mv.visits(rnd, geo, regions, slot, t_start, t_decided)
        for dwell in DWELLS_S:
            keep = mv.kept(raw, dwell)
            if dwell == ss.VALUE_DWELL_S and keep:
                sequences.append({"uuid": uuid, "round": n, "map": map_name, "side": side, "slot": slot,
                                  "sequence": mv.sequence(keep)})
            for move in mv.moves(keep, raw):
                trig = mv.trigger(rnd, ctl, blob, regions, geo, move, slot)
                timing = mv.timing(rnd, blob, regions, geo, move, trig[LOOKBACKS_S[-1]]["t"], plant_t)
                row = {**move, **timing, "uuid": uuid, "match_id": match_id, "round": n, "map": map_name,
                       "team": team_of.get(group), "side": side, "slot": slot, "agent": agents.get(slot),
                       "dwell": dwell, "link": _link(uuid, n, move["depart_t"]), "clock_offset": offset,
                       "t_plant": plant_t, "winner": winner, "phase": _phase(plant_t, move["depart_t"]),
                       "trigger": trig}
                moves.append(row)
                if dwell == ss.VALUE_DWELL_S:
                    by_group.setdefault(group, []).append(row)

    stayed = []
    if plant_t is not None and planter is not None:
        defenders = [s for s, g in rnd.team.items() if rnd.group_side.get(g) == "defense"]
        stayed = mv.stayed_while_other_fell(rnd, blob, regions, geo, plant_t, planter, defenders)

    samples = mv.value_samples(rnd, plant_t, by_group, rnd.group_side, t_start, t_decided)
    for s in samples:
        s.update(uuid=uuid, round=n, match_id=match_id, clock_offset=offset, winner=winner,
                 team=team_of.get(s["team"]))

    return _jsonable({
        "status": "measured", "map": map_name, "winner": winner, "plant_t": plant_t,
        "sides": {s: roles.get(s) for s in sorted(rnd.team)}, "deaths": deaths, "spread": spread, "pairs": pairs,
        "moves": moves, "sequences": sequences, "stayed": stayed, "value_samples": samples,
        "snapped_callouts": snapped, "coverage": {"control": ctl is not None}})


def compute_match(task):
    """Spawn-safe worker. Reads the cache only; writes <out>/matches/<uuid>.json; a failed round stops no sibling."""
    uuid, cache, out = task["uuid"], Path(task["cache"]), Path(task["out"])
    try:
        ctx = probe.page_data(uuid, lambda url: probe._read_cache(url, cache))
        ctx["match"]["uuid"] = uuid
        match = {"uuid": uuid, "match_id": ctx["match"]["match_id"], "clock_offset": ctx["match"].get("clock_offset") or 0,
                 "status": "measured",
                 "players": {str(s): {"player_id": p["player_id"], "agent": p["agent"], "team": p.get("team"),
                                      "side": p["side"]} for s, p in sorted(ctx["players"].items())},
                 "rounds": {}}
        numbers = sorted(int(n) for n in ctx["rounds"])
    except Exception as exc:
        error = probe._error(exc)
        print(f"{uuid}: {error}", file=sys.stderr)
        _write_json(_match_path(out, uuid), {"uuid": uuid, "status": "failed", "error": error, "rounds": {}})
        return {"uuid": uuid, "status": "failed"}
    for n in numbers:
        if ctx["rounds"][str(n)].get("db", {}).get("winner") not in ("team-1", "team-2"):
            match["rounds"][str(n)] = {"status": "skipped_no_winner"}
            continue
        try:
            if n in task["fetch_failed"]:
                raise RuntimeError(task["fetch_failed"][n])
            raw = probe._read_cache(f"{probe.SITE}/replays/{uuid}/{n}.json", cache)
            blob = json.loads(raw) if raw.startswith(b"{") else replay_format.decode_blob(raw)
            ctl = None
            if n not in task["missing_control"]:
                ctl = measures.ControlRound(probe._read_cache(f"{probe.SITE}/replays/{uuid}/{n}/control.bin", cache))
            match["rounds"][str(n)] = _measure_round(task, ctx, n, blob, ctl)
        except Exception as exc:
            error = task["fetch_failed"].get(n) if n in task["fetch_failed"] else probe._error(exc)
            print(f"{uuid} round {n}: {error}", file=sys.stderr)
            match["rounds"][str(n)] = {"status": "failed", "error": error}
    if any(r["status"] == "failed" for r in match["rounds"].values()):
        match["status"] = "failed"
    _write_json(_match_path(out, uuid), match)
    for _geo, paths, _regions, _snapped in _WORLDS.values():
        paths.clear()
    return {"uuid": uuid, "status": match["status"]}


# --- the report ------------------------------------------------------------------------------------------------

def _read_matches(out):
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted((Path(out) / "matches").glob("*.json"))]


def _labels(matches, cache, friends):
    """Roster names or one number per stranger over every match file present (pages read from the cache only)."""
    contexts = []
    for m in matches:
        if not m.get("players"):
            continue
        try:
            ctx = probe.page_data(m["uuid"], lambda url: probe._read_cache(url, cache))
            ctx["match"]["uuid"] = m["uuid"]
        except Exception as exc:
            print(f"{m['uuid']}: labels without the page ({probe._error(exc)})", file=sys.stderr)
            ctx = {"match": {"uuid": m["uuid"]},
                   "players": {s: {"player_id": p["player_id"], "name": ""} for s, p in m["players"].items()}}
        contexts.append(ctx)
    return stats.labels(contexts, friends)


def _report(args, out):
    friends = json.loads(Path(args.friends).read_text(encoding="utf-8"))
    matches = _read_matches(out)
    labels = _labels(matches, args.cache, friends)
    model_path = Path(args.win_model)
    model = json.loads(model_path.read_text(encoding="utf-8")) if model_path.exists() else None

    deaths, spread_rows, spacing, moves, sequences, samples, stayed = [], [], [], [], [], [], []
    replay_status, round_status, without = [], [], 0
    snapped: dict[str, set] = {}
    for m in matches:
        failed = m["status"] == "failed" or any(r["status"] == "failed" for r in m["rounds"].values())
        replay_status.append({"uuid": m["uuid"], "status": "failed" if failed else m["status"],
                              **({"error": m["error"]} if m.get("error") else {})})
        for key in sorted(m["rounds"], key=int):
            r = m["rounds"][key]
            round_status.append({"uuid": m["uuid"], "round": int(key), "status": r["status"],
                                 **({"error": r["error"]} if r.get("error") else {})})
            if r["status"] != "measured":
                continue
            without += not (r.get("coverage") or {}).get("control")
            snapped.setdefault(str(r.get("map")), set()).update(r.get("snapped_callouts") or [])
            deaths += r["deaths"]
            spread_rows += r["spread"]
            spacing.append({"uuid": m["uuid"], "round": int(key), "pairs": r["pairs"]})
            moves += r["moves"]
            sequences += r["sequences"]
            samples += r["value_samples"]
            if r["stayed"]:
                stayed.append({"uuid": m["uuid"], "round": int(key), "slots": r["stayed"]})
    coverage = {"replays": {"discovered": len(replay_status),
                            **{s: sum(r["status"] == s for r in replay_status) for s in REPLAY_STATUSES}},
                "rounds": {"discovered": len(round_status),
                           **{s: sum(r["status"] == s for r in round_status) for s in ROUND_STATUSES}},
                "without_control": without, "replay_status": replay_status, "round_status": round_status}
    for kind in ("replays", "rounds"):
        print(f"{kind}: " + ", ".join(f"{k}={v}" for k, v in coverage[kind].items()))
    print(f"rounds without control: {without}")
    flat = {f"{kind} {k}": v for kind in ("replays", "rounds") for k, v in coverage[kind].items() if k != "discovered"}
    flat["rounds without control"] = without
    for map_name, names in sorted(snapped.items()):           # R8: callouts on an unwalkable cell, moved to the nearest
        if names:
            flat[f"snapped callouts {map_name}"] = len(names)
    _write_json(Path(out) / "coverage.json", coverage)
    ss.write_report(out, deaths=deaths, labels=labels, spread_rows=spread_rows, moves=moves, sequences=sequences,
                    samples=samples, model=model, stayed=stayed, spacing=spacing, coverage=flat)
    ss.write_csv(out, deaths, moves, labels)
    label_page.build_page(label_page.sample(deaths, moves, seed=0, labels=labels), out)
    return int(coverage["replays"]["failed"] > 0 or coverage["rounds"]["failed"] > 0)


def _run(args, out):
    tasks, ok = _fetch_matches(args, out)
    if args.jobs == 1 or len(tasks) < 2:
        for task in tasks:
            compute_match(task)
    else:
        with multiprocessing.get_context("spawn").Pool(args.jobs) as pool:
            for _ in pool.imap_unordered(compute_match, tasks, chunksize=1):
                pass
    return max(_report(args, out), int(not ok))


def _agreement(args, out):
    items = json.loads((Path(out) / "label_items.json").read_text(encoding="utf-8"))
    labels = json.loads(Path(args.labels).read_text(encoding="utf-8"))
    result = label_page.agreement(items, labels)
    print(f"overall agreement: {result['overall']} over {result['n']} labels")
    print(f"labels not in label_items.json: {result['unmatched']}")
    for cls, cell in result["by_class"].items():
        print(f"  {cls}: {cell['agree']:.2f} (n={cell['n']})")
    for d in result["disagreements"]:
        print(f"  DISAGREE {d['key']}: computed {d['computed']}, chosen {d['chosen']}: {d['note']}")
    return 0


def _positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--limit", type=_positive)
    run.add_argument("--uuids", nargs="+")
    run.add_argument("--jobs", type=_positive, default=2)
    run.add_argument("--geometry-cache", type=Path, default=TEMP / "valo-peeks" / "geometry-cache")
    run.add_argument("--callouts", type=Path, default=WEBAPP_ROOT / "app" / "static" / "data" / "callouts.json")
    run.add_argument("--regions", type=Path, default=WEBAPP_ROOT / "scripts" / "spacing_regions.json")
    run.add_argument("--fresh", action="store_true")
    report = commands.add_parser("report")
    agreement = commands.add_parser("agreement")
    agreement.add_argument("labels", type=Path)
    for command in (run, report):
        command.add_argument("--friends", type=Path, default=WEBAPP_ROOT / "scripts" / "tracked_players.json")
        command.add_argument("--cache", type=Path, default=TEMP / "valo-peeks" / "cache")
        command.add_argument("--win-model", type=Path, default=TEMP / "valo-clutch" / "win_model.json")
    for command in (run, report, agreement):
        command.add_argument("--out", type=Path, default=TEMP / "valo-spacing")
    args = parser.parse_args(argv)
    for name in ("out", "cache", "geometry_cache"):
        if hasattr(args, name):
            path = getattr(args, name).resolve()
            if not path.is_relative_to(TEMP.resolve()):
                parser.error(f"--{name.replace('_', '-')} must be under the system temp folder")
            setattr(args, name, path)
    if args.command == "run" and args.uuids and any(not re.fullmatch(probe.UUID_PATTERN, u) for u in args.uuids):
        parser.error("invalid replay uuid")
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    try:
        if args.command == "run":
            return _run(args, out)
        if args.command == "report":
            return _report(args, out)
        return _agreement(args, out)
    except Exception as exc:
        print(probe._error(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
