"""Attacking site takes, found from tracks and util casts: pure detection, no database and no files.

Rules R1-R7 of the execute-timing build (site regions, entrances, entries, takes, take util, kinds of take, seeding
of chokes' `site`). Callers pass plain lists and dicts; `scripts/execute_review.py` does the loading.
"""
from __future__ import annotations

import math
from collections import defaultdict

import numpy as np
from scipy import ndimage

from app.replays.choke_assets import Choke

SITE_MARGIN_M = 3.0
MIN_PART_CELLS = 30
ENTRANCE_LOOK_S = 6.0
TAKE_GAP_S = 8.0
UTIL_PRE_S = 8.0
UTIL_POST_S = 3.0
FAKE_WINDOW_S = 20.0
SEED_LOOK_S = 6.0
SEED_SHARE = 0.10
COUNTED_KINDS = {"smoke", "blind", "status", "damaging", "info", "wall", "device"}

UV_SCALE = 10000
GRID_SIZE = 1024
CHOKE_GRID = 128


class Regions:
    """Site letter of every cell of a padded 1024 grid; `site_at(u, v)` is None outside it or outside every site."""

    def __init__(self, grid: np.ndarray, x0: int, y0: int, pad: int, sites: set[str]):
        self._grid, self._x0, self._y0, self._pad = grid, x0, y0, pad
        self.sites = set(sites)

    def site_at(self, u: float, v: float) -> str | None:
        x = math.floor(u / UV_SCALE * GRID_SIZE) - self._x0 + self._pad
        y = math.floor(v / UV_SCALE * GRID_SIZE) - self._y0 + self._pad
        h, w = self._grid.shape
        if not (0 <= x < w and 0 <= y < h):
            return None
        return self._grid[y, x] or None


def site_regions(zone_grids, site_callouts, metres_per_cell: float) -> Regions:
    """R1: the zone's connected parts (4-connectivity), each named by the nearest "<X> Site" callout's `super`,
    grown to SITE_MARGIN_M. The grid is padded first, since the stored box has only a few cells of margin."""
    x0, y0, width, height, zone_bytes, _walk = zone_grids
    margin_cells = SITE_MARGIN_M / metres_per_cell
    pad = math.ceil(margin_cells) + 1
    zone = np.frombuffer(bytes(zone_bytes), dtype=np.uint8).reshape(height, width) > 0
    padded = np.pad(zone, pad)
    labels, count = ndimage.label(padded)
    callouts = [c for c in site_callouts if str(c.get("name", "")).endswith(" Site")]
    names = [""] + [""] * count          # part label -> site letter ("" = ignored)
    if count and callouts:
        sizes = np.bincount(labels.ravel(), minlength=count + 1)
        points = [((c["u"] / UV_SCALE * GRID_SIZE - x0 + pad), (c["v"] / UV_SCALE * GRID_SIZE - y0 + pad), c["super"])
                  for c in callouts]
        for part in range(1, count + 1):
            if sizes[part] < MIN_PART_CELLS:
                continue
            ys, xs = np.nonzero(labels == part)
            best = None
            for px, py, letter in points:
                d = float(np.min((xs + .5 - px) ** 2 + (ys + .5 - py) ** 2))
                if best is None or d < best[0]:
                    best = (d, letter)
            names[part] = best[1]
    letters = sorted({n for n in names if n})
    index = {n: i + 1 for i, n in enumerate(letters)}
    lookup = np.array([index.get(n, 0) for n in names], dtype=np.int32)
    site_idx = lookup[labels]
    if letters:
        dist, (iy, ix) = ndimage.distance_transform_edt(site_idx == 0, return_indices=True)
        grown = np.where(dist <= margin_cells + 1e-9, site_idx[iy, ix], 0)
    else:
        grown = site_idx
    names_arr = np.array([None] + letters, dtype=object)
    return Regions(names_arr[grown], x0, y0, pad, set(letters))


def entrances(chokes, sites) -> dict[str, dict[int, set[int]]]:
    """R2: site -> choke id -> 128-grid cells, for every choke (not deleted) that names a site."""
    out: dict[str, dict[int, set[int]]] = {}
    for choke in chokes:
        if choke.deleted or choke.site is None:
            continue
        if choke.site not in sites:
            raise ValueError(f"choke {choke.id} names site {choke.site!r}, not one of {sorted(sites)}")
        out.setdefault(choke.site, {})[choke.id] = set(choke.cells)
    return out


def cell128(u: float, v: float) -> int:
    return (min(CHOKE_GRID - 1, int(v / UV_SCALE * CHOKE_GRID)) * CHOKE_GRID
            + min(CHOKE_GRID - 1, int(u / UV_SCALE * CHOKE_GRID)))


def _cell_index(by_choke: dict[int, set[int]]) -> dict[int, int]:
    """cell -> choke id; where chokes overlap the lowest id keeps the cell."""
    out: dict[int, int] = {}
    for cid in sorted(by_choke):
        for cell in by_choke[cid]:
            out.setdefault(cell, cid)
    return out


def entries(track, alive, t_decided, regions, entrances_by_site) -> dict[str, dict]:
    """R4 for one attacker: per site {"t", "arrival", "via"}. Samples after `t_decided` or while dead are ignored."""
    samples = [(t, u, v) for t, u, v in track if t <= t_decided and alive(t)]
    sites_at = [regions.site_at(u, v) for _, u, v in samples]
    cells = [cell128(u, v) for _, u, v in samples]
    out: dict[str, dict] = {}
    for site in sorted(regions.sites):
        arrival = next((i for i, s in enumerate(sites_at) if s == site), None)
        if arrival is None:
            continue
        t_arr = samples[arrival][0]
        index = _cell_index(entrances_by_site.get(site, {}))
        entry = {"t": t_arr, "arrival": t_arr, "via": "zone"}
        for j in range(arrival, -1, -1):
            if t_arr - samples[j][0] > ENTRANCE_LOOK_S:
                break
            if cells[j] in index:
                entry = {"t": samples[j][0], "arrival": t_arr, "via": index[cells[j]]}
                break
        out[site] = entry
    return out


def takes(entries_by_slot, t_plant, plant_site, deaths, t_decided) -> list[dict]:
    """R5: per site, the first run of entries each at most TAKE_GAP_S after the one before, from its first entry
    that has such a follower. Ends at the plant on that site, the last attacker's death, or `t_decided`, and the run
    is built only from entries at or before that end (so at least two attackers entered by then; later arrivals are
    not entrants). A run starting at or after the plant on either site is no take (the round is a miss, not a later
    take).

    "Wiped" needs every attacker of the round dead, and attackers are known only from the keys of
    `entries_by_slot` and `deaths`: the caller must give every attacker of the round a key in `entries_by_slot`
    (an empty dict for one who reached no site)."""
    attackers = set(entries_by_slot) | set(deaths)
    by_site: dict[str, list[tuple[float, int, object]]] = defaultdict(list)
    for slot, per_site in entries_by_slot.items():
        for site, e in per_site.items():
            by_site[site].append((e["t"], slot, e["via"]))
    out = []
    for site in sorted(by_site):
        end, reason = t_decided, "decided"
        if attackers and all(s in deaths for s in attackers) and max(deaths.values()) < end:
            end, reason = max(deaths.values()), "wiped"
        if t_plant is not None and plant_site == site and t_plant <= end:
            end, reason = t_plant, "plant"
        # only entries at or before the take's end count: an attacker arriving after the plant, the wipe or the
        # decision is not part of the take, and two of the rest are needed (D3)
        rows = sorted((r for r in by_site[site] if r[0] <= end), key=lambda r: (r[0], r[1]))
        start = next((i for i in range(len(rows) - 1) if rows[i + 1][0] - rows[i][0] <= TAKE_GAP_S), None)
        if start is None:
            continue
        run = [rows[start]]
        for row in rows[start + 1:]:
            if row[0] - run[-1][0] > TAKE_GAP_S:
                break
            run.append(row)
        if t_plant is not None and t_plant <= run[0][0]:
            continue   # the spike was already down (either site) when the run began: not a take (D4)
        out.append({"site": site, "start": run[0][0], "end": end, "end_reason": reason,
                    "entrants": [{"slot": s, "t": t, "via": via} for t, s, via in run]})
    return out


def _landed(cast: dict) -> float:
    landed = (cast.get("signals") or {}).get("landed")
    return cast["t"] if landed is None else landed


def _counted_attack(cast: dict) -> bool:
    return cast.get("side") == "attack" and bool(set(cast.get("kinds") or ()) & COUNTED_KINDS)


def take_util(casts, take) -> list[dict]:
    """R6: counted attacking casts on the take's site landing from UTIL_PRE_S before its start to UTIL_POST_S after."""
    lo, hi = take["start"] - UTIL_PRE_S, take["start"] + UTIL_POST_S
    return [c for c in casts
            if _counted_attack(c) and c.get("area") == take["site"] and lo <= _landed(c) <= hi]


def classify(take, util) -> dict:
    """R7: dry (no take util), split (two or more entrances) and the gap between the first two entrances' first entries."""
    first: dict[object, float] = {}
    for e in sorted(take["entrants"], key=lambda e: e["t"]):
        first.setdefault(e["via"], e["t"])
    order = list(first)
    split = len(order) >= 2
    gap = round(first[order[1]] - first[order[0]], 3) if split else None
    return {"dry": not util, "split": split, "split_gap": gap, "entrances": order}


def fakes(casts, takes_list, sites=None) -> list[dict]:
    """R7: per site with no take, the first counted attacking cast there that a take on another site follows
    within FAKE_WINDOW_S. Only casts whose area is a site count (`sites`, default A, B and C), not "Mid" or the like."""
    taken = {t["site"] for t in takes_list}
    site_set = {"A", "B", "C"} if sites is None else set(sites)
    out: dict[str, dict] = {}
    for c in sorted((c for c in casts if _counted_attack(c) and c.get("area") in site_set), key=_landed):
        site = c["area"]
        if site in taken:
            continue
        t = _landed(c)
        follow = [k for k in takes_list if k["site"] != site and 0 <= k["start"] - t <= FAKE_WINDOW_S]
        if not follow:
            continue
        if site in out:
            out[site]["casts"] += 1
            continue
        nxt = min(follow, key=lambda k: k["start"])
        out[site] = {"site": site, "t": t, "casts": 1, "take_site": nxt["site"], "take_start": nxt["start"]}
    return [out[s] for s in sorted(out)]


def misses(plant_site, takes_list, entries_by_slot) -> dict | None:
    """R7: a round planted on a site with no take there, with the entries that were made at it."""
    if plant_site is None or any(t["site"] == plant_site for t in takes_list):
        return None
    return {"site": plant_site,
            "entries": {slot: per[plant_site] for slot, per in entries_by_slot.items() if plant_site in per}}


def last_choke_before(track, t_arrival, choke_cells, alive=None) -> int | None:
    """The id of the choke the attacker last stood in, within SEED_LOOK_S before `t_arrival` (the arrival sample
    included). `choke_cells` is cell -> choke id."""
    for t, u, v in reversed(track):
        if t > t_arrival or (alive is not None and not alive(t)):
            continue
        if t_arrival - t > SEED_LOOK_S:
            break
        cid = choke_cells.get(cell128(u, v))
        if cid is not None:
            return cid
    return None


def seed_sites(arrivals, chokes_by_map) -> dict[str, dict[int, str]]:
    """R3: map -> choke id -> site, for untagged chokes (not deleted, source "auto": a hand choke is never set a
    site, even one the owner left untagged on purpose) that were the last choke in at least
    SEED_SHARE of a site's first arrivals (those crossing no choke count in the total). A choke qualifying for
    two sites goes to the one with more arrivals through that choke (equal: the alphabetically first site).
    Nothing is modified."""
    total: dict[tuple[str, str], int] = defaultdict(int)
    last: dict[tuple[str, str], dict[int, int]] = defaultdict(lambda: defaultdict(int))
    for row in arrivals:
        key = (row["map"], row["site"])
        total[key] += 1
        if row.get("last_choke") is not None:
            last[key][row["last_choke"]] += 1
    out: dict[str, dict[int, str]] = {}
    for map_name, chokes in chokes_by_map.items():
        open_ids = {c.id for c in chokes if not c.deleted and c.site is None and c.source == "auto"}
        best: dict[int, tuple[int, str]] = {}
        for (m, site), n in total.items():
            if m != map_name:
                continue
            for cid, k in last[(m, site)].items():
                if cid in open_ids and k / n >= SEED_SHARE:
                    # more arrivals through this choke wins; an equal count goes to the alphabetically first site
                    if cid not in best or k > best[cid][0] or (k == best[cid][0] and site < best[cid][1]):
                        best[cid] = (k, site)
        if best:
            out[map_name] = {cid: site for cid, (_, site) in sorted(best.items())}
    return out
