"""The round record (R14's data part): a round's windows, sides, areas and contests,
built from W1's rules, and its two-part zlib codec. Pure: no database.

Cell masks are over the full 128 x 128 grid (never walk indices) so two rounds on one
layout with different walk lists stay comparable.
"""
from __future__ import annotations

import base64
import hashlib
import json
import zlib
from typing import NamedTuple

import numpy as np

from app.coach import areas
from app.controlvalue import rules
from app.replays import control_format as cf
from app.replays import format as fmt

RULES_VERSION = 1
GRID_CELLS = cf.GRID * cf.GRID
_SIDES = ("attack", "defense", "contested")


class CellAreas(NamedTuple):
    leaf: np.ndarray        # int[C], index into names, -1 for none (walk-index order)
    names: list
    members: dict           # name -> int array of walk indices (leaf plus ancestors when painted)
    approximate: bool
    areas_hash: str


def _sha16(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def cell_areas(asset_key, walk, painted=None, table=None) -> CellAreas:
    if painted is None:
        painted = areas.load_painted(asset_key)
    leaf_names: list = []
    member_sets: dict = {}
    for index, cell in enumerate(walk):
        cell = int(cell)
        if painted is not None:
            name_id = painted.cells[cell]
            leaf_name = painted.names[name_id]["name"]
            labels = {painted.names[i]["name"] for i in painted.ancestors.get(name_id, ())}
            labels.add(leaf_name)
        else:
            u = (cell % cf.GRID + 0.5) / cf.GRID * fmt.UV_SCALE
            v = (cell // cf.GRID + 0.5) / cf.GRID * fmt.UV_SCALE
            area = areas._nearest_label(asset_key, u, v, table)
            leaf_name = area["name"] if area and area["name"] else None
            labels = {leaf_name} if leaf_name else set()
        leaf_names.append(leaf_name)
        for name in labels:
            member_sets.setdefault(name, []).append(index)
    names = sorted(member_sets)
    pos = {n: i for i, n in enumerate(names)}
    leaf = np.array([pos[n] if n is not None else -1 for n in leaf_names], dtype=np.int64)
    members = {n: np.array(member_sets[n], dtype=np.int64) for n in names}
    if painted is not None:
        digest = _sha16(painted.raw)
    else:
        digest = _sha16(json.dumps(areas.callouts(asset_key, table), sort_keys=True).encode())
    return CellAreas(leaf, names, members, painted is None, digest)


# ---- building -------------------------------------------------------------

def _pack(mask) -> str:
    return base64.b64encode(np.packbits(np.asarray(mask, dtype=bool)).tobytes()).decode("ascii")


def _unpack(text: str) -> np.ndarray:
    raw = np.frombuffer(base64.b64decode(text), dtype=np.uint8)
    return np.unpackbits(raw)[:GRID_CELLS].astype(bool)


def _grid(mask, walk_arr) -> np.ndarray:
    out = np.zeros(GRID_CELLS, dtype=bool)
    out[walk_arr] = np.asarray(mask, dtype=bool)
    return out


def _runs(walk) -> list:
    cells = sorted(set(int(c) for c in walk))
    out: list = []
    for c in cells:
        if out and out[-1][0] + out[-1][1] == c:
            out[-1][1] += 1
        else:
            out.append([c, 1])
    return out


def _alive_at(steps, t, inclusive, attack_idx):
    """[attackers, defenders] from the last step before t (or at t when inclusive)."""
    if not steps:
        return None
    chosen = steps[0]
    for s in steps:
        if s[0] < t or (inclusive and s[0] <= t):
            chosen = s
        else:
            break
    d_idx = 2 if attack_idx == 1 else 1
    return [int(chosen[attack_idx]), int(chosen[d_idx])]


def build_record(*, frames, unknown_a, unknown_b, times, walk, t_decided, t_end, group_side,
                 cell_areas, alive_steps, attack_team, plant, winner_side, side_players) -> dict:
    times = np.asarray(times, dtype=float)
    t_dec = float(t_end if t_decided is None else t_decided)
    walk_arr = np.asarray(walk, dtype=np.int64)
    ca = cell_areas
    steps = sorted(([float(s[0]), s[1], s[2]] for s in alive_steps), key=lambda s: s[0])
    attack_idx = 1 if attack_team == "team-1" else 2
    group_of = {group_side[g]: i for i, g in enumerate(("A", "B"))}
    side_of = {0: group_side["A"], 1: group_side["B"]}

    kept = rules.kept_ground(frames, unknown_a, unknown_b, times, ca.leaf)
    wins = rules.windows(float(times[-1]) if len(times) else 0.0, plant, t_dec)
    masks = rules.cell_window_masks(kept, times, wins)
    cells_in = {n: len(m) for n, m in ca.members.items()}
    series = rules.area_series(kept, ca.members, times)
    control = rules.area_window_control(series, cells_in, times, wins)
    found = rules.contests(series, cells_in, times, t_dec)
    contested = rules.area_window_contested(series, cells_in, times, wins)

    cells_part = {}
    win_rows = []
    for w in wins:
        a_mask, b_mask, con = masks[w.key]
        by_group = (a_mask, b_mask)
        cells_part[w.key] = {
            "attack": _pack(_grid(by_group[group_of["attack"]], walk_arr)),
            "defense": _pack(_grid(by_group[group_of["defense"]], walk_arr)),
            "contested": _pack(_grid(con, walk_arr)),
        }
        win_rows.append({
            "key": w.key, "label": w.label, "start": float(w.start), "end": float(w.end),
            "alive": _alive_at(steps, w.end, False, attack_idx),
            "areas": {n: (side_of[g] if g is not None else None) for n, g in control[w.key].items()},
            "contested_areas": sorted(n for n, flag in contested[w.key].items() if flag),
        })
    contest_rows = {}
    for name, rows in found.items():
        contest_rows[name] = [
            [float(t), side_of[g] if g is not None else None,
             float(tw) if tw is not None else None,
             _alive_at(steps, tw, True, attack_idx) if tw is not None else None]
            for t, g, tw in rows
        ]
    return {
        "v": RULES_VERSION, "grid_cells": GRID_CELLS, "walk_hash": _sha16(json.dumps([int(c) for c in walk]).encode()),
        "plant": None if plant is None else float(plant), "t_decided": t_dec, "winner": winner_side,
        "windows": [dict(row, cells=cells_part[row["key"]]) for row in win_rows],
        "contests": contest_rows, "players": side_players, "areas": list(ca.names),
        "area_cells": cells_in, "walk": _runs(walk),
    }


# ---- codec ----------------------------------------------------------------

def _z(obj) -> bytes:
    return zlib.compress(json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8"))


def encode(record: dict) -> tuple:
    cells = {"walk": record["walk"], "windows": {w["key"]: w["cells"] for w in record["windows"]}}
    states = {k: v for k, v in record.items() if k != "walk"}
    states["windows"] = [{k: v for k, v in w.items() if k != "cells"} for w in record["windows"]]
    return _z(cells), _z(states)


def decode(cells_bytes, area_states_bytes) -> dict:
    out = json.loads(zlib.decompress(area_states_bytes))
    if cells_bytes is not None:
        cells = json.loads(zlib.decompress(cells_bytes))
        out["walk"] = cells["walk"]
        for w in out["windows"]:
            w["cells"] = cells["windows"][w["key"]]
    return out


def cell_mask(record: dict, window_key: str, which: str) -> np.ndarray:
    for w in record["windows"]:
        if w["key"] == window_key:
            return _unpack(w["cells"][which])
    raise KeyError(window_key)
