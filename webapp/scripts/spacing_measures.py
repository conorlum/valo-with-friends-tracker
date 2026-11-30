"""Pure spacing measurements over decoded round blobs: could a teammate have traded a death?

No database or fetching: callers supply a RoundInputs, its blob and the page's kill rows. Slots are the only
player identifiers returned. Rules: the build folder's PLAN.md (D2, D4, R1-R5).

A death is classed at each window W in WINDOWS_S as "traded", "tradeable_not_traded", "untradeable" or "na".
Reach is a path distance along the walk grid at RUN_MPS (never `topology.dist`, which counts a diagonal as one
step): the engine's own arrival relaxation, `topology_for(geo).spread`.
"""

from __future__ import annotations

from collections import OrderedDict
import math
from pathlib import Path
import sys

import numpy as np

WEBAPP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WEBAPP_ROOT))

from app.control import engine  # noqa: E402
from app.control.geometry import GRID  # noqa: E402
from app.control.route_runtime import topology_for  # noqa: E402
from app.moments.constants import TRADE_WINDOW_S  # noqa: E402
from app.moments.fights import _aimed_at  # noqa: E402

RUN_MPS = 5.4                       # rifle out
WINDOWS_S = (1.5, 3.0, 5.0, 10.0)
DISABLING = {"concussed", "stunned", "pulled", "levitated", "detained"}
_EPS = 0.05                         # alive counts and positions are read this long before a death
FIGHT_LOOKBACK_S = 3.0
SPREAD_STEP_S = 2.0                 # R7: team spread and pair spacing are sampled this often
GROUP_M = 15.0                      # R7: members of a group are each within this path distance of another member

# The weapons a kill proves its killer was there and exposed with: app/scoring/impact.py:602
# `_KILL_PROVES_KILLER_ALIVE` (guns, Melee and the agent guns Blade Storm, Overdrive, Headhunter, Tour De Force)
# plus "Warden", which that set lacks. Copied, not imported (impact.py is not DB-free); a test pins that it covers
# app.moments.constants.GUN_CLASS and the non-"ability" names of app/replays/guns.json.
GUNS = frozenset({
    "Classic", "Shorty", "Frenzy", "Ghost", "Sheriff", "Stinger", "Spectre", "Bucky", "Judge",
    "Bulldog", "Guardian", "Phantom", "Vandal", "Marshal", "Outlaw", "Operator", "Ares", "Odin",
    "Bandit", "Melee", "Blade Storm", "Overdrive", "Headhunter", "Tour De Force",
    "Warden",
})
GENERIC_WEAPONS = {"Weapon", "Primary", "Unknown"}


def snap_walkable(geo, cell: int) -> tuple[int, bool]:
    """(`cell`, False) when it is walkable, else (the nearest walkable cell by flat distance between cell centres,
    True). A cell with no walkable cell on the map comes back unchanged and unsnapped."""
    walk = geo.walk.ravel()
    if walk[cell]:
        return int(cell), False
    free = np.flatnonzero(walk)
    if not len(free):
        return int(cell), False
    centres = geo.centres[: GRID * GRID]
    d = ((centres[free] - centres[cell]) ** 2).sum(1)
    return int(free[int(np.argmin(d))]), True


class Paths:
    """Path metres from a cell to every node, cached (least recently used, at most `cache_size` arrays).
    `topo` is `topology_for(geo)`; `.metres(cell)` is float32 with NaN where unreachable."""

    def __init__(self, geo, cache_size: int = 2000):
        self.geo = geo
        self.topo = topology_for(geo)
        self.links = engine.special_links(geo)
        self.cache_size = cache_size
        self._cache: OrderedDict[int, np.ndarray] = OrderedDict()

    def metres(self, cell: int) -> np.ndarray:
        cell = int(cell)
        hit = self._cache.get(cell)
        if hit is not None:
            self._cache.move_to_end(cell)
            return hit
        geo = self.geo
        seed = np.full(geo.n, np.inf)
        seed[cell] = 0.0
        out = self.topo.spread(seed, geo.walk_n, np.zeros(geo.n), np.inf, geo.cell_m, self.links, quiet=True)
        arr = np.where(np.isfinite(out), out, np.nan).astype(np.float32)
        self._cache[cell] = arr
        while len(self._cache) > self.cache_size:
            self._cache.popitem(last=False)
        return arr

    def clear(self) -> None:
        self._cache.clear()

    def __len__(self) -> int:
        return len(self._cache)


def cell_at(rnd, geo, slot: int, t: float):
    p = rnd.pos(slot, t)
    if p is None:
        return None
    return geo.cell_of_px(p[0], p[1])


def disabled(rnd, blob: dict, slot: int, t: float):
    """R4: why `slot` can't trade at t: "blinded", "nearsighted", or a disabling status's name; else None."""
    if any(a <= t < b for a, b in rnd.flashed.get(slot, [])):
        return "blinded"
    if any(a <= t < b for a, b in rnd.nearsight.get(slot, [])):
        return "nearsighted"
    for row in blob.get("util") or ():
        if row.get("k") == "status" and row.get("target") == slot and row.get("status") in DISABLING:
            t0 = float(row["t"])
            t1 = row.get("t1")
            if t0 <= t <= (t0 if t1 is None else float(t1)):
                return row["status"]
    return None


def facing(rnd, viewer: int, t: float, x: float, y: float) -> bool:
    """Whether (x, y) px is inside the viewer's field of view: within FOV_HALF of their yaw at t (read as
    app/control/utility.py `_sees_point` reads it). False without a position."""
    p = rnd.pos(viewer, t)
    if p is None:
        return False
    off = abs((math.degrees(math.atan2(y - p[1], x - p[0])) - p[2] + 180) % 360 - 180)
    return off <= engine.FOV_HALF


def in_fight(rnd, blob: dict, slot: int, t: float, killer: int, opponents) -> bool:
    """R5: `slot` dealt or took cross-team damage with an enemy other than `killer`, or fired a shot aimed at one,
    within [t - 3, t]. A damage row is a run [t, t1]: it counts when it overlaps the window, whenever it began."""
    others = [o for o in opponents if o != killer]
    lo = t - FIGHT_LOOKBACK_S
    for row in blob.get("util") or ():
        k, rt = row.get("k"), row.get("t")
        if rt is None or rt > t:
            continue
        if k == "damage":
            end = rt if row.get("t1") is None else max(rt, row["t1"])
            if end >= lo and ((row.get("by") == slot and row.get("target") in others)
                              or (row.get("target") == slot and row.get("by") in others)):
                return True
        elif rt >= lo and k == "shot" and row.get("by") == slot and others and _aimed_at(rnd, row, others):
            return True
    return False


def _weapon(page_kills, i) -> str | None:
    row = (page_kills or {}).get(str(i))
    if row is None:
        row = (page_kills or {}).get(i)
    weapon = (row or {}).get("weapon")
    return weapon or None


def _sample_times(t_start: float, t_end: float) -> list[float]:
    out, k = [], 0
    while t_start + k * SPREAD_STEP_S <= t_end + 1e-9:
        out.append(t_start + k * SPREAD_STEP_S)
        k += 1
    return out


def _walk_cells(rnd, paths: Paths, t: float, slots) -> dict[int, int]:
    """Walkable cell of each slot alive at t with a position; the others are left out."""
    out = {}
    for s in sorted(slots):
        if not rnd.alive(s, t):
            continue
        cell = cell_at(rnd, rnd.geo, s, t)
        if cell is not None:
            out[s] = snap_walkable(rnd.geo, cell)[0]
    return out


def _pair_m(paths: Paths, cells: dict[int, int], a: int, b: int):
    """Path metres between two slots (a's search, else b's when a's is NaN); None when unreachable."""
    d = paths.metres(cells[a])[cells[b]]
    if math.isnan(d):
        d = paths.metres(cells[b])[cells[a]]
    return None if math.isnan(d) else float(d)


def spread(rnd, paths: Paths, t_start: float, t_end: float) -> list[dict]:
    """R7: every SPREAD_STEP_S from t_start to t_end, per team with at least 2 alive players that have a position:
    {t, team, side, alive, mean_pair_m, largest_group, unreachable_pairs}. `side` is the team's "attack" or
    "defense" from the round's link, None when the link names none. A player without a position at t is left out of
    that sample (and of `alive`). Pairs with no path either way are skipped and counted in `unreachable_pairs`;
    `mean_pair_m` is None if every pair was unreachable. `largest_group` is the biggest connected component of the
    "path <= GROUP_M" graph."""
    teams: dict = {}
    for s, g in rnd.team.items():
        teams.setdefault(g, []).append(s)
    group_side = getattr(rnd, "group_side", {}) or {}
    out = []
    for t in _sample_times(t_start, t_end):
        for team in sorted(teams):
            cells = _walk_cells(rnd, paths, t, teams[team])
            slots = sorted(cells)
            if len(slots) < 2:
                continue
            parent = {s: s for s in slots}

            def find(x):
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x

            dists, skipped = [], 0
            for i, a in enumerate(slots):
                for b in slots[i + 1:]:
                    d = _pair_m(paths, cells, a, b)
                    if d is None:
                        skipped += 1
                        continue
                    dists.append(d)
                    if d <= GROUP_M:
                        parent[find(a)] = find(b)
            sizes: dict = {}
            for s in slots:
                sizes[find(s)] = sizes.get(find(s), 0) + 1
            out.append({
                "t": t, "team": team, "side": group_side.get(team), "alive": len(slots),
                "mean_pair_m": _round(sum(dists) / len(dists)) if dists else None,
                "largest_group": max(sizes.values()), "unreachable_pairs": skipped,
            })
    return out


def pair_spacing(rnd, paths: Paths, t_start: float, t_end: float) -> dict:
    """R6: {(a, b): [path metres per sample]} for same-team pairs (a < b) alive together with positions, one value
    per SPREAD_STEP_S sample from t_start to t_end. Samples where the pair has no path are skipped."""
    teams: dict = {}
    for s, g in rnd.team.items():
        teams.setdefault(g, []).append(s)
    out: dict = {}
    for t in _sample_times(t_start, t_end):
        for team in teams:
            cells = _walk_cells(rnd, paths, t, teams[team])
            slots = sorted(cells)
            for i, a in enumerate(slots):
                for b in slots[i + 1:]:
                    d = _pair_m(paths, cells, a, b)
                    if d is not None:
                        out.setdefault((a, b), []).append(d)
    return out


def _round(x, nd=3):
    return None if x is None else round(float(x), nd)


def deaths(rnd, blob: dict, page_kills, paths: Paths) -> list[dict]:
    """One row per R1 death. `page_kills` = the page's `ctx["rounds"][str(n)]["kills"]`: {str(kill i): {"weapon"}}."""
    geo = rnd.geo
    live = [k for k in rnd.kills if k[0] <= rnd.t_decided]
    out = []
    for k in blob.get("kills") or []:
        killer, victim, t = k.get("killer"), k.get("victim"), k.get("t")
        if killer is None or victim is None or killer == victim or t is None:
            continue
        t = float(t)
        if t > rnd.t_decided or killer not in rnd.team or victim not in rnd.team:
            continue
        out.append(_death(rnd, blob, geo, live, page_kills, paths, k.get("i"), t, int(killer), int(victim)))
    return out


def _death(rnd, blob, geo, live, page_kills, paths, i, t, killer, victim) -> dict:
    before = t - _EPS
    team = rnd.team[victim]
    mates = [s for s, g in rnd.team.items() if g == team and s != victim and rnd.alive(s, before)]
    opponents = [s for s, g in rnd.team.items() if g != team]
    weapon = _weapon(page_kills, i)
    generic = weapon in GENERIC_WEAPONS
    coverage: list[str] = []

    na = None
    if not mates:
        na = "last_alive"
    elif weapon is not None and not generic and weapon not in GUNS:
        na = "util_or_spike"

    trade = next(((t2, k2) for t2, k2, v2 in live if v2 == killer and k2 in rnd.team
                  and rnd.team[k2] == team and k2 != victim and 0 <= t2 - t <= TRADE_WINDOW_S), None)
    traded, traded_by, traded_after = trade is not None, None, None
    if trade is not None:
        traded_by, traded_after = trade[1], _round(trade[0] - t, 2)

    # The killer's cell (snapped to walkable) and the cells it sees at the death, smokes of that moment included.
    killer_snapped, sight = False, None
    kp = rnd.pos(killer, before)
    kcell = None if kp is None else geo.cell_of_px(kp[0], kp[1])
    if kcell is None:
        coverage.append("killer_position_missing")
    else:
        kcell, killer_snapped = snap_walkable(geo, kcell)
        if killer_snapped:
            coverage.append("killer_cell_snapped")
        sight = np.flatnonzero(engine.seen_from(geo, np.array([kcell]), rnd.smokes_at(t)) & geo.walk_n)

    vcell = cell_at(rnd, geo, victim, before)
    if vcell is None:
        coverage.append("victim_position_missing")
    else:
        vcell, snapped = snap_walkable(geo, vcell)
        if snapped:
            coverage.append("victim_cell_snapped")

    rows = []
    for s in sorted(mates):
        cell = cell_at(rnd, geo, s, before)
        if cell is None:
            coverage.append(f"mate_position_missing:{s}")
            continue
        cell, snapped = snap_walkable(geo, cell)
        if snapped:
            coverage.append(f"mate_cell_snapped:{s}")
        m = paths.metres(cell)
        path_m = None if vcell is None or math.isnan(m[vcell]) else float(m[vcell])
        reach = None
        if sight is not None and len(sight):
            reached = m[sight]
            reached = reached[~np.isnan(reached)]
            if len(reached):
                reach = float(reached.min()) / RUN_MPS
        why = disabled(rnd, blob, s, before)
        rows.append({
            "slot": s, "path_m": _round(path_m), "reach_s": _round(reach), "disabled": why,
            "facing": None if kp is None else facing(rnd, s, t, kp[0], kp[1]),
            "in_fight": in_fight(rnd, blob, s, t, killer, opponents),
        })

    reachable = [r for r in rows if r["reach_s"] is not None]
    with_path = [r for r in rows if r["path_m"] is not None]
    near = min(with_path, key=lambda r: (r["path_m"], r["slot"])) if with_path else None
    best = [r["reach_s"] for r in reachable if r["disabled"] is None]

    if sight is not None and rows and not reachable:
        coverage.append("no_reachable_sight_cell")      # every positioned mate: no path to a cell that sees the killer
    # R1 order: last alive > util or spike > traded > the W classes. Where a W class would be decided without the
    # positions to decide it (the killer's, or every alive mate's), the death is n/a, not a guess.
    if na is None and not traded and (sight is None or not rows):
        na = "no_position"

    trader = next((r for r in rows if r["slot"] == traded_by), None)
    trader_reach = trader["reach_s"] if trader is not None and trader["disabled"] is None else None

    classes, could_have, disabled_in_reach, pair, trader_in_reach = {}, {}, {}, {}, {}
    for w in WINDOWS_S:
        able = [r["slot"] for r in reachable if r["disabled"] is None and r["reach_s"] <= w]
        disabled_in_reach[w] = sum(1 for r in reachable if r["disabled"] is not None and r["reach_s"] <= w)
        trader_in_reach[w] = None if trader_reach is None else trader_reach <= w
        pair[w] = None
        could_have[w] = []
        if na:
            classes[w] = "na"
        elif traded:
            classes[w] = "traded"
        elif able:
            classes[w] = "tradeable_not_traded"
            could_have[w] = able
        else:
            classes[w] = "untradeable"
            if near is not None:
                pair[w] = [victim, near["slot"]]

    return {
        "i": i, "t": t, "victim": victim, "killer": killer, "weapon": weapon, "generic_weapon": generic,
        "na": na, "traded": traded, "traded_by": traded_by, "traded_after_s": traded_after,
        "trader_reach_s": trader_reach, "trader_in_reach": trader_in_reach,
        "killer_snapped": killer_snapped, "mates": rows,
        "nearest_slot": None if near is None else near["slot"],
        "nearest_path_m": None if near is None else near["path_m"],
        "reach_best_s": min(best) if best else None,
        "classes": classes, "could_have": could_have, "disabled_in_reach": disabled_in_reach, "pair": pair,
        "coverage": coverage,
    }
