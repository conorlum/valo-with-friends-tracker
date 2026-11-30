"""Pure rules for kept ground, windows, area control and contests (W1)."""
import numpy as np
import pytest

from app.controlvalue import rules
from app.controlvalue.rules import (
    CLAIMED,
    RATIO,
    Window,
    area_series,
    area_window_control,
    cell_window_masks,
    contests,
    control_events,
    kept_ground,
    meets_rule,
    ticks_in_force,
    windows,
)


def _kept(frames, times, area, ua=None, ub=None):
    frames = np.array(frames, dtype=np.uint8)
    t = np.array(times, dtype=float)
    area = np.array(area, dtype=int)
    ua = np.zeros(frames.shape, bool) if ua is None else np.array(ua, bool)
    ub = np.zeros(frames.shape, bool) if ub is None else np.array(ub, bool)
    return kept_ground(frames, ua, ub, t, area)


def test_constants():
    assert (RATIO, CLAIMED, rules.HOLD_S, rules.MEAN_S, rules.CONTEST_S) == (0.90, 0.50, 5.0, 2.0, 30.0)


# ---- kept ground ----------------------------------------------------------

def test_kept_stays_after_active_vision_goes_passive():
    out = _kept([[3], [1], [1], [1], [1], [1], [1], [1], [1]], range(9), [0])
    assert out.dtype == np.int8
    assert out[:, 0].tolist() == [0] * 9


def test_kept_lost_when_enemy_unknown_covers_and_not_held():
    frames = [[3], [1], [1], [0], [0], [0]]
    ua = [[False], [False], [False], [True], [True], [True]]
    out = _kept(frames, range(6), [0], ua=ua)
    assert out[:, 0].tolist() == [0, 0, 0, -1, -1, -1]


def test_kept_passive_other_side_without_recent_active_only_removes():
    out = _kept([[3], [4], [4]], [0, 1, 2], [0])
    assert out[:, 0].tolist() == [0, -1, -1]


def test_kept_other_side_gains_with_recent_active_in_area():
    # cell 0 is A's; cell 1 has B active at t=0 then nothing.
    out = _kept([[3, 6], [4, 0]], [0, 4], [0, 0])
    assert out[1, 0] == 1


def test_kept_other_side_no_gain_when_active_too_old():
    out = _kept([[3, 6], [4, 0]], [0, 6], [0, 0])
    assert out[1, 0] == -1


def test_kept_contested_then_released():
    out = _kept([[3], [3], [7], [0], [0]], range(5), [0])
    assert out[:, 0].tolist() == [0, 0, 2, -1, -1]


def test_kept_unlabelled_bucket_is_not_last_area():
    # cell 0 unlabelled (-1) with B active; cell 1 in area 0, A's, then B passive.
    out = _kept([[6, 3], [0, 4]], [0, 1], [-1, 0])
    assert out[:, 1].tolist() == [0, -1]
    assert out[0, 0] == 1


def test_kept_unlabelled_active_counts_for_other_unlabelled():
    out = _kept([[6, 3], [0, 4]], [0, 1], [-1, -1])
    assert out[1, 1] == 1


# ---- windows --------------------------------------------------------------

def _keys(ws, prefix):
    return [w.key for w in ws if w.key.startswith(prefix)]


def test_windows_with_plant():
    ws = windows(61.0, 23.4, 61.0)
    assert _keys(ws, "pre") == [f"pre:{k}" for k in range(5)]
    assert _keys(ws, "post") == [f"post:{j}" for j in range(7)]
    last = [w for w in ws if w.key == "post:6"][0]
    assert last.start == pytest.approx(53.4) and last.end == pytest.approx(58.4)
    pre4 = [w for w in ws if w.key == "pre:4"][0]
    assert (pre4.start, pre4.end, pre4.label) == (20, 25, "20-25 s")
    assert [w for w in ws if w.key == "post:0"][0].label == "Plant +0-5 s"
    assert [w for w in ws if w.key == "post:2"][0].label == "Plant +10-15 s"
    assert isinstance(ws[0], Window)


def test_windows_without_plant():
    ws = windows(37.0, None, 37.0)
    assert _keys(ws, "pre") == [f"pre:{k}" for k in range(7)]
    assert _keys(ws, "post") == []


def test_windows_caps():
    ws = windows(400.0, 150.0, 400.0)
    assert len(_keys(ws, "pre")) == 20
    assert len(_keys(ws, "post")) == 9
    assert len(_keys(windows(400.0, None, 400.0), "pre")) == 20


# ---- ticks in force / masks ----------------------------------------------

def test_ticks_in_force_includes_start_excludes_end():
    times = np.arange(0, 20, 0.5)
    idx = np.arange(len(times))[ticks_in_force(times, 5.0, 10.0)]
    assert times[idx[0]] == 5.0 and times[idx[-1]] == 9.5 and 10.0 not in times[idx]


def test_ticks_in_force_uses_last_tick_before_start():
    times = np.array([0.0, 4.0, 8.0, 12.0])
    idx = np.arange(4)[ticks_in_force(times, 5.0, 10.0)]
    assert times[idx].tolist() == [4.0, 8.0]


def test_cell_window_masks():
    times = np.arange(0, 10, 1.0)
    kept = np.zeros((10, 3), np.int8)
    kept[:, 1] = 0
    kept[4, 1] = -1  # 9 of 10
    kept[:, 2] = 1
    kept[7, 2] = 2  # contested once
    w = Window("pre:0", "0-10 s", 0.0, 10.0)
    ha, hb, ct = cell_window_masks(kept, times, [w])["pre:0"]
    assert ha.tolist() == [True, False, False]
    assert hb.tolist() == [False, False, False]
    assert ct.tolist() == [False, False, True]


def test_cell_window_masks_all_ticks_true():
    times = np.arange(0, 10, 1.0)
    kept = np.ones((10, 1), np.int8)
    w = Window("pre:0", "0-10 s", 0.0, 10.0)
    ha, hb, ct = cell_window_masks(kept, times, [w])["pre:0"]
    assert hb.tolist() == [True] and ha.tolist() == [False]


# ---- area series / rule ---------------------------------------------------

def test_meets_rule():
    assert meets_rule(np.array([85.0, 5.0, 5.0]), 100) == 0
    assert meets_rule(np.array([5.0, 85.0, 5.0]), 100) == 1
    assert meets_rule(np.array([40.0, 0.0, 0.0]), 100) is None
    assert meets_rule(np.array([0.0, 0.0, 0.0]), 100) is None
    assert meets_rule(np.array([30.0, 30.0, 0.0]), 100) is None


def test_area_series_counts_and_meets():
    kept = np.full((3, 100), -1, np.int8)
    kept[:, :85] = 0
    kept[:, 85:90] = 1
    kept[:, 90:95] = 2
    s = area_series(kept, {"x": np.arange(100)}, np.array([0.0, 1.0, 2.0]))["x"]
    assert s.shape == (3, 3)
    assert s[2].tolist() == [85, 5, 5]
    assert meets_rule(s[2], 100) == 0


def test_area_series_two_second_mean_irregular_ticks():
    kept = np.array(
        [[0, 0, 0, 0], [-1, -1, -1, -1], [0, 0, 1, -1], [0, 0, 0, 0]], np.int8
    )
    times = np.array([0.0, 0.5, 3.0, 3.5])
    s = area_series(kept, {"x": np.arange(4)}, times)["x"]
    assert s[0].tolist() == [4, 0, 0]
    assert s[1, 0] == pytest.approx(2.0)
    assert s[2].tolist() == pytest.approx([2, 1, 0])  # only the tick at 3.0 (t >= 1.0)
    assert s[3, 0] == pytest.approx(3.0)
    assert s[3, 1] == pytest.approx(0.5)


# ---- series builders for the event tests ----------------------------------

A_MEETS = [100.0, 0.0, 0.0]
B_MEETS = [0.0, 100.0, 0.0]
CONTESTED = [30.0, 30.0, 0.0]
NOTHING = [0.0, 0.0, 0.0]


def _series(times, rows_by_t):
    rows = np.array([rows_by_t(t) for t in times], float)
    return {"x": rows}


def test_area_window_control():
    times = np.arange(0, 10.5, 0.5)
    ser = _series(times, lambda t: CONTESTED if t == 7.0 else A_MEETS)
    ws = [Window("pre:0", "0-5 s", 0.0, 5.0), Window("pre:1", "5-10 s", 5.0, 10.0)]
    out = area_window_control(ser, {"x": 100}, times, ws)
    assert out["pre:0"]["x"] == 0
    assert out["pre:1"]["x"] is None


def test_control_events_from_ten():
    times = np.arange(0, 31, 1.0)
    ser = _series(times, lambda t: A_MEETS if t >= 10 else NOTHING)
    assert control_events(ser, {"x": 100}, times, 30.0)["x"] == [(15.0, 0)]


def test_control_events_from_start():
    times = np.arange(0, 31, 1.0)
    ser = _series(times, lambda t: B_MEETS)
    assert control_events(ser, {"x": 100}, times, 30.0)["x"] == [(0.0, 1)]


def test_control_events_break_restarts_count():
    times = np.arange(0, 31, 1.0)

    def row(t):
        if 10 <= t <= 11 or t >= 13:
            return A_MEETS
        return NOTHING if t != 12 else CONTESTED

    assert control_events(_series(times, row), {"x": 100}, times, 30.0)["x"] == [(18.0, 0)]


def test_control_events_ignore_after_decided():
    times = np.arange(0, 31, 1.0)
    ser = _series(times, lambda t: A_MEETS if t >= 10 else NOTHING)
    assert control_events(ser, {"x": 100}, times, 14.0)["x"] == []


# ---- contests -------------------------------------------------------------

def test_contest_won_within_thirty():
    times = np.arange(0, 61, 1.0)
    ser = _series(times, lambda t: NOTHING if t < 20 else CONTESTED if t < 30 else A_MEETS)
    assert contests(ser, {"x": 100}, times, 60.0)["x"] == [(20.0, 0, 35.0)]


def test_contest_unresolved_when_event_after_window():
    times = np.arange(0, 61, 1.0)
    ser = _series(times, lambda t: NOTHING if t < 20 else CONTESTED if t < 46 else A_MEETS)
    assert contests(ser, {"x": 100}, times, 60.0)["x"] == [(20.0, None, None)]


def test_second_contest_blocked_until_thirty_passed():
    times = np.arange(0, 71, 1.0)

    def row(t):
        if 20 <= t <= 22 or 25 <= t <= 27 or t >= 55:
            return CONTESTED
        return NOTHING

    out = contests(_series(times, row), {"x": 100}, times, 70.0)["x"]
    assert [c[0] for c in out] == [20.0, 55.0]
    assert all(c[1] is None and c[2] is None for c in out)


def test_second_contest_after_resolution():
    times = np.arange(0, 61, 1.0)

    def row(t):
        if 20 <= t < 30:
            return CONTESTED
        if 30 <= t <= 36:
            return A_MEETS
        if t >= 37:
            return CONTESTED
        return NOTHING

    out = contests(_series(times, row), {"x": 100}, times, 60.0)["x"]
    assert out == [(20.0, 0, 35.0), (37.0, None, None)]


def test_contests_ignore_ticks_after_decided():
    times = np.arange(0, 71, 1.0)
    ser = _series(times, lambda t: CONTESTED if t >= 55 else NOTHING)
    assert contests(ser, {"x": 100}, times, 50.0)["x"] == []
