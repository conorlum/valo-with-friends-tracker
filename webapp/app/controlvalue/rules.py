"""Pure rules for kept ground, windows, area control and contests.

Every function takes plain numpy arrays: no database, no blob decoding. Groups are
A (0) and B (1); mapping a group to attack or defense is the caller's job.

Kept codes: -1 unclaimed, 0 group A, 1 group B, 2 contested.
State codes: 0 none, 1/2/3 A passive/safe/active, 4/5/6 B passive/safe/active,
7 contested_active, 8 contested.
"""
from __future__ import annotations

from typing import NamedTuple

import numpy as np

RATIO = 0.90
CLAIMED = 0.50
HOLD_S = 5.0
MEAN_S = 2.0
CONTEST_S = 30.0

WINDOW_S = 5.0
MAX_PRE = 20
MAX_POST = 9
_EPS = 1e-9
_NONE = -1  # internal "no side" marker in arrays

_STATE_TO_KEPT = np.array([-1, 0, 0, 0, 1, 1, 1, 2, 2], dtype=np.int8)


class Window(NamedTuple):
    key: str
    label: str
    start: float
    end: float


# ---- R2 kept ground -------------------------------------------------------

def kept_ground(frames, unknown_a, unknown_b, times, area_of_cell):
    """Kept ground per tick, int8[T, C]. Step order matches the prototype loop."""
    frames = np.asarray(frames)
    times = np.asarray(times, dtype=float)
    area = np.asarray(area_of_cell, dtype=np.int64)
    n_areas = int(area.max()) + 1 if area.size and area.max() >= 0 else 0
    area_id = np.where(area < 0, n_areas, area)
    unknown = [np.asarray(unknown_a, dtype=bool), np.asarray(unknown_b, dtype=bool)]

    T = frames.shape[0]
    now = _STATE_TO_KEPT[frames]
    kept = np.zeros(frames.shape, dtype=np.int8)
    if T == 0:
        return kept
    cur = now[0].copy()
    last = [np.full(n_areas + 1, -1e9), np.full(n_areas + 1, -1e9)]
    for k in range(T):
        t = times[k]
        s = frames[k]
        con = s >= 7
        held = [(s >= 1) & (s <= 3), (s >= 4) & (s <= 6)]
        active = [s == 3, s == 6]
        new = cur.copy()
        new[(cur == 2) & ~con] = -1
        new[con] = 2
        recent = []
        for g in (0, 1):
            last[g][np.unique(area_id[active[g]])] = t
            recent.append(t - last[g][area_id] <= 5.0)
            new[held[g] & recent[g] & ~con] = g
        for g in (0, 1):
            new[held[g] & ~recent[g] & (new == 1 - g)] = -1
        for g in (0, 1):
            new[(new == g) & unknown[g][k] & ~held[g]] = -1
        kept[k] = new
        cur = new
    return kept


# ---- R1 windows -----------------------------------------------------------

def windows(times_end, plant, t_decided):
    """Pre-plant and post-plant windows that end by t_decided.

    `times_end` (the last tick's time) is accepted for the caller's convenience; a
    window's validity is decided by `t_decided` alone, as R1 says.
    """
    out: list[Window] = []
    limit = plant if plant is not None else t_decided
    k = 0
    while k < MAX_PRE and WINDOW_S * k < limit:
        start, end = WINDOW_S * k, WINDOW_S * k + WINDOW_S
        if end <= t_decided:
            out.append(Window(f"pre:{k}", f"{int(start)}-{int(end)} s", start, end))
        k += 1
    if plant is not None:
        for j in range(MAX_POST):
            start = plant + WINDOW_S * j
            end = start + WINDOW_S
            if end <= t_decided:
                out.append(
                    Window(
                        f"post:{j}",
                        f"Plant +{int(WINDOW_S * j)}-{int(WINDOW_S * j + WINDOW_S)} s",
                        start,
                        end,
                    )
                )
    return out


# ---- R3 ticks in force and cell masks ------------------------------------

def ticks_in_force(times, start, end):
    """Slice of ticks in force over [start, end): the tick in force at start
    (the last tick <= start) plus every tick with start < t < end."""
    times = np.asarray(times, dtype=float)
    i0 = max(int(np.searchsorted(times, start, side="right")) - 1, 0)
    i1 = int(np.searchsorted(times, end, side="left"))
    return slice(i0, max(i1, i0 + 1))


def cell_window_masks(kept, times, windows_):
    out = {}
    for w in windows_:
        sub = kept[ticks_in_force(times, w.start, w.end)]
        out[w.key] = (
            (sub == 0).all(axis=0),
            (sub == 1).all(axis=0),
            (sub == 2).any(axis=0),
        )
    return out


# ---- R4 area series and rule ---------------------------------------------

def area_series(kept, area_members, times):
    """Per area, float[T, 3]: mean counts (A, B, contested) over ticks in [t-2, t]."""
    times = np.asarray(times, dtype=float)
    T = len(times)
    first = np.searchsorted(times, times - MEAN_S - _EPS, side="left")
    out = {}
    for name, members in area_members.items():
        sub = kept[:, np.asarray(members, dtype=np.int64)]
        counts = np.stack([(sub == g).sum(axis=1) for g in (0, 1, 2)], axis=1).astype(float)
        csum = np.vstack([np.zeros((1, 3)), np.cumsum(counts, axis=0)])
        idx = np.arange(T)
        n = (idx + 1 - first).astype(float)
        out[name] = (csum[idx + 1] - csum[first]) / n[:, None]
    return out


def _meets_array(rows, cells):
    """int8[T]: 0, 1, or -1 for no side, for rows float[T, 3]."""
    rows = np.asarray(rows, dtype=float)
    a, b, c = rows[:, 0], rows[:, 1], rows[:, 2]
    total = a + b + 2 * c
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio_a = np.where(total > 0, (a + c) / total, 0.0)
        ratio_b = np.where(total > 0, (b + c) / total, 0.0)
    claimed = (a + b + c) / cells if cells else np.zeros(len(rows))
    ok = claimed >= CLAIMED - _EPS
    out = np.full(len(rows), _NONE, dtype=np.int8)
    out[ok & (ratio_b >= RATIO - _EPS)] = 1
    out[ok & (ratio_a >= RATIO - _EPS)] = 0
    return out


def meets_rule(series_row, cells):
    """0 or 1 when that group meets the rule, else None."""
    r = int(_meets_array(np.asarray(series_row, dtype=float)[None, :], cells)[0])
    return None if r == _NONE else r


# ---- R5 window control and events ----------------------------------------

def area_window_control(series, cells, times, windows_):
    out = {}
    meets = {name: _meets_array(rows, cells[name]) for name, rows in series.items()}
    for w in windows_:
        sl = ticks_in_force(times, w.start, w.end)
        res = {}
        for name, m in meets.items():
            sub = m[sl]
            side = int(sub[0])
            res[name] = side if side != _NONE and (sub == side).all() else None
        out[w.key] = res
    return out


def _claimed_contested(rows, cells):
    """bool[T]: D12 / R6's contested test per tick: at least half the area claimed and neither side meets the rule."""
    rows = np.asarray(rows, dtype=float)
    claimed = (rows[:, 0] + rows[:, 1] + rows[:, 2]) / cells if cells else np.zeros(len(rows))
    return (claimed >= CLAIMED - _EPS) & (_meets_array(rows, cells) == _NONE)


def area_window_contested(series, cells, times, windows_):
    """{window key: {area: bool}}: the area was contested (D12) at any tick in force over the window (R3's ticks)."""
    flags = {name: _claimed_contested(rows, cells[name]) for name, rows in series.items()}
    return {w.key: {name: bool(f[ticks_in_force(times, w.start, w.end)].any()) for name, f in flags.items()}
            for w in windows_}


def _events_for(meets, times, t_decided):
    """[(t, group)] from the per-tick meets array, ticks <= t_decided only."""
    events = []
    run_side = _NONE
    run_start = 0.0
    fired = False
    for k in range(len(times)):
        t = float(times[k])
        if t > t_decided:
            break
        side = int(meets[k])
        if side == _NONE:
            run_side = _NONE
            continue
        if side != run_side:
            run_side, run_start, fired = side, t, False
        if not fired and (run_start <= HOLD_S or t - run_start >= HOLD_S - _EPS):
            events.append((t, side))
            fired = True
    return events


def control_events(series, cells, times, t_decided):
    times = np.asarray(times, dtype=float)
    return {
        name: _events_for(_meets_array(rows, cells[name]), times, t_decided)
        for name, rows in series.items()
    }


# ---- R6 contests ----------------------------------------------------------

def _contests_for(rows, cells, times, t_decided):
    meets = _meets_array(rows, cells)
    events = _events_for(meets, times, t_decided)
    contested = _claimed_contested(rows, cells)
    out = []
    prev = False
    open_until = -np.inf  # a new contest may start at t >= open_until
    for k in range(len(times)):
        t = float(times[k])
        if t > t_decided:
            break
        if contested[k] and not prev and t >= open_until:
            winner = t_won = None
            for te, g in events:
                if t <= te <= t + CONTEST_S:
                    winner, t_won = g, te
                    break
            out.append((t, winner, t_won))
            open_until = t_won if t_won is not None else t + CONTEST_S
        prev = bool(contested[k])
    return out


def contests(series, cells, times, t_decided):
    times = np.asarray(times, dtype=float)
    return {
        name: _contests_for(np.asarray(rows, dtype=float), cells[name], times, t_decided)
        for name, rows in series.items()
    }
