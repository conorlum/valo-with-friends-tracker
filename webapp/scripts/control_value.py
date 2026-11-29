"""Map control value, the owner's commands. Read-only: nothing in this file writes to a database.

    .\\.venv313\\Scripts\\python.exe scripts\\with_friends_db.py --expect-database valowithfriendsdb --read-only scripts\\control_value.py measure [--map Haven] [--out DIR]
    ... scripts\\control_value.py status
    ... scripts\\control_value.py show Haven [--side attack] [--window pre:6]

`measure` reads each asset key's rounds the way the loop does, condenses them in memory (not from stored records),
runs the values build and writes DIR/<asset key>.json (default webapp/.cv_measure/) as soon as a map is done. A map
whose file exists is skipped, so a re-run resumes. It prints one row per map and side. `status` counts records per
asset key and compares the stored build key with the current corpus key. `show` prints the stored build's areas.
Nothing printed or written names a player or a match id.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path

WEBAPP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WEBAPP_ROOT))

import numpy as np  # noqa: E402

from app.controlvalue import values  # noqa: E402

DEFAULT_OUT = WEBAPP_ROOT / ".cv_measure"
PRE_WINDOW = "pre:6"


# ---- readers (patched in tests) -------------------------------------------

def list_asset_keys(db) -> list:
    from app.services import control_value_store as store

    return store.asset_keys(db)


def load_model(db):
    from app.services import util_model

    return util_model.load(db)


def read_map(db, asset_key, model, progress=None):
    """(RoundIn list, Counter of failure reasons, replays read). Condenses in memory; a bad round is counted and
    skipped, a replay that cannot be read counts its reason once."""
    from sqlalchemy import select
    from sqlalchemy.orm import defer

    from app.models.replay import Replay
    from app.replays import layouts
    from app.services import control_value_store as store
    from app.services import util_model

    query = store._linked_replays(db).options(defer(Replay.kill_impact), defer(Replay.kill_map)).where(
        Replay.map_name == layouts.map_of(asset_key)).order_by(Replay.id)
    layout_cache: dict = {}
    replays = [r for r in db.scalars(query) if store._layout_state(layout_cache, r.map_name, r.game_branch) == asset_key]
    rounds, failures = [], Counter()
    read = 0
    for i, replay in enumerate(replays, 1):
        covered = util_model.covers(model, [replay.match_id])
        try:
            inputs = store.replay_inputs(db, replay)
        except Exception as exc:
            failures[f"{type(exc).__name__}: {exc}"[:80]] += 1
            continue
        read += 1
        got = 0
        for n in sorted(inputs.control_fps):
            try:
                rec, _ = store.record_for_round(inputs, n)
            except Exception as exc:
                failures[str(exc)[:80] if isinstance(exc, store.NoUnknown) else f"{type(exc).__name__}: {exc}"[:80]] += 1
                continue
            rounds.append(values.RoundIn(replay.match_id, rec, float(replay.clock_offset or 0.0), covered))
            got += 1
        if progress:
            progress(f"{asset_key}: replay {i}/{len(replays)} ({got} rounds)")
    return rounds, failures, read


# ---- product file ----------------------------------------------------------

def _listed(array) -> list:
    arr = np.asarray(array)
    if arr.dtype.kind == "f":
        return [None if not np.isfinite(x) else float(x) for x in arr.tolist()]
    return arr.tolist()


def product_to_json(product: dict) -> dict:
    cells = {f"{side}|{key}": {name: _listed(arr) for name, arr in piece.items()}
             for (side, key), piece in product["cells"].items()}
    return {"meta": product["meta"], "cells": cells}


def cells_from_json(cells: dict) -> dict:
    dtypes = {"label": np.int8, "n_held": np.int16, "n_other": np.int16}
    out = {}
    for name, piece in cells.items():
        side, key = name.split("|", 1)
        out[(side, key)] = {
            field: np.array([np.nan if x is None else x for x in arr], dtype=dtypes.get(field, np.float32))
            for field, arr in piece.items()}
    return out


# ---- tables ----------------------------------------------------------------

def _top_areas(meta, side, key, limit=3):
    rows = [(name, a) for name, a in ((meta.get("areas") or {}).get(side, {}).get(key) or {}).items()
            if a.get("value") is not None]
    rows.sort(key=lambda r: -abs(r[1]["value"]))
    return rows[:limit]


def _fmt_area(name, a) -> str:
    lo = "?" if a.get("lo") is None else f"{a['lo']:+.1f}"
    hi = "?" if a.get("hi") is None else f"{a['hi']:+.1f}"
    return f"{name} {a['value']:+.1f} [{lo},{hi}] n {a['n_held']}/{a['n_other']}"


def _value_cells(product, side, key) -> int:
    piece = product["cells"].get((side, key))
    return 0 if piece is None else int((np.asarray(piece["label"]) == 3).sum())


def table_lines(asset_key, product, failures, build_s, read_s) -> list:
    meta = product["meta"]
    lines = []
    for side in values.SIDES:
        check = (meta.get("map_check") or {}).get(side) or {}
        top = "; ".join(_fmt_area(n, a) for n, a in _top_areas(meta, side, "any")) or "-"
        lines.append(
            f"{asset_key:16s} {side:8s} rounds {meta['rounds']:4d} matches {meta['matches']:3d} "
            f"left-out uncovered {meta['left_out_uncovered']} no-winner {meta['left_out_no_winner']} "
            f"value-cells {PRE_WINDOW} {_value_cells(product, side, PRE_WINDOW)} any {_value_cells(product, side, 'any')} "
            f"check-loss {check.get('loss_expected')}->{check.get('loss_areas')} build {build_s:.1f}s read {read_s:.1f}s")
        lines.append(f"    top areas (any): {top}")
    failed = sum(failures.values())
    lines.append(f"    failed rounds/replays: {failed}"
                 + ("; " + "; ".join(f"{n}x {why}" for why, n in failures.most_common(3)) if failed else ""))
    return lines


# ---- commands --------------------------------------------------------------

def _wanted(keys, wanted):
    if not wanted:
        return list(keys)
    from app.replays import layouts

    return [k for k in keys if wanted in (k, layouts.map_of(k))]


def _progress(text):
    print(text, file=sys.stderr, flush=True)


def cmd_measure(db, args) -> int:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    model = load_model(db)
    if model is None:
        print("no stored round-win model (util_model 'win'); run critical_util.py fit-win first", file=sys.stderr)
        return 2
    for key in _wanted(list_asset_keys(db), args.map):
        path = out / f"{key}.json"
        if path.exists():
            print(f"{key}: skipped (exists: {path})")
            continue
        t0 = time.monotonic()
        rounds, failures, _ = read_map(db, key, model, progress=_progress)
        read_s = time.monotonic() - t0
        if not rounds:
            print(f"{key}: no rounds read" + (f" ({dict(failures)})" if failures else ""))
            continue
        t1 = time.monotonic()
        product = values.build(rounds, model)
        build_s = time.monotonic() - t1
        path.write_text(json.dumps(product_to_json(product), separators=(",", ":")), encoding="utf-8")
        for line in table_lines(key, product, failures, build_s, read_s):
            print(line)
    return 0


def cmd_status(db, args) -> int:
    from sqlalchemy import select

    from app.models.control_value import ReplayRoundControlValue
    from app.models.replay import Replay
    from app.replays import layouts
    from app.services import control_value_store as store

    model = load_model(db)
    for key in list_asset_keys(db):
        cache: dict = {}
        replays = [r for r in db.scalars(store._linked_replays(db).where(Replay.map_name == layouts.map_of(key)))
                   if store._layout_state(cache, r.map_name, r.game_branch) == key]
        ids = [r.id for r in replays]
        controls = store._control_fps(db, ids)
        stored = store._stored(db, ids)
        total = sum(len(v) for v in controls.values())
        failed = sum(1 for rid in ids for n in controls.get(rid, {}) if stored.get((rid, n), (None,))[0] == "failed")
        rows = store.current_rounds(db, key, with_data=False)
        build_key = store._stored_key(db, key)
        current = store.corpus_key(rows, model) if rows and model else None
        state = "no build" if build_key is None else ("current" if build_key == current else "stale")
        held = store.incomplete_replays(db, key)
        print(f"{key:16s} records current {len(rows)} missing {max(0, total - len(rows) - failed)} failed {failed} "
              f"of {total} control rows; build {state} (stored {str(build_key)[:10]} corpus {str(current)[:10]})"
              + (f"; held back: {len(held)} replays not complete yet" if held else ""))
    return 0


def cmd_show(db, args) -> int:
    from app.services import control_value_store as store

    keys = _wanted(list_asset_keys(db), args.map)
    if not keys:
        print(f"no asset key for {args.map}", file=sys.stderr)
        return 2
    for key in keys:
        meta, stale = store.read_meta(db, key)
        if meta is None:
            print(f"{key}: no stored build")
            continue
        print(f"{key}: {meta['rounds']} rounds, {meta['matches']} matches" + (" (stale)" if stale else ""))
        for side in ([args.side] if args.side else values.SIDES):
            rows = sorted(((meta.get("areas") or {}).get(side, {}).get(args.window) or {}).items(),
                          key=lambda r: -abs(r[1]["value"] or 0))
            print(f"  {side} {args.window}")
            for name, a in rows:
                print(f"    {name:20s} {_fmt_area(name, a) if a['value'] is not None else '-':50s} {a['label']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    measure = sub.add_parser("measure")
    measure.add_argument("--map", default=None, help="a map name or an asset key")
    measure.add_argument("--out", default=str(DEFAULT_OUT))
    sub.add_parser("status")
    show = sub.add_parser("show")
    show.add_argument("map")
    show.add_argument("--side", choices=list(values.SIDES), default=None)
    show.add_argument("--window", default="any")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        return {"measure": cmd_measure, "status": cmd_status, "show": cmd_show}[args.cmd](db, args)
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
