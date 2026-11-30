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
from app.replays.control_reasons import SIGHT_SOUND  # noqa: E402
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
    """Visits shorter than `dwell` seconds are merged into the previous kept visit; short visits before the first
    kept one are merged forward into it (the kept visit then starts at the first visit's t0 and has the next kept
    region: the owner's ruling of 2026-11-29). When the visit after a merged one is the kept visit's own region,
    they join. Each kept visit spans from its first sample to the last sample of what was merged into it. A round
    whose visits are all shorter than `dwell` keeps one visit: the longest one's region (ties the first), spanning
    the whole round."""
    out: list[list] = []
    lead = None                         # where the short visits before the first kept visit began
    for region, t0, t1 in visit_list:
        short = _length((region, t0, t1)) < dwell - _EPS
        if not out:
            if short:
                lead = t0 if lead is None else lead
            else:
                out.append([region, t0 if lead is None else lead, t1])
        elif out[-1][0] == region:
            out[-1][2] = t1
        elif short:
            out[-1][2] = t1
        else:
            out.append([region, t0, t1])
    if not out and visit_list:
        longest = max(visit_list, key=_length)          # max keeps the first of equal lengths
        out.append([longest[0], visit_list[0][1], visit_list[-1][2]])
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


# --- W4: triggers, timing and plant classes (R10, R11, D8) -------------------------------------------------

LOOKBACKS_S = (5.0, 10.0)
STAY_S = 10.0


SITE_SUPERS = frozenset({"A", "B", "C"})
# R10: sounds only. control_reasons.SIGHT_SOUND ("seen", "footsteps", "gunfire", "damage", "kill", "tap", "orb")
# minus seen, kill and damage, so a sight, a hit, a kill or the plant is never also "heard".
HEARD = frozenset(SIGHT_SOUND) - {"seen", "kill", "damage"}
_KIND_ORDER = ("seen", "heard", "teammate_death", "reveal", "plant")
FUTURE_S = 15.0                 # R12: a move's value looks this far past its departure
VALUE_STEP_S = 2.0              # R12: moments are sampled this often


def _region_of_cell(geo, regions, cell):
    return None if cell is None else regions[snap_walkable(geo, cell)[0]]


def _region_at(rnd, geo, regions, slot, t):
    return _region_of_cell(geo, regions, cell_at(rnd, geo, slot, t))


def _planted_at(blob) -> float | None:
    times = [float(e["t"]) for e in ((blob.get("player_state") or {}).get("spike") or [])
             if e.get("s") == "planted" and e.get("t") is not None]
    return min(times) if times else None


def _candidates(rnd, ctl, blob, regions, geo, mover, lo, hi) -> list[tuple]:
    """[(t, kind, enemy_region)] of every R10 event in [lo, hi] for the mover's team."""
    group = rnd.team[mover]
    out = []
    if ctl is not None:
        for slot, runs in (ctl.knew.get(group) or {}).items():
            for t0, _t1, u, v in runs:
                if lo <= t0 <= hi:
                    x, y = geo.px_of_uv(u, v)
                    out.append((float(t0), "seen", _region_of_cell(geo, regions, geo.cell_of_px(x, y))))
        for t, slot, reason, _kind in ctl.knowledge_events.get(group) or []:
            if reason in HEARD and lo <= t <= hi:
                out.append((float(t), "heard", _region_at(rnd, geo, regions, int(slot), t)))
    for slot, t in rnd.deaths():
        if slot != mover and rnd.team.get(slot) == group and lo <= t <= hi:
            out.append((float(t), "teammate_death", None))
    for t0, _t1, by, target in rnd.reveals:
        if by is not None and rnd.team.get(by) == group and rnd.team.get(target) != group and lo <= t0 <= hi:
            out.append((float(t0), "reveal", _region_at(rnd, geo, regions, target, t0)))
    plant = _planted_at(blob)
    if plant is not None and lo <= plant <= hi:
        out.append((plant, "plant", None))
    return out


def trigger(rnd, ctl, blob, regions, geo, move, mover) -> dict:
    """R10/D8: for each lookback L in LOOKBACKS_S the last event in [depart_t - L, depart_t] that the mover's team
    had: an enemy seen (a `ctl.knew[group]` run starting in it), heard (a knowledge row whose reason is in HEARD), a
    teammate's death, a util reveal of an enemy by a teammate (or the mover), or the plant. The latest wins; ties go
    in that order. {L: {kind, t, enemy_region, control}}; kind "none" when the window holds nothing. `control` is
    False when `ctl` is None (then seen and heard cannot appear). `enemy_region` is the region of the enemy then
    for seen, heard and reveal, else None."""
    depart = float(move["depart_t"])
    out = {}
    for L in LOOKBACKS_S:
        found = _candidates(rnd, ctl, blob, regions, geo, mover, depart - L, depart)
        if found:
            t, kind, region = max(found, key=lambda c: (c[0], -_KIND_ORDER.index(c[1])))
            row = {"kind": kind, "t": t, "enemy_region": region}
        else:
            row = {"kind": "none", "t": None, "enemy_region": None}
        row["control"] = ctl is not None
        out[L] = row
    return out


def _fight_times(rnd, blob, geo, regions, region, after) -> list[float]:
    """Times after `after` of a cross-team damage run or kill with either player in `region`. A damage run is
    [t, t1]: one still going at `after` counts from `after` (and is placed where the players were then)."""
    out = []
    for row in blob.get("util") or ():
        if row.get("k") != "damage":
            continue
        by, target, t = row.get("by"), row.get("target"), row.get("t")
        if by is None or target is None or t is None:
            continue
        end = float(t) if row.get("t1") is None else max(float(t), float(row["t1"]))
        if end < after:
            continue
        t = max(float(t), after)
        if rnd.team.get(by) is None or rnd.team.get(target) is None or rnd.team[by] == rnd.team[target]:
            continue
        if region in (_region_at(rnd, geo, regions, by, t), _region_at(rnd, geo, regions, target, t)):
            out.append(t)
    for t, killer, victim in rnd.kills:
        if t < after or rnd.team.get(killer) is None or rnd.team.get(victim) is None \
                or rnd.team[killer] == rnd.team[victim]:
            continue
        if region in (_region_at(rnd, geo, regions, killer, t), _region_at(rnd, geo, regions, victim, t)):
            out.append(float(t))
    return out


def timing(rnd, blob, regions, geo, move, trigger_t, plant_t) -> dict:
    """R11: {trigger_to_depart (None without a trigger), depart_to_arrive, arrive_vs_plant (arrive - plant: positive
    after, None without a plant), plant_class ("before_plant" | "after_plant" | "no_plant"),
    first_fight_after_arrive_s (None when no fight)}. The first fight is a cross-team damage or kill after arrive_t
    with either player in `move["to"]` (any pair, not only the mover's)."""
    depart, arrive = float(move["depart_t"]), float(move["arrive_t"])
    if plant_t is None:
        cls, vs = "no_plant", None
    else:
        vs = round(arrive - plant_t, 6)
        cls = "before_plant" if arrive < plant_t else "after_plant"
    fights = _fight_times(rnd, blob, geo, regions, move["to"], arrive)
    return {
        "trigger_to_depart": None if trigger_t is None else round(depart - trigger_t, 6),
        "depart_to_arrive": round(arrive - depart, 6),
        "arrive_vs_plant": vs, "plant_class": cls,
        "first_fight_after_arrive_s": round(min(fights) - arrive, 6) if fights else None,
    }


def stayed_while_other_fell(rnd, blob, regions, geo, plant_t, planter, defenders) -> list:
    """R11: the defenders (slots) alive in a site region at the plant (a region whose super is A, B or C) other than
    the planter's own site region, who did not leave it within STAY_S of the plant. Leaving is a kept visit
    (dwell DWELLS_S[0]) in another region; dying in place is not leaving. Empty when the planter has no site
    region at the plant."""
    planter_region = _region_at(rnd, geo, regions, planter, plant_t)
    if planter_region not in SITE_SUPERS:
        return []
    out = []
    for s in sorted(defenders):
        if not rnd.alive(s, plant_t):
            continue
        region = _region_at(rnd, geo, regions, s, plant_t)
        if region not in SITE_SUPERS or region == planter_region:
            continue
        raw = visits(rnd, geo, regions, s, plant_t, plant_t + STAY_S)
        if raw and all(v[0] == region for v in kept(raw, DWELLS_S[0])):
            out.append(s)
    return out


def state_at(rnd, plant_t, t, t_decided) -> dict:
    """R12 input: {a, d, planted} at `t` (attackers and defenders alive, by the round's side link; planted when
    plant_t <= t), or {"decided": True} once t is past t_decided (W5 values that as the round's result)."""
    if t > t_decided + _EPS:
        return {"decided": True}
    sides = getattr(rnd, "group_side", None) or {}
    if not sides:
        raise ValueError("the round has no side link")
    a = d = 0
    for s, g in rnd.team.items():
        if rnd.alive(s, t):
            a += sides.get(g) == "attack"
            d += sides.get(g) == "defense"
    return {"a": a, "d": d, "planted": plant_t is not None and plant_t <= t + _EPS}


def value_samples(rnd, plant_t, moves_by_team, side_of_team, t_start, t_decided) -> list:
    """R12 inputs: every VALUE_STEP_S from t_start to t_decided, one row per team {t, team, side, now, later,
    t_plant, starts}. `later` is the state FUTURE_S on; `starts` maps "<from>><to>" to the depart_t of the team's
    moves of that kind (the moves given, dwell 5). Each given move dict also gets `state_depart` and
    `state_later` (the states at depart_t and depart_t + FUTURE_S, read at those exact times)."""
    teams = sorted(set(rnd.team.values()))
    starts: dict = {}
    for team in teams:
        kinds: dict = {}
        for m in moves_by_team.get(team) or []:
            kinds.setdefault(f"{m['from']}>{m['to']}", []).append(m["depart_t"])
            m["state_depart"] = state_at(rnd, plant_t, m["depart_t"], t_decided)
            m["state_later"] = state_at(rnd, plant_t, m["depart_t"] + FUTURE_S, t_decided)
        starts[team] = kinds
    rows = []
    k = 0
    while t_start + k * VALUE_STEP_S <= t_decided + _EPS:
        t = t_start + k * VALUE_STEP_S
        k += 1
        now, later = state_at(rnd, plant_t, t, t_decided), state_at(rnd, plant_t, t + FUTURE_S, t_decided)
        for team in teams:
            rows.append({"t": t, "team": team, "side": side_of_team.get(team), "now": now, "later": later,
                         "t_plant": plant_t, "starts": {key: list(v) for key, v in starts[team].items()}})
    return rows
