"""W4: the values build (pure)."""
import base64

import numpy as np
import pytest

from app.controlvalue import values
from app.services import stats_math, util_model

GRID_CELLS = 16384


@pytest.fixture(autouse=True)
def flat_model(monkeypatch):
    monkeypatch.setattr(util_model, "p_side", lambda model, side, a, d, planted, t, t_plant: 0.5)


def _pack(cells):
    mask = np.zeros(GRID_CELLS, dtype=bool)
    mask[list(cells)] = True
    return base64.b64encode(np.packbits(mask).tobytes()).decode("ascii")


def make_round(match, winner, held, windows=("pre:0",), n_cells=16, alive=(5, 5), plant=None,
               areas=None, contests=None, offset=0.0, covered=True, con_areas=None):
    """held: {window_key: set of cells held by attack} or a set used for every window."""
    wins = []
    for i, key in enumerate(windows):
        h = held[key] if isinstance(held, dict) else held
        wins.append({
            "key": key, "label": key, "start": 10.0 * i, "end": 10.0 * i + 10.0, "alive": list(alive),
            "cells": {"attack": _pack(h), "defense": _pack(()), "contested": _pack(())},
            "areas": (areas or {}), "contested_areas": list(con_areas or ()),
        })
    rec = {"v": 1, "plant": plant, "t_decided": 100.0, "winner": winner, "windows": wins,
           "contests": contests or {}, "players": {}, "areas": sorted((areas or {}).keys()),
           "walk": [[0, n_cells]]}
    return values.RoundIn(match, rec, offset, covered)


def test_planted_effect_recovered():
    rng = np.random.default_rng(3)
    rounds = []
    for m in range(8):
        flags = np.array([True] * 12 + [False] * 12)
        rng.shuffle(flags)
        wins_held = 9 if m % 2 else 8           # held rounds: 72% on average; other rounds 50%
        seen_h = seen_o = 0
        for held5 in flags:
            if held5:
                win = seen_h < wins_held
                seen_h += 1
            else:
                win = seen_o < 6
                seen_o += 1
            held = {c for c in range(16) if c != 5 and rng.random() < 0.5}
            if held5:
                held.add(5)
            rounds.append(make_round(m, "attack" if win else "defense", held))
    out = values.build(rounds, {})
    walk = out["meta"]["walk"]
    s = out["cells"][("attack", "pre:0")]
    j5 = walk.index(5)
    assert s["label"][j5] == 3
    assert s["lo"][j5] <= s["value"][j5] <= s["hi"][j5]
    assert s["lo"][j5] > 0
    assert 15 <= s["value"][j5] <= 26
    random_j = walk.index(9)
    assert s["lo"][random_j] <= 0 <= s["hi"][random_j] or s["label"][random_j] in (0, 1, 2)
    assert out["meta"]["rounds"] == 192 and out["meta"]["matches"] == 8


def _n_rule_rounds(per_match_held, others_per_match):
    rounds = []
    for m, k in enumerate(per_match_held):
        for i in range(k):
            rounds.append(make_round(m, "attack" if i % 2 else "defense", {3}))
    for m in range(others_per_match[0]):
        for i in range(others_per_match[1]):
            rounds.append(make_round(m, "attack" if i % 2 else "defense", set()))
    return rounds


def test_n_rule_nine_held_is_no_data():
    out = values.build(_n_rule_rounds([3, 3, 3], (4, 5)), {})
    s = out["cells"][("attack", "pre:0")]
    j = out["meta"]["walk"].index(3)
    assert s["n_held"][j] == 9
    assert s["label"][j] == 0 and np.isnan(s["value"][j])


def test_n_rule_two_matches_is_no_data():
    out = values.build(_n_rule_rounds([5, 5], (4, 5)), {})
    s = out["cells"][("attack", "pre:0")]
    j = out["meta"]["walk"].index(3)
    assert s["n_held"][j] == 10
    assert s["label"][j] == 0 and np.isnan(s["value"][j])


def test_n_rule_passes_with_ten_from_three_matches():
    out = values.build(_n_rule_rounds([4, 3, 3], (4, 5)), {})
    s = out["cells"][("attack", "pre:0")]
    j = out["meta"]["walk"].index(3)
    assert s["label"][j] != 0 and np.isfinite(s["value"][j])


@pytest.mark.parametrize("lo,hi,label", [(-1.2, 2.5, "no_gain"), (-1.2, 3.4, "unclear"),
                                         (0.5, 6, "value"), (-6, -0.5, "value")])
def test_labels(lo, hi, label):
    assert values.label_for(lo, hi) == label
    assert values.label_for(lo, hi, passes_n=False) == "no_data"


def _fn_diff(rows_lists):
    held = [v for rows in rows_lists for v, h in rows if h]
    other = [v for rows in rows_lists for v, h in rows if not h]
    if not held or not other:
        return None
    return float(np.mean(held) - np.mean(other))


def _bootstrap_case(groups):
    keys = list(groups)
    sh = np.array([[sum(v for v, h in groups[k] if h)] for k in keys], dtype=float)
    nh = np.array([[sum(1 for v, h in groups[k] if h)] for k in keys], dtype=float)
    so = np.array([[sum(v for v, h in groups[k] if not h)] for k in keys], dtype=float)
    no = np.array([[sum(1 for v, h in groups[k] if not h)] for k in keys], dtype=float)
    lo, hi = values.cluster_bootstrap_matrix(sh, nh, so, no, draws=1000, seed=0)
    return float(lo[0]), float(hi[0])


def test_bootstrap_matches_stats_math():
    rng = np.random.default_rng(1)
    groups = {m: [(float(rng.normal()), bool(rng.random() < 0.5)) for _ in range(8)] for m in range(6)}
    exp = stats_math.cluster_bootstrap_ci(_fn_diff, groups, draws=1000, seed=0)
    got = _bootstrap_case(groups)
    assert got == pytest.approx(exp, abs=1e-9)


def test_bootstrap_drops_undefined_draws():
    rng = np.random.default_rng(2)
    groups = {m: [(float(rng.normal()), m == 0 and i < 3) for i in range(4)] for m in range(6)}
    groups[1] = [(0.5, False), (0.1, False)]
    groups[2] = [(0.3, True), (0.4, False)]
    exp = stats_math.cluster_bootstrap_ci(_fn_diff, groups, draws=1000, seed=0)
    got = _bootstrap_case(groups)
    assert np.isfinite(exp[0])
    assert got == pytest.approx(exp, abs=1e-9)


def test_any_counts_distinct_rounds():
    rounds = []
    for m in range(3):
        for i in range(4 if m == 0 else 3):
            rounds.append(make_round(m, "attack" if i % 2 else "defense", {3}, windows=("pre:0", "pre:1")))
    for m in range(3):
        for i in range(4):
            rounds.append(make_round(m, "attack" if i % 2 else "defense", set(), windows=("pre:0", "pre:1")))
    out = values.build(rounds, {})
    j = out["meta"]["walk"].index(3)
    assert out["cells"][("attack", "any")]["n_held"][j] == 10      # distinct rounds, not 20
    # a round held in window 1 only counts in both groups
    rounds.append(make_round(0, "attack", {"pre:0": {3}, "pre:1": set()}, windows=("pre:0", "pre:1")))
    out = values.build(rounds, {})
    s = out["cells"][("attack", "any")]
    assert s["n_held"][j] == 11
    assert s["n_other"][j] == 12 + 1


def _share_rounds(con_every, areas):
    rounds = []
    for m in range(3):
        for i in range(4):
            rounds.append(make_round(m, "attack" if i % 2 else "defense", {3}, areas=areas,
                                     con_areas=["A"] if con_every(i) else None))
    return rounds


def test_area_contested_share_is_the_share_of_windows_it_was_contested_d12():
    out = values.build(_share_rounds(lambda i: i < 2, {"A": None}), {})        # contested in 6 of 12 windows
    for side in ("attack", "defense"):
        assert out["meta"]["areas"][side]["pre:0"]["A"]["contested_share"] == 0.5
        assert out["meta"]["areas"][side]["any"]["A"]["contested_share"] == 0.5


def test_an_area_nobody_ever_claimed_has_a_contested_share_of_zero():
    out = values.build(_share_rounds(lambda i: False, {"A": None}), {})        # nobody controlled it, never contested
    assert out["meta"]["areas"]["attack"]["pre:0"]["A"]["contested_share"] == 0.0


def test_an_area_held_by_a_side_is_not_contested_and_old_records_read_zero():
    out = values.build(_share_rounds(lambda i: False, {"A": "attack"}), {})
    assert out["meta"]["areas"]["defense"]["pre:0"]["A"]["contested_share"] == 0.0
    rounds = _share_rounds(lambda i: True, {"A": None})
    for r in rounds:
        for w in r.record["windows"]:
            del w["contested_areas"]                                            # a record made before this field
    assert values.build(rounds, {})["meta"]["areas"]["attack"]["pre:0"]["A"]["contested_share"] == 0.0


def test_any_pools_every_window():
    r = make_round(0, "attack", {3}, windows=("pre:0", "pre:1", "pre:2"))
    walk = np.arange(16)
    per_match = values._side_samples([r], "attack", {}, walk, [], ["pre:0", "pre:1", "pre:2"])
    assert len(per_match) == 1
    m = per_match[0]
    assert len(m.res) == 3 and len(set(m.rid.tolist())) == 1
    assert m.held[:, 3].all()


def test_matches_sorted_by_id_not_text():
    rounds = [make_round(m, "attack", {1}) for m in (10, 9, 2, "b", "a")]
    per_match = values._side_samples(rounds, "attack", {}, np.arange(16), [], ["pre:0"])
    assert [m.match_id for m in per_match] == [2, 9, 10, "a", "b"]


def test_winner_none_and_uncovered_left_out():
    rounds = [make_round(0, "attack", {1}), make_round(0, None, {1}), make_round(1, "defense", {1}, covered=False)]
    out = values.build(rounds, {})
    assert out["meta"]["rounds"] == 1
    assert out["meta"]["left_out_no_winner"] == 1
    assert out["meta"]["left_out_uncovered"] == 1


def test_pack_slice_round_trips_with_nan():
    s = {"value": np.array([1.5, np.nan, -2.0], dtype=np.float32), "lo": np.array([np.nan] * 3, dtype=np.float32),
         "hi": np.array([2.0, np.nan, 0.0], dtype=np.float32), "contested": np.array([0.1, 0, 0.5], dtype=np.float32),
         "n_held": np.array([10, 0, 12], dtype=np.int16), "n_other": np.array([30, 5, 7], dtype=np.int16),
         "label": np.array([3, 0, 2], dtype=np.int8)}
    back = values.unpack_slice(values.pack_slice(s))
    assert set(back) == set(s)
    for k in s:
        assert back[k].dtype == s[k].dtype
        np.testing.assert_array_equal(back[k], s[k])


def test_map_check_has_no_leakage():
    rng = np.random.default_rng(5)
    n, A, W = 120, 4, 3
    X = np.hstack([rng.integers(0, 2, (n, A)).astype(float), np.eye(W)[rng.integers(0, W, n)]])
    y = rng.normal(size=n) * 0.2
    folds = np.arange(n) % 5
    pen = np.r_[np.ones(A), np.zeros(W)]
    base = values.oof_predict(X, y, folds, pen)
    y2 = y.copy()
    y2[folds == 2] = -y2[folds == 2]
    flipped = values.oof_predict(X, y2, folds, pen)
    np.testing.assert_array_equal(base[folds == 2], flipped[folds == 2])
    assert not np.allclose(base[folds != 2], flipped[folds != 2])


def test_map_check_in_build():
    rounds = []
    for m in range(6):
        for i in range(8):
            rounds.append(make_round(m, "attack" if i % 2 else "defense", {1}, areas={"A": "attack" if i % 2 else "defense"}))
    out = values.build(rounds, {})
    chk = out["meta"]["map_check"]["attack"]
    assert chk["folds"] == 5 and chk["improves"] is True
    few = values.build(rounds[:24], {})["meta"]["map_check"]["attack"]
    assert few["note"] == "too few matches to check" and few["improves"] is None


def test_contest_adjusted_uses_p_side_at_t_won(monkeypatch):
    seen = []

    def fake(model, side, a, d, planted, t, t_plant):
        seen.append((side, a, d, planted, t, t_plant))
        return 0.25

    monkeypatch.setattr(util_model, "p_side", fake)
    r = make_round(0, "attack", {1}, contests={"A": [[12.0, "attack", 14.0, [4, 3]]]}, plant=30.0, offset=5.0)
    out = values.build([r], {})
    row = out["meta"]["contests"]["attack"]["A"]
    assert row["n"] == 1 and row["won"] == 1 and row["unresolved"] == 0
    assert row["adjusted"] == pytest.approx(75.0)
    assert ("attack", 4, 3, False, 19.0, 35.0) in seen
    assert out["meta"]["contests"]["defense"]["A"]["won"] == 0
