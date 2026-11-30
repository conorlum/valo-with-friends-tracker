"""Pure region visits and moves over decoded round blobs: where each player was, and when they changed region.

No database or fetching. Slots are the only player identifiers. Rules: the build folder's PLAN.md (D6, D7, R8, R9).

A region is the `super` of the nearest callout by walking distance (`region_map`). A player's region is sampled at
REGION_HZ (`visits`); a visit is a run of samples in one region; at a dwell D a visit shorter than D is merged into
the previous kept visit (`kept`); a move is the change between two kept visits (`moves`).
"""

from __future__ import annotations

import json
from pathlib import Path
import sys

import numpy as np

WEBAPP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WEBAPP_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.control.geometry import GRID  # noqa: E402
from spacing_measures import Paths, cell_at, snap_walkable  # noqa: E402

REGION_HZ = 2
DWELLS_S = (2.0, 5.0, 10.0)
OVERRIDES_PATH = Path(__file__).resolve().parent / "spacing_regions.json"
_EPS = 1e-9


def load_overrides(path: Path | str = OVERRIDES_PATH) -> dict:
    """{map: [{"u", "v", "r_m", "super"}]} from the JSON file; keys starting with "_" (the comment) are ignored."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return {k: v for k, v in data.items() if not str(k).startswith("_")}


def _entries(source, map_name: str) -> list:
    if not source:
        return []
    return list(source.get(map_name) or [])


def region_map(map_name: str, geo, paths: Paths, callouts, overrides=None):
    """(regions, snapped): `regions` is an object array of GRID * GRID cells holding, for each walkable cell, the
    `super` of the callout with the least walking distance (None where no callout is reachable, and on unwalkable
    cells); `snapped` is the names of the callouts whose cell was not walkable and was moved to the nearest walkable
    cell by flat distance. A callout with no walkable cell on the map is skipped and not listed.
    `callouts` is {map: [{name, super, u, v}]}; `overrides` is {map: [{"u", "v", "r_m", "super"}]}, applied last: the
    walkable cells within r_m (flat, metres) of (u, v) take the override's super."""
    n = GRID * GRID
    walk = geo.walk.ravel()[:n]
    regions = np.full(n, None, dtype=object)
    best = np.full(n, np.inf)
    snapped: list[str] = []
    for c in _entries(callouts, map_name):
        x, y = geo.px_of_uv(c["u"], c["v"])
        cell, was_snapped = snap_walkable(geo, geo.cell_of_px(x, y))
        if not walk[cell]:
            continue
        if was_snapped:
            snapped.append(c["name"])
        d = np.asarray(paths.metres(cell))[:n].astype(np.float64)
        d = np.where(np.isnan(d), np.inf, d)
        better = walk & (d < best)
        best[better] = d[better]
        regions[better] = c["super"]
    centres = geo.centres[:n]
    for o in _entries(overrides, map_name):
        x, y = geo.px_of_uv(o["u"], o["v"])
        flat = np.sqrt(((centres - np.array([x, y])) ** 2).sum(1)) * geo.m_per_px
        regions[walk & (flat <= o["r_m"])] = o["super"]
    return regions, snapped


def visits(rnd, geo, regions, slot: int, t_start: float, t_end: float) -> list[tuple]:
    """[(region, t0, t1)] from samples every 1 / REGION_HZ s from t_start to t_end, stopping at the slot's death.
    t0 and t1 are the first and last sample in the region. A sample with no position or no region extends the
    current visit (before any visit it is dropped)."""
    out: list[list] = []
    step = 1.0 / REGION_HZ
    k = 0
    while True:
        t = t_start + k * step
        if t > t_end + _EPS or not rnd.alive(slot, t):
            break
        k += 1
        cell = cell_at(rnd, geo, slot, t)
        region = None if cell is None else regions[snap_walkable(geo, cell)[0]]
        if region is None:
            if out:
                out[-1][2] = t
            continue
        if out and out[-1][0] == region:
            out[-1][2] = t
        else:
            out.append([region, t, t])
    return [(r, a, b) for r, a, b in out]


def _length(v) -> float:
    return v[2] - v[1] + 1.0 / REGION_HZ        # each sample stands for 1 / REGION_HZ s


def kept(visit_list, dwell: float) -> list[tuple]:
    """Visits shorter than `dwell` seconds are merged into the previous kept visit (the first is always kept). When
    the visit after a merged one is the kept visit's own region, they join. Each kept visit spans from its first
    sample to the last sample of what was merged into it."""
    out: list[list] = []
    for region, t0, t1 in visit_list:
        if not out:
            out.append([region, t0, t1])
        elif out[-1][0] == region:
            out[-1][2] = t1
        elif _length((region, t0, t1)) < dwell - _EPS:
            out[-1][2] = t1
        else:
            out.append([region, t0, t1])
    return [tuple(v) for v in out]


def moves(kept_visits, raw_visits) -> list[dict]:
    """[{from, to, via, depart_t, arrive_t}] for each change between consecutive kept visits. depart_t is the last
    raw sample in `from` before the change; arrive_t the first raw sample of the kept `to` visit; `via` the regions
    of the short raw visits in between (consecutive repeats collapsed)."""
    out = []
    for a, b in zip(kept_visits, kept_visits[1:]):
        span = [v for v in raw_visits if a[1] - _EPS <= v[1] < b[1] - _EPS]
        last = max(i for i, v in enumerate(span) if v[0] == a[0])
        via: list = []
        for v in span[last + 1:]:
            if not via or via[-1] != v[0]:
                via.append(v[0])
        out.append({"from": a[0], "to": b[0], "via": via, "depart_t": span[last][2], "arrive_t": b[1]})
    return out


def sequence(kept_visits) -> str:
    return " > ".join(str(v[0]) for v in kept_visits)
