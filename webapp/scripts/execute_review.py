"""Measure attacking site takes in the public replays locally; every writable path is in the system temp folder.

From webapp::

    python scripts/execute_review.py run --limit 10 --jobs 2
    python scripts/execute_review.py report --out %TEMP%/valo-execute
    python scripts/execute_review.py page --out %TEMP%/valo-execute
    python scripts/execute_review.py score %TEMP%/valo-execute/answers.json
    python scripts/execute_review.py seed-sites --dry-run --maps Ascent

run fetches through the peek probe's cache in one parent pool of four threads (the replay list, each replay's page
data, each round blob that has a winner, and one util.json per replay), then workers read the cache only. It writes
takes.jsonl, fakes.jsonl, misses.jsonl, coverage.json, cards.jsonl, report.md, takes.csv and check.html under --out
(default <system temp>/valo-execute) and exits 1 when a round failed. report and page rebuild from those files;
score prints, per kind of card, how often the answers file marked it right.

seed-sites tags the entrance chokes of every map in the cache: for each site, the chokes an attacker last stood in
just before first reaching it (at least 10% of arrivals). Only untagged, not deleted chokes of source "auto" are
tagged: a hand choke is never touched, so a tag the owner removed stays removed. It prints what it sets and writes only the `site` field of
the chokes files in --chokes-dir (default the repo's app/static/data/control), and only when every map's asset_hash
is unchanged by the edit. With --dry-run it writes nothing. Without --dry-run it refuses to write (exit 1) when any
replay or round failed, or when --limit or --uuids narrowed the run: a set site is never changed by a later run, so
only a full, clean run may set one.

The win model is read at `run` only: the probabilities, dp and the model note are computed then and saved (takes.jsonl,
coverage.json), and `report` reuses them. To use a new model, run again.

Every cached response (the replay list, each replay's page data, each round blob, util.json) is kept and reused: new
replays and recomputed util appear only after deleting the --cache folder (default <system temp>/valo-peeks/cache,
which peek_probe shares).

Everything is keyed by the replay's asset, never by the blob's map name. Raw cached pages stay in temp; exported
rows contain roster names, numbered strangers and no opponent names.
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import dataclasses
import gzip
import json
import multiprocessing
from pathlib import Path
import re
import sys
import tempfile

WEBAPP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WEBAPP_ROOT))
sys.path.insert(0, str(WEBAPP_ROOT / "scripts"))

import clutch_measures as measures  # noqa: E402
import clutch_review  # noqa: E402
import clutch_stats  # noqa: E402
import execute_detect as detect  # noqa: E402
import execute_measures as emeasures  # noqa: E402
import execute_page as xpage  # noqa: E402
import execute_stats as xstats  # noqa: E402
from app.coach import areas  # noqa: E402
from app.coach.roundview import RoundView  # noqa: E402
from app.control import geometry  # noqa: E402
from app.replays import choke_assets  # noqa: E402
from app.replays import format as replay_format  # noqa: E402
from app.services import plant_position  # noqa: E402

probe = clutch_review._load_probe()
STATUSES = ("measured", "skipped", "failed")
_PREP = {}
CARD_WINDOW_S = detect.FAKE_WINDOW_S
MISS_AFTER_S = 3.0          # a miss card ends this long after the plant


class Skipped(Exception):
    """A replay that cannot be measured for a named reason (not a failure)."""


class InputError(Exception):
    """A bad input file (a choke with a site its map lacks): the message names the choke, site and file, never a
    player, so it is printed and recorded whole."""


def _why(exc):
    """The text recorded for a failure: an InputError's own message, else the type (probe._error)."""
    return str(exc) if isinstance(exc, InputError) else probe._error(exc)


def site_callouts(asset):
    """The map's callouts (app/static/data/callouts.json); tests patch this."""
    return areas.callouts(asset)


def _record(uuid, status, n=None, error=None):
    row = {"uuid": uuid, "status": status}
    if n is not None:
        row["round"] = n
    if error is not None:
        row["error"] = error
        if status == "failed":
            print(f"{uuid} round {n}: {error}", file=sys.stderr)
    return row


def _plain(value):
    if hasattr(value, "item"):
        return value.item()
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


def _write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2, default=_plain) + "\n",
                    encoding="utf-8")


def _write_rows(path, rows):
    path.write_text("".join(json.dumps(r, ensure_ascii=False, allow_nan=False, default=_plain) + "\n" for r in rows),
                    encoding="utf-8")


def _read_rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------- fetch phase

def _fetch_matches(args, coverage, use_util=True):
    """Sole network phase. Decode nothing and close the pool before computing."""
    tasks, contexts = [], []
    maps = getattr(args, "maps", None)
    with ThreadPoolExecutor(max_workers=4) as pool:
        if args.uuids is None:
            try:
                raw = pool.submit(probe.fetch, probe.SITE + "/replays", args.cache).result()
                uuids = sorted(set(re.findall(r"/replays/(" + probe.UUID_PATTERN + r")", probe._text(raw))))
            except Exception as exc:
                coverage["replay_status"].append(_record(None, "failed", error=probe._error(exc)))
                return tasks
        else:
            uuids = sorted(set(args.uuids))
        if args.limit is not None:
            uuids = uuids[:args.limit]
        pages = {u: pool.submit(probe.page_data, u, lambda url: probe.fetch(url, args.cache)) for u in uuids}
        for uuid, future in pages.items():
            numbers = []
            try:
                ctx = future.result()
                numbers = sorted({int(n) for n in ctx["match"].get("rounds", [])} | {int(n) for n in ctx["rounds"]})
                if not ctx["players"] or ctx["match"].get("linked") is False:
                    _drop(coverage, uuid, numbers, "skipped", "unlinked")
                    continue
                if maps and ctx["match"].get("asset") not in maps:
                    _drop(coverage, uuid, numbers, "skipped", "other_map")
                    continue
                if any(str(n) not in ctx["rounds"] for n in numbers):
                    raise ValueError("missing linked round metadata")
                ctx["match"]["uuid"] = uuid
                clutch_stats.labels([ctx], ())   # validate label inputs before any worker runs
                contexts.append(ctx)
                tasks.append({"uuid": uuid, "rounds": [], "cache": str(args.cache),
                              "chokes_dir": str(args.chokes_dir), "use_util": use_util,
                              "friends": sorted({name.casefold() for name in args.friends}),
                              "model": getattr(args, "model", None)})
            except Exception as exc:
                _drop(coverage, uuid, numbers, "failed", probe._error(exc))
        labels = clutch_stats.labels(contexts, args.friends)
        for task in tasks:
            task["labels"] = labels[task["uuid"]]
        if use_util:
            utils = {t["uuid"]: pool.submit(probe.fetch, f"{probe.SITE}/replays/{t['uuid']}/util.json", args.cache)
                     for t in tasks}
            kept_tasks, kept_contexts = [], []
            for task, ctx in zip(tasks, contexts):
                uuid = task["uuid"]
                numbers = sorted(int(n) for n in ctx["rounds"])
                try:
                    utils[uuid].result()
                except probe.FetchError as exc:
                    if exc.status == 404:
                        _drop(coverage, uuid, numbers, "skipped", "no_util")
                    else:
                        _drop(coverage, uuid, numbers, "failed", probe._error(exc))
                    continue
                except Exception as exc:
                    _drop(coverage, uuid, numbers, "failed", probe._error(exc))
                    continue
                kept_tasks.append(task)
                kept_contexts.append(ctx)
            tasks, contexts = kept_tasks, kept_contexts
        futures = {}
        for task, ctx in zip(tasks, contexts):
            uuid = task["uuid"]
            for key, page in sorted(ctx["rounds"].items(), key=lambda kv: int(kv[0])):
                n = int(key)
                if page.get("db", {}).get("winner") not in ("team-1", "team-2"):
                    coverage["round_status"].append(_record(uuid, "skipped", n, "no_winner"))
                    continue
                futures[uuid, n] = pool.submit(probe.fetch, f"{probe.SITE}/replays/{uuid}/{n}.json", args.cache)
        for task, ctx in zip(tasks, contexts):
            uuid = task["uuid"]
            for n in sorted(int(key) for key in ctx["rounds"]):
                if (uuid, n) not in futures:
                    continue
                try:
                    futures[uuid, n].result()
                    task["rounds"].append(n)
                except Exception as exc:
                    coverage["round_status"].append(_record(uuid, "failed", n, probe._error(exc)))
    return tasks


def _drop(coverage, uuid, numbers, status, reason):
    """A replay that never reaches a worker: its record and one record per round, all with the same reason."""
    coverage["replay_status"].append(_record(uuid, status, error=reason))
    coverage["round_status"].extend(_record(uuid, status, n, reason) for n in numbers)


# ---------------------------------------------------------------- one replay

def _prepare(asset, task):
    """Per layout: site regions, entrances, every choke's cells and the card helpers; raises Skipped."""
    key = (asset, task["chokes_dir"])
    if key in _PREP:
        return _PREP[key]
    grids = plant_position._grids(asset)
    if grids is None:
        raise Skipped("no_zone")
    chokes = choke_assets.load(asset, Path(task["chokes_dir"]))
    geo = geometry.load_geometry(asset, load_features=False)
    metres_per_cell = (detect.UV_SCALE / detect.GRID_SIZE) / geo.uv_per_unit / 100
    regions = detect.site_regions(grids, site_callouts(asset), metres_per_cell)
    if not regions.sites:
        raise Skipped("no_zone")
    if chokes is None:
        raise Skipped("no_chokes")
    live = [c for c in chokes if not c.deleted]
    try:
        entrances = detect.entrances(chokes, regions.sites)
    except ValueError as exc:
        raise InputError(f"{exc} (in {asset}.chokes.json)") from exc
    names = {site: [c.name for c in sorted(live, key=lambda c: c.id) if c.site == site] for site in regions.sites}
    prep = {"uv_per_unit": geo.uv_per_unit, "regions": regions, "entrances": entrances,
            "cell_index": detect._cell_index({c.id: set(c.cells) for c in live}),
            "choke_names": {site: names[site] for site in sorted(names)},
            "site_chokes": {site: [{"id": c.id, "label": c.name, "cells": list(c.cells)}
                                   for c in sorted(live, key=lambda c: c.id) if c.site == site]
                            for site in regions.sites},
            "region_cells": {site: _region_cells(regions, site) for site in sorted(regions.sites)}}
    _PREP[key] = prep
    return prep


def _region_cells(regions, site):
    """Flat indices `v * 128 + u` of the 128 x 128 choke-grid cells whose centre lies in the site's region."""
    n = detect.CHOKE_GRID
    cells = []
    for cy in range(n):
        v = (cy + .5) / n * detect.UV_SCALE
        for cx in range(n):
            if regions.site_at((cx + .5) / n * detect.UV_SCALE, v) == site:
                cells.append(cy * n + cx)
    return cells


def _final_deaths(view, attackers, t_decided):
    """{slot: t} for attackers who end the round dead: the end of the last life, when it is before `t_decided`
    (a revived attacker is not dead, as RoundView's lives say)."""
    out = {}
    for slot in attackers:
        lives = view._intervals(slot)
        if lives and lives[-1][1] <= t_decided:
            out[slot] = lives[-1][1]
    return out


def _card(kind, ctx, n, site, t_ref, t_end, prep, players, util, numbers, **extra):
    """`extra`: entrants, split_gap, t_plant, take_site, take_start (see execute_page's card keys)."""
    start = max(0.0, t_ref - xpage.LEAD_S)
    return {"kind": kind, "uuid": ctx["match"]["uuid"], "round": n, "asset": ctx["match"]["asset"], "site": site,
            "t_ref": t_ref, "t_end": t_end, "region_cells": prep["region_cells"].get(site, []),
            "chokes": prep["site_chokes"].get(site, []),
            "players": [{"label": label, "path": xpage._thin(path, start, t_end)} for label, path in players],
            "util": util, "numbers": numbers, **extra}


def _entrants(site, prep, rows):
    """Card entrants [{"label", "t", "via"}] by entry time; via is the choke's name, or "zone" when no entrance was
    crossed. `rows` are (label, t, via) with via a choke id or "zone"."""
    names = {c["id"]: c["label"] for c in prep["site_chokes"].get(site, [])}
    return [{"label": label, "t": t, "via": names.get(via, f"choke {via}") if via != "zone" else "zone"}
            for label, t, via in sorted(rows, key=lambda r: r[1])]


def _in_window(casts, t_ref, t_end):
    """The casts landing inside a card's window (from `LEAD_S` before t_ref to t_end)."""
    start = max(0.0, t_ref - xpage.LEAD_S)
    return [c for c in casts if start - 1e-9 <= detect._landed(c) <= t_end + 1e-9]


def _spots(casts):
    return [{"kind": str(c.get("kind") or "util"), "t": detect._landed(c), "u": c["u"], "v": c["v"]}
            for c in casts if c.get("u") is not None and c.get("v") is not None]


def _measure_round(task, ctx, n, blob, prep, util_round, result):
    asset, uuid = ctx["match"]["asset"], task["uuid"]
    page = ctx["rounds"][str(n)]
    roles = {int(s): side for s, side in measures.sides(ctx, n).items()}
    players = {int(s): p for s, p in ctx["players"].items()}
    view = RoundView(blob, {s: str(s) for s in players}, prep["uv_per_unit"], asset,
                     groups={s: p["side"] for s, p in players.items()}, roles=roles,
                     db_deaths=measures.db_deaths(ctx, n))
    attackers = [s for s in view.slots if roles.get(s) == "attack"]
    defenders = [s for s in view.slots if roles.get(s) == "defense"]
    if not attackers:
        return
    t_decided = view.t_decided
    regions = prep["regions"]
    tracks = {s: [(t, u, v) for t, u, v, *_ in view.samples(s)] for s in attackers}
    entries_by_slot = {s: detect.entries(tracks[s], lambda t, s=s: view.alive(s, t), t_decided, regions,
                                         prep["entrances"]) for s in attackers}
    for s in attackers:
        for site, e in entries_by_slot[s].items():
            result["entries"].append({"asset": asset, "site": site, "via": e["via"]})
            last = detect.last_choke_before(tracks[s], e["arrival"], prep["cell_index"],
                                            lambda t, s=s: view.alive(s, t))
            result["arrivals"].append({"map": asset, "site": site, "last_choke": last})
    if util_round is None:
        return
    casts = util_round.get("casts") or []
    t_plant = page["db"].get("plant")
    if t_plant is None:
        t_plant = next((e["t"] for e in (blob.get("player_state") or {}).get("spike", [])
                        if e["s"] == "planted"), None)
    bomb = view.spike()
    plant_site = (regions.site_at(bomb["u"], bomb["v"])
                  if bomb and bomb.get("u") is not None and bomb.get("v") is not None else None)
    takes = detect.takes(entries_by_slot, t_plant, plant_site, _final_deaths(view, attackers, t_decided), t_decided)
    labels = task["labels"]
    friends = set(task["friends"])
    group = "friends" if any(players[s]["name"].casefold() in friends for s in attackers) else "strangers"
    attack_team = ctx["match"]["side_to_team"].get(players[attackers[0]]["side"])
    winner_side = "attack" if page["db"]["winner"] == attack_team else "defense"
    kills = [{"t": k["t"], "killer": k.get("killer"), "victim": k.get("victim")} for k in blob.get("kills", [])]
    offset = ctx["match"].get("clock_offset") or 0
    attacker_set = set(attackers)

    def alive_at(t):
        return (sum(view.alive(s, t) for s in attackers), sum(view.alive(s, t) for s in defenders))

    base = {"uuid": uuid, "round": n, "match_id": ctx["match"]["match_id"], "asset": asset, "group": group}
    everyone = [(labels[s], tracks[s]) for s in attackers]
    for take in takes:
        tu = detect.take_util(casts, take)
        cls = detect.classify(take, tu)
        outcome = emeasures.outcome(take, plant_site, winner_side, kills, alive_at, task["model"], offset, t_plant,
                                    attackers=attacker_set)
        row = {**base, "site": take["site"], "labels": [labels[e["slot"]] for e in take["entrants"]],
               "t_start": take["start"], "t_end": take["end"], "end_reason": take["end_reason"],
               "entrants": take["entrants"],
               "planted": outcome["planted"], "won": outcome["won"], "state": outcome["state"],
               "kills": outcome["kills"], "deaths": outcome["deaths"],
               "p_start": outcome["p_start"], "p_take": outcome["p_take"], "p_end": outcome["p_end"],
               "dp": outcome["dp"],
               "flash_leads": emeasures.flash_leads(take, tu, defenders), "smoke": emeasures.smoke_timing(take, tu),
               "spread": emeasures.spread(take), "util_count": len(tu), "dry": cls["dry"], "split": cls["split"],
               "split_gap": cls["split_gap"], "payoff": emeasures.payoff(take, tu, kills, defenders)}
        result["rows"].append(row)
        numbers = {"flash_leads": [f["lead"] for f in row["flash_leads"]],
                   "smoke_leads": [s["lead"] for s in row["smoke"]], "spread": row["spread"],
                   "util_count": row["util_count"], "planted": row["planted"], "won": row["won"],
                   "state": row["state"]}
        wanted = ["take"] + [k for k, on in (("dry", cls["dry"]), ("split", cls["split"]),
                                             ("via_zone", any(e["via"] == "zone" for e in take["entrants"]))) if on]
        for kind in wanted:
            result["cards"].append(_card(
                kind, ctx, n, take["site"], take["start"], take["end"], prep, everyone, _spots(tu), numbers,
                entrants=_entrants(take["site"], prep, [(labels[e["slot"]], e["t"], e["via"])
                                                        for e in take["entrants"]]),
                split_gap=cls["split_gap"], t_plant=t_plant if outcome["planted"] else None))
    for fake in detect.fakes(casts, takes, sites=regions.sites):
        result["fakes"].append({**base, **fake})
        t_end = fake["t"] + CARD_WINDOW_S
        here = _in_window([c for c in casts if detect._counted_attack(c) and c.get("area") == fake["site"]],
                          fake["t"], t_end)
        result["cards"].append(_card("fake", ctx, n, fake["site"], fake["t"], t_end, prep,
                                     everyone, _spots(here), {"planted": plant_site == fake["site"],
                                                              "won": winner_side == "attack"},
                                     take_site=fake["take_site"], take_start=fake["take_start"]))
    miss = detect.misses(plant_site, takes, entries_by_slot)
    if miss is not None:
        entries = sorted(({"label": labels[s], "t": e["t"], "via": e["via"]} for s, e in miss["entries"].items()),
                         key=lambda e: e["t"])
        result["misses"].append({**base, "site": miss["site"], "entries": entries})
        # the card shows the plant itself: it can come long after the first entry
        t_ref = t_plant if t_plant is not None else (entries[0]["t"] if entries else 0.0)
        result["cards"].append(_card("miss", ctx, n, miss["site"], t_ref, t_ref + MISS_AFTER_S, prep, everyone, [],
                                     {"planted": True, "won": winner_side == "attack"},
                                     entrants=_entrants(miss["site"], prep, [(e["label"], e["t"], e["via"])
                                                                             for e in entries]),
                                     t_plant=t_plant))


def _decode_util(raw):
    return json.loads(gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)


def compute_match(task):
    """Spawn-safe worker. Reads the cache only; a failed round does not stop its siblings."""
    uuid, cache = task["uuid"], Path(task["cache"])
    result = {"rows": [], "fakes": [], "misses": [], "cards": [], "arrivals": [], "entries": [],
              "round_status": [], "skipped": None, "sites": {}}
    blobs = {}

    def fail_all(exc):
        result["round_status"] = [_record(uuid, "failed", n, _why(exc)) for n in task["rounds"]]
        result["error"] = _why(exc)
        return result

    try:
        ctx = probe.page_data(uuid, lambda url: probe._read_cache(url, cache))
        ctx["match"]["uuid"] = uuid
        prep = _prepare(ctx["match"]["asset"], task)
        util = _decode_util(probe._read_cache(f"{probe.SITE}/replays/{uuid}/util.json", cache)) \
            if task["use_util"] else None
    except Skipped as why:
        result["skipped"] = str(why)
        result["round_status"] = [_record(uuid, "skipped", n, str(why)) for n in task["rounds"]]
        return result
    except Exception as exc:
        return fail_all(exc)
    asset = ctx["match"]["asset"]
    result["sites"] = {asset: prep["choke_names"]}
    for n in task["rounds"]:
        try:
            raw = probe._read_cache(f"{probe.SITE}/replays/{uuid}/{n}.json", cache)
            blobs[n] = json.loads(raw) if raw.startswith(b"{") else replay_format.decode_blob(raw)
        except Exception as exc:
            result["round_status"].append(_record(uuid, "failed", n, probe._error(exc)))
    for n, blob in blobs.items():
        try:
            util_round = None
            if util is not None:
                util_round = (util.get("rounds") or {}).get(str(n))
                if util_round is None:
                    result["round_status"].append(_record(uuid, "skipped", n, "no_util_round"))
                    continue
            _measure_round(task, ctx, n, blob, prep, util_round, result)
            result["round_status"].append(_record(uuid, "measured", n))
        except Exception as exc:
            result["round_status"].append(_record(uuid, "failed", n, probe._error(exc)))
    return result


def _compute(tasks, jobs):
    if jobs == 1:
        return [compute_match(task) for task in tasks]
    if tasks:
        with multiprocessing.get_context("spawn").Pool(jobs) as pool:
            return pool.map(compute_match, tasks, chunksize=1)
    return []


def _gather(tasks, results, coverage):
    """Merge worker results into `coverage` and return the per-kind row lists."""
    merged = {key: [] for key in ("rows", "fakes", "misses", "cards", "arrivals", "entries")}
    sites = {}
    for task, result in zip(tasks, results):
        for key in merged:
            merged[key].extend(result[key])
        for asset, names in result["sites"].items():
            sites.setdefault(asset, names)
        coverage["round_status"].extend(result["round_status"])
        failures = [r for r in coverage["round_status"] if r["uuid"] == task["uuid"] and r["status"] == "failed"]
        error = result.get("error") or (failures[0]["error"] if failures else None)
        if result.get("skipped"):
            coverage["replay_status"].append(_record(task["uuid"], "skipped", error=result["skipped"]))
        else:
            coverage["replay_status"].append(_record(task["uuid"], "failed" if error else "measured", error=error))
    for kind, key in (("replays", "replay_status"), ("rounds", "round_status")):
        records = coverage[key]
        records.sort(key=lambda r: (r["uuid"] or "", r.get("round", 0)))
        coverage[kind] = {"discovered": len(records), **{s: sum(r["status"] == s for r in records) for s in STATUSES}}
        print(f"{kind}: " + ", ".join(f"{k}={v}" for k, v in coverage[kind].items()))
    coverage["round_skip_reasons"] = dict(sorted(Counter(
        r["error"] for r in coverage["round_status"] if r["status"] == "skipped").items()))
    return merged, sites


def _entrance_table(sites, entries):
    counts = Counter((e["asset"], e["site"]) for e in entries)
    zone = Counter((e["asset"], e["site"]) for e in entries if e["via"] == "zone")
    return [{"asset": asset, "site": site, "chokes": names, "entries": counts[asset, site],
             "via_zone": zone[asset, site]}
            for asset in sorted(sites) for site, names in sorted(sites[asset].items())]


# ---------------------------------------------------------------- outputs

def _model_note(model):
    if model is None:
        return "No stored win model: win-chance measures are empty."
    return (f"Stored win model version={model.get('version')}, n={model.get('n')}, "
            f"cells={len(model.get('cells') or ())}.")


def _analyse(out, rows, fakes, misses, coverage):
    """The model note is the one saved in coverage.json at `run`: the probabilities were computed with that model."""
    xstats.expected_plant(rows)
    xstats.write_report(out, rows, fakes, misses, coverage, coverage.get("entrance_table") or [],
                        coverage.get("model_note") or "No model note was saved with these rows.")
    xstats.write_csv(out, rows)


def _build_page(out, cards):
    return xpage.build_page(cards, out)


def _run(args, out):
    args.friends = json.loads(args.friends.read_text(encoding="utf-8"))
    args.model = emeasures.load_model(args.win_model)
    coverage = {"replay_status": [], "round_status": []}
    _PREP.clear()
    tasks = _fetch_matches(args, coverage)
    merged, sites = _gather(tasks, _compute(tasks, args.jobs), coverage)
    coverage["entrance_table"] = _entrance_table(sites, merged["entries"])
    coverage["model_note"] = _model_note(args.model)
    _write_json(out / "coverage.json", coverage)
    for name in ("takes", "fakes", "misses", "cards"):
        _write_rows(out / f"{name}.jsonl", merged["rows" if name == "takes" else name])
    _analyse(out, merged["rows"], merged["fakes"], merged["misses"], coverage)
    _build_page(out, merged["cards"])
    return int(coverage["replays"]["failed"] > 0 or coverage["rounds"]["failed"] > 0)


def _report(args, out):
    coverage = json.loads((out / "coverage.json").read_text(encoding="utf-8"))
    _analyse(out, _read_rows(out / "takes.jsonl"), _read_rows(out / "fakes.jsonl"), _read_rows(out / "misses.jsonl"),
             coverage)
    return 0


def _score(args, out):
    cards = _read_rows(out / "cards.jsonl")
    answers = json.loads(args.answers.read_text(encoding="utf-8"))
    for kind, t in xpage.score(cards, answers).items():
        share = f"{100 * t['right'] / t['n']:.0f}%" if t["n"] else "-"
        print(f"{kind}: {t['n']} answered, {t['right']} right, {t['wrong']} wrong, agreement {share}")
    return 0


# ---------------------------------------------------------------- seed-sites

def _seed(args):
    args.friends = json.loads(args.friends.read_text(encoding="utf-8"))
    coverage = {"replay_status": [], "round_status": []}
    _PREP.clear()
    tasks = _fetch_matches(args, coverage, use_util=False)
    merged, sites = _gather(tasks, _compute(tasks, args.jobs), coverage)
    failed = int(coverage["replays"]["failed"] > 0 or coverage["rounds"]["failed"] > 0)
    arrivals = merged["arrivals"]
    chokes_by_map = {m: choke_assets.load(m, args.chokes_dir) for m in sorted(sites)}
    seeds = detect.seed_sites(arrivals, chokes_by_map)
    totals = Counter((a["map"], a["site"]) for a in arrivals)
    last = Counter((a["map"], a["site"], a["last_choke"]) for a in arrivals if a["last_choke"] is not None)
    verb = "would set" if args.dry_run else "set"
    for asset in sorted(sites):
        by_id = {c.id: c for c in chokes_by_map[asset]}
        tagged = {c.site for c in chokes_by_map[asset] if not c.deleted and c.site is not None}
        for site in sorted(sites[asset]):
            total = totals[asset, site]
            print(f"{asset} {site}: {total} arrivals")
            for cid, chosen in sorted(seeds.get(asset, {}).items()):
                if chosen == site:
                    k = last[asset, site, cid]
                    print(f"  {verb} choke {cid} ({by_id[cid].name}) -> {site}: {k} of {total} arrivals "
                          f"({100 * k / total:.0f}%)")
                    tagged.add(site)
            if site not in tagged:
                print(f"  {asset} {site}: no entrance choke")
    if args.dry_run:
        return failed
    if failed or args.limit is not None or args.uuids is not None:
        why = "a replay or round failed" if failed else "--limit or --uuids narrowed the run (partial data)"
        print(f"nothing written: {why}; a set site is never changed by a later run, so only a full, clean run may "
              "write", file=sys.stderr)
        return 1
    pending = []
    for asset, mapping in seeds.items():
        new = [dataclasses.replace(c, site=mapping.get(c.id, c.site)) for c in chokes_by_map[asset]]
        before = choke_assets.asset_hash(asset, args.chokes_dir)
        next_id = choke_assets.load_next_id(asset, args.chokes_dir)
        with tempfile.TemporaryDirectory() as scratch:
            choke_assets.save(asset, new, next_id, Path(scratch))
            after = choke_assets.asset_hash(asset, Path(scratch))
        if after != before:
            print(f"{asset}: asset_hash would change ({before} -> {after}); nothing written", file=sys.stderr)
            return 1
        pending.append((asset, new, next_id))
    for asset, new, next_id in pending:
        choke_assets.save(asset, new, next_id, args.chokes_dir)
    return failed


# ---------------------------------------------------------------- CLI

def _positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def main(argv=None):
    temp = Path(tempfile.gettempdir())
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    def fetching(command):
        command.add_argument("--limit", type=_positive)
        command.add_argument("--uuids", nargs="+")
        command.add_argument("--jobs", type=_positive, default=2)
        command.add_argument("--friends", type=Path, default=WEBAPP_ROOT / "scripts" / "tracked_players.json")
        command.add_argument("--chokes-dir", type=Path, default=choke_assets.ASSET_DIR)
        command.add_argument("--cache", type=Path, default=temp / "valo-peeks" / "cache")

    def winning(command):
        command.add_argument("--win-model", type=Path, default=temp / "valo-clutch" / "win_model.json")

    run = commands.add_parser("run")
    fetching(run)
    winning(run)
    report = commands.add_parser("report")
    page = commands.add_parser("page")
    score = commands.add_parser("score")
    score.add_argument("answers", type=Path)
    for command in (run, report, page, score):
        command.add_argument("--out", type=Path, default=temp / "valo-execute")
    seed = commands.add_parser("seed-sites")
    fetching(seed)
    seed.add_argument("--dry-run", action="store_true")
    seed.add_argument("--maps", nargs="+")
    args = parser.parse_args(argv)
    for name in ("out", "cache"):
        if hasattr(args, name):
            path = getattr(args, name).resolve()
            if not path.is_relative_to(temp.resolve()):
                parser.error(f"--{name} must be under the system temp folder")
            setattr(args, name, path)
    if args.command in ("run", "seed-sites") and args.uuids \
            and any(not re.fullmatch(probe.UUID_PATTERN, u) for u in args.uuids):
        parser.error("invalid replay uuid")
    try:
        if args.command == "seed-sites":
            return _seed(args)
        out = args.out
        out.mkdir(parents=True, exist_ok=True)
        return {"run": _run, "report": _report, "page": _page, "score": _score}[args.command](args, out)
    except FileNotFoundError as exc:
        print(f"FileNotFoundError: {exc.filename}" if exc.filename else "FileNotFoundError", file=sys.stderr)
        return 1
    except Exception as exc:
        print(_why(exc), file=sys.stderr)
        return 1


def _page(args, out):
    _build_page(out, _read_rows(out / "cards.jsonl"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
