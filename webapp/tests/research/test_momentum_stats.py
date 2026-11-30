"""Offline contracts for the momentum research statistics, on seeded simulated matches (no database).

The simulator (momentum_sim.py) plants known effects in a state-only duel world; every test below runs the real
row builder (momentum_rows) and the statistics (momentum_stats) over it.
"""

import functools
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
WEBAPP = HERE.parents[1]
sys.path.insert(0, str(WEBAPP / "scripts"))
sys.path.insert(0, str(HERE))
import momentum_rows as mr
import momentum_sim as sim
import momentum_stats as ms

N_MATCHES = 200
DRAWS = 300
FIRST = sim.FIRST_MATCH_ID

CONFIGS = {
    "planted": (3, dict(effect_pts=6.0)),
    "none1": (11, {}),
    "none2": (12, {}),
    "none3": (13, {}),
    # sd 10 gave a naive career comparison of about +1.5 points (not above +2); 15 gives about +3
    "goodday": (3, dict(good_day_sd=15.0)),
    "prior_effect": (1, dict(placebo_pts=25.0)),
    "loadout": (3, dict(loadout_effect=6.0)),
    "session": (5, dict(session_effect_pts=5.0)),
    "stranger": (3, dict(stranger_effect_pts=10.0)),
}


class Data:
    def __init__(self, seed, **kw):
        self.matches, self.truth = sim.simulate_matches(seed, N_MATCHES, **kw)
        self.rows = []
        self.events = {name: set() for name in mr.EVENT_NAMES}
        self.exclusions = 0
        for m in self.matches:
            rows, excl = mr.build_player_rounds(m)
            self.exclusions += sum(excl.values())
            self.rows += rows
            for name, found in mr.events(rows, m).items():
                self.events[name] |= found
        self.by_mp = mr.group_by_match_player(self.rows)
        self.prep = ms.Prepared(self.rows)

    def measure(self, name):
        if name == "a":
            return ms.measure_a(self.prep)
        if name == "b":
            return ms.measure_b(self.prep)
        if name == "kills":
            return ms.kills_measure()
        if name == "first_blood":
            return ms.first_blood_measure(self.events["first_kill"])
        raise KeyError(name)


@functools.lru_cache(maxsize=None)
def data(name):
    seed, kw = CONFIGS[name]
    return Data(seed, **kw)


def sets(ds, event="multikill", K=2, placebo=False):
    window, comparison = mr.windows(ds.events[event], ds.by_mp, K, placebo=placebo)
    if placebo:
        window, comparison = ms.drop_overlap(window, comparison)
    return window, comparison


def stats_of(ds, event="multikill", K=2, measure="a", placebo=False, controls=True, split="friend"):
    window, comparison = sets(ds, event, K, placebo)
    return ms.match_stats(window, comparison, ds.measure(measure), split, controls, events=ds.events[event])


def effect(ds, event="multikill", K=2, measure="a", placebo=False, controls=True, draws=DRAWS):
    stats = stats_of(ds, event, K, measure, placebo, controls)
    point = ms.within_effect(stats)["friend"]
    key = f"{event}|{K}|{measure}|friend|{int(placebo)}|{int(controls)}"
    boot = ms.bootstrap(stats, draws, ms.seed_for(0, key))
    return ms.summarise(point["coef"], boot), point


def covers(summary, value):
    return summary["lo"] <= value <= summary["hi"]


# ---------------------------------------------------------------- the import and the seeds

def test_import_is_database_free():
    code = """import sys
sys.path.insert(0, 'scripts')
import momentum_stats
assert not {'app.db', 'app.models', 'momentum_rows'} & sys.modules.keys(), sorted(
    m for m in sys.modules if m.startswith('app') or m == 'momentum_rows')
"""
    check = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, cwd=WEBAPP)
    assert check.returncode == 0, check.stderr


def test_seed_for_is_stable_across_processes_and_keys():
    key = "multikill|2|a|all"
    here = ms.seed_for(0, key)
    code = (f"import sys; sys.path.insert(0, {str(WEBAPP / 'scripts')!r}); sys.path.insert(0, {str(WEBAPP)!r});"
            f"import momentum_stats as m; print(m.seed_for(0, {key!r}))")
    out = [subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True, cwd=WEBAPP)
           for _ in range(2)]
    assert [int(o.stdout) for o in out] == [here, here], [o.stderr for o in out]
    assert here == ms.seed_for(0, key)
    assert ms.seed_for(0, "multikill|3|a|all") != here
    assert ms.seed_for(1, key) != here


# ---------------------------------------------------------------- pure formulas

def test_shrinkage_known_cases():
    # no spread beyond noise: tau^2 = 0, everyone gets the pooled value
    same = ms.per_friend([10, 0, 0], [100, 1, 1], pooled=3.0)
    assert same == pytest.approx([3.0, 3.0, 3.0])
    # sample variance 100, mean variance 9, tau^2 = 91
    shrunk = ms.per_friend([10, -10, 0], [1, 1, 25], pooled=0.0)
    assert shrunk == pytest.approx([10 * 91 / 92, -10 * 91 / 92, 0.0])
    assert shrunk[0] == pytest.approx(9.891, abs=1e-3)


def test_holm_and_bh_known_values():
    p = [0.01, 0.04, 0.03, 0.5]
    assert ms.holm(p) == pytest.approx([0.04, 0.09, 0.09, 0.5])
    assert ms.bh(p) == pytest.approx([0.04, 0.16 / 3, 0.16 / 3, 0.5])
    assert ms.holm([0.9, 0.9]) == pytest.approx([1.0, 1.0])


def test_summarise_p_value_and_floor():
    s = ms.summarise(1.25, [-1, 1, 2, 3])
    assert s["p"] == pytest.approx(0.5)
    assert s["est"] == 1.25 and s["var"] == pytest.approx(np.var([-1, 1, 2, 3], ddof=1))
    flat = ms.summarise(1.0, list(np.linspace(0.1, 5.0, 50)))
    # F12: p is 2 x the share, so with no draw crossing 0 the smallest supported value is 2/draws, not 1/draws
    assert flat["p"] == 0 and flat["p_label"] == "< 0.04"
    assert flat["n_dropped"] == 0
    neg = ms.summarise(-1.0, [-3, -2, -1, 1])
    assert neg["p"] == pytest.approx(0.5)
    nan = ms.summarise(1.0, [float("nan")] * 3)
    assert np.isnan(nan["p"]) and nan["n_draws"] == 0 and nan["n_dropped"] == 3


def test_summarise_counts_dropped_draws():
    s = ms.summarise(1.0, [float("nan"), 0.5, 2.0, float("nan"), 3.0])
    assert s["n_draws"] == 3 and s["n_dropped"] == 2


def test_floored_keeps_the_raw_figure_and_nothing_else():
    f = ms.floored(1.5)
    assert f["est"] == 1.5 and f["below_floor"] is True
    for key in ("lo", "hi", "p", "var"):
        assert np.isnan(f[key]), key
    assert f["p_label"] == "n/a" and f["n_draws"] == 0 and f["n_dropped"] == 0


def test_row_floor_is_twenty_and_the_per_friend_floor_is_the_same_constant():
    assert ms.MIN_MATCHES == 20 and ms.PER_FRIEND_MIN_MATCHES == ms.MIN_MATCHES


def test_combined_scores_are_mean_of_three_z_scores():
    class R:
        def __init__(self, impact, death_impact):
            self.impact, self.death_impact = impact, death_impact
    rows = [R(1.0, 0.0), R(2.0, 1.0), R(3.0, 0.5), R(0.0, 2.0)]
    res = [0.5, -0.5, 0.0, 1.0]
    got = ms.combined_scores(rows, res)

    def z(v):
        v = np.array(v, float)
        return (v - v.mean()) / v.std()
    want = (z(res) + z([r.impact for r in rows]) + z([-r.death_impact for r in rows])) / 3
    assert got == pytest.approx(list(want))
    assert ms.combined_scores([R(1, 1), R(1, 1)], [0.0, 0.0]) == [0.0, 0.0]


# ---------------------------------------------------------------- expectation

def _duels(ds):
    return [(r.match_id,) + tuple(d) for r in ds.rows for d in r.duels]


def test_expectation_is_cross_fit():
    ds = data("planted")
    duels = _duels(ds)
    target = FIRST + 7
    fold = target % 5
    flipped = [(m, 1 - w, *rest) if m % 5 == fold else (m, w, *rest) for (m, w, *rest) in duels]
    a = ms.duel_expectation(duels)
    b = ms.duel_expectation(flipped)
    mine = np.array([d[0] == target for d in duels])
    same_fold = np.array([d[0] % 5 == fold for d in duels])
    assert mine.any()
    # a fold is valued by a fit that never saw it: rewriting its outcomes changes none of its p-hats
    assert np.array_equal(a[same_fold], b[same_fold])
    # other folds' fits did see it
    assert not np.allclose(a[~same_fold], b[~same_fold])
    resid = ms.fit_duel_expectation(duels, None)
    assert resid == pytest.approx(np.array([d[1] for d in duels]) - a)


def test_expectation_recovers_the_state_curve():
    ds = data("none1")
    duels = _duels(ds)
    p_hat = ms.duel_expectation(duels)
    truth = np.array([sim.p_state(d[2], d[3], d[4] == "attack", d[5]) for d in duels])
    assert np.abs(p_hat - truth).mean() < 0.03
    assert abs(float(np.mean([d[1] for d in duels])) - 0.5) < 0.01


# ---------------------------------------------------------------- sufficient statistics

def _row_level_fit(ds, measure, window, comparison, picks, drop=()):
    """Demeaned OLS on concatenated rows; duplicated matches get new player-match keys. `drop` names controls
    left out of the model's columns."""
    keep = [i for i, n in enumerate(ms.CONTROL_NAMES) if n not in drop]
    ids = [FIRST + i for i in picks]
    mps_of = {}
    for mp, rows in window.items():
        mps_of.setdefault(rows[0].match_id, []).append(mp)
    ys, X, keys = [], [], []
    for occurrence, mid in enumerate(ids):
        for mp in mps_of.get(mid, []):
            for rows, flag in ((window[mp], 1.0), (comparison[mp], 0.0)):
                for row in rows:
                    for v in measure.values(row):
                        friend = 1.0 if row.is_friend else 0.0
                        ctl = ms.controls_of(row)
                        X.append([flag * friend, flag * (1 - friend)] + [ctl[i] for i in keep])
                        ys.append(float(v))
                        keys.append((mp, occurrence))
    X, y = np.array(X), np.array(ys)
    keys = np.array([hash(k) for k in keys])
    for k in np.unique(keys):
        sel = keys == k
        X[sel] -= X[sel].mean(axis=0)
        y[sel] -= y[sel].mean()
    beta = np.linalg.lstsq(X, y, rcond=1e-10)[0]
    return beta[0] * measure.scale


@pytest.mark.parametrize("measure", ["a", "b"])
def test_summed_matrices_equal_row_level_ols(measure):
    ds = data("planted")
    picks = [3, 3, 7, 9]
    window, comparison = sets(ds)
    m = ds.measure(measure)
    stats = ms.match_stats(window, comparison, m, "friend", True, events=ds.events["multikill"])
    summed = ms.within_effect(stats, [FIRST + i for i in picks])["friend"]["coef"]
    assert summed == pytest.approx(_row_level_fit(ds, m, window, comparison, picks), abs=1e-9)
    # with no repeats it is the same model over each match once
    once = ms.within_effect(stats, [FIRST + i for i in (3, 7, 9)])["friend"]["coef"]
    assert once == pytest.approx(_row_level_fit(ds, m, window, comparison, [3, 7, 9]), abs=1e-9)


@pytest.mark.parametrize("measure", ["a", "b"])
def test_dropping_score_diff_equals_a_row_level_fit_without_that_column(measure):
    ds = data("planted")
    picks = [3, 7, 9]
    window, comparison = sets(ds)
    m = ds.measure(measure)
    dropped = ms.match_stats(window, comparison, m, "friend", True, events=ds.events["multikill"],
                             drop_controls=("score_diff",))
    ids = [FIRST + i for i in picks]
    p = next(iter(dropped.values()))[1].shape[0]
    assert p == 2 + len(ms.CONTROL_NAMES) - 1  # only score_diff is gone
    coef = ms.within_effect(dropped, ids)["friend"]["coef"]
    assert coef == pytest.approx(_row_level_fit(ds, m, window, comparison, picks, drop=("score_diff",)), abs=1e-9)
    full = ms.match_stats(window, comparison, m, "friend", True, events=ds.events["multikill"])
    assert coef != pytest.approx(ms.within_effect(full, ids)["friend"]["coef"], abs=1e-9)


def test_default_controls_are_unchanged_by_the_drop_argument():
    ds = data("planted")
    window, comparison = sets(ds)
    m = ds.measure("a")
    base = ms.match_stats(window, comparison, m, "friend", True, events=ds.events["multikill"])
    same = ms.match_stats(window, comparison, m, "friend", True, events=ds.events["multikill"], drop_controls=())
    assert list(base) == list(same)
    for mid in base:
        assert np.array_equal(base[mid][0], same[mid][0]) and np.array_equal(base[mid][1], same[mid][1])
    assert ms.within_effect(base)["friend"]["coef"] == ms.within_effect(same)["friend"]["coef"]
    p = next(iter(base.values()))[1].shape[0]
    assert p == 2 + len(ms.CONTROL_NAMES)
    with pytest.raises(ValueError):
        ms.match_stats(window, comparison, m, "friend", True, drop_controls=("nope",))


def test_counts_are_reported_for_friends_only():
    ds = data("planted")
    stats = stats_of(ds)
    out = ms.within_effect(stats)
    assert set(out) == {"friend"}
    assert set(out["friend"]) == {"coef", "n_events", "n_window", "n_comparison", "n_duels", "n_matches",
                                  "n_obs_rounds"}
    window, comparison = sets(ds)
    friend_mps = [mp for mp, rows in window.items() if rows[0].is_friend]
    assert out["friend"]["n_window"] == sum(len(window[mp]) for mp in friend_mps)
    assert out["friend"]["n_duels"] == sum(len(r.duels) for mp in friend_mps for r in window[mp])
    assert out["friend"]["n_events"] == sum(1 for mp, _ in ds.events["multikill"] if mp in friend_mps)
    assert out["friend"]["n_matches"] == N_MATCHES


def test_matches_and_rounds_count_only_those_with_an_observation():
    """F9 / D11: for a measure with no value in some window rounds (measure a: no duel), the matches and rounds
    of a figure are the ones that hold an observation."""
    ds = data("planted")
    window, comparison = sets(ds)
    odd_empty = ms.Measure("a", 100.0, lambda row: () if row.match_id % 2 else (0.5, -0.5))
    stats = ms.match_stats(window, comparison, odd_empty, "friend", True, events=ds.events["multikill"])
    out = ms.within_effect(stats)["friend"]
    friend_mps = [mp for mp, rows in window.items() if rows[0].is_friend]
    even = [mp for mp in friend_mps if window[mp][0].match_id % 2 == 0]
    assert out["n_window"] == sum(len(window[mp]) for mp in friend_mps)
    assert out["n_obs_rounds"] == sum(len(window[mp]) for mp in even)
    assert out["n_obs_rounds"] < out["n_window"]
    assert out["n_matches"] == len({window[mp][0].match_id for mp in even})
    assert out["n_matches"] < N_MATCHES


def test_bootstrap_returns_draws_and_is_reproducible():
    stats = stats_of(data("planted"))
    a = ms.bootstrap(stats, 50, seed=5)
    assert a.shape == (50,) and np.isfinite(a).all()
    assert np.array_equal(a, ms.bootstrap(stats, 50, seed=5))
    assert not np.array_equal(a, ms.bootstrap(stats, 50, seed=6))


def test_bootstrap_speed_200_matches_1000_draws():
    stats = stats_of(data("planted"))
    assert len(stats) == N_MATCHES
    t0 = time.perf_counter()
    draws = ms.bootstrap(stats, 1000, seed=1)
    elapsed = time.perf_counter() - t0
    assert draws.shape == (1000,)
    assert elapsed < 5.0, elapsed


# ---------------------------------------------------------------- measures

def test_secondary_measures_and_na():
    ds = data("planted")
    kills, point = effect(ds, measure="kills")
    first_blood, _ = effect(ds, measure="first_blood")
    for s in (kills, first_blood):
        assert np.isfinite([s["est"], s["lo"], s["hi"]]).all() and s["lo"] <= s["est"] <= s["hi"]
    assert kills["lo"] > 0  # a planted lift in duels shows in kills per round
    assert ms.na_reason("first_kill", "first_blood").startswith("n/a")
    assert ms.na_reason("multikill", "first_blood") is None
    assert ms.na_reason("first_kill", "kills") is None


def test_planted_effect_is_recovered_within_its_interval():
    ds = data("planted")
    window, comparison = sets(ds)
    truth = sim.truth_effect(ds.truth, window, comparison)
    assert truth == pytest.approx(6.0, abs=0.5)
    s, point = effect(ds, measure="a")
    assert covers(s, truth)
    assert s["lo"] > 0
    assert abs(s["est"] - truth) < 2.0, (s["est"], truth)
    assert point["n_matches"] == N_MATCHES and point["n_events"] > 500
    b, _ = effect(ds, measure="b")
    assert b["lo"] > 0


@pytest.mark.parametrize("name", ["none1", "none2", "none3"])
def test_no_effect_truth_is_zero(name):
    ds = data(name)
    window, comparison = sets(ds)
    assert sim.truth_effect(ds.truth, window, comparison) == pytest.approx(0.0, abs=1e-9)


def test_no_effect_interval_covers_zero_at_two_of_three_seeds():
    cover = {"a": 0, "b": 0}
    for name in ("none1", "none2", "none3"):
        ds = data(name)
        for m in cover:
            s, _ = effect(ds, measure=m)
            cover[m] += covers(s, 0.0)
    assert cover["a"] >= 2 and cover["b"] >= 2, cover


def test_good_day_is_absorbed_by_the_within_match_design():
    ds = data("goodday")
    s, _ = effect(ds, measure="a")
    assert covers(s, 0.0), s
    b, _ = effect(ds, measure="b")
    assert covers(b, 0.0), b
    window, comparison = sets(ds)
    naive = ms.naive_career_effect(window, comparison, ds.measure("a"))
    assert naive > 2.0, naive


def test_placebo_covers_zero_under_a_forward_effect_and_not_under_a_prior_one():
    forward = data("planted")
    s, _ = effect(forward, measure="a", placebo=True)
    assert covers(s, 0.0), s
    # hot spells: the rounds before a pop-off round are better, so the placebo (the rounds before the event)
    # is non-zero; it is the warning that a forward estimate on such data is not causal
    prior = data("prior_effect")
    p, _ = effect(prior, measure="a", placebo=True)
    assert p["lo"] > 0, p


def test_economy_control_absorbs_a_loadout_only_effect():
    ds = data("loadout")
    with_controls, _ = effect(ds, measure="a", controls=True)
    without, _ = effect(ds, measure="a", controls=False)
    assert covers(with_controls, 0.0), with_controls
    assert without["lo"] > 0, without
    assert without["est"] > with_controls["est"]


def test_friend_split_reports_only_the_friend_coefficient():
    ds = data("stranger")
    stats = stats_of(ds)
    result = ms.within_effect(stats)
    assert set(result) == {"friend"}
    assert "other" not in repr(result) and "stranger" not in repr(result)
    s, _ = effect(ds, measure="a")
    assert covers(s, 0.0), s
    # the strangers' lift is in the fit (the other window column carries it), just never returned
    XtX = sum(v[0] for v in stats.values())
    Xty = sum(v[1] for v in stats.values())
    beta = np.linalg.lstsq(XtX, Xty, rcond=1e-10)[0]
    assert beta[1] * stats.scale > 4.0


def test_per_friend_effects_are_shrunk_toward_the_pooled_one():
    ds = data("planted")
    pooled = ms.within_effect(stats_of(ds))["friend"]["coef"]
    per = stats_of(ds, split="per_friend")
    assert per.groups == [1, 2, 3, 4, 5]
    rows = ms.per_friend_effects(per, pooled, draws=100, seed=3)
    assert set(rows) == {1, 2, 3, 4, 5}
    spread = lambda key: np.std([r[key] for r in rows.values()])
    assert spread("shrunk") <= spread("est") + 1e-12
    for r in rows.values():
        assert r["n_window"] > 0 and np.isfinite(r["var"])
    draws = ms.bootstrap(per, 20, seed=1)
    assert draws.shape == (20, 5)


def _with_friend_matches(per, friend, n):
    """A copy of `per` in which `friend` holds window rounds in only the first n of their matches."""
    import copy
    out = copy.deepcopy(per)
    kept = 0
    for mid in out:
        c = out[mid][2][friend]
        if c[1] > 0:
            kept += 1
            if kept > n:
                c[:] = [0] * len(c)
    return out


def test_per_friend_floor_is_a_named_twenty():
    assert ms.PER_FRIEND_MIN_MATCHES == 20


def test_friend_below_the_floor_has_no_ci_or_shrunk_and_leaves_the_others_alone():
    ds = data("planted")
    pooled = ms.within_effect(stats_of(ds))["friend"]["coef"]
    per = stats_of(ds, split="per_friend")
    below = ms.per_friend_effects(_with_friend_matches(per, 1, ms.PER_FRIEND_MIN_MATCHES - 1), pooled, 100, 3)
    r = below[1]
    assert r["n_matches"] == ms.PER_FRIEND_MIN_MATCHES - 1
    assert np.isfinite(r["est"]) and r["n_window"] > 0
    for key in ("lo", "hi", "p", "var", "shrunk"):
        assert np.isnan(r[key]), key
    assert r["p_label"] == "n/a"
    others = [2, 3, 4, 5]
    expected = ms.per_friend([below[g]["est"] for g in others], [below[g]["var"] for g in others], pooled)
    assert [below[g]["shrunk"] for g in others] == pytest.approx(expected)
    at = ms.per_friend_effects(_with_friend_matches(per, 1, ms.PER_FRIEND_MIN_MATCHES), pooled, 100, 3)
    assert at[1]["n_matches"] == ms.PER_FRIEND_MIN_MATCHES
    for key in ("lo", "hi", "p", "var", "shrunk"):
        assert np.isfinite(at[1][key]), key


def test_zero_window_duels_give_nan_not_zero():
    ds = data("planted")
    window, comparison = sets(ds)
    no_duels = ms.Measure("a", 100.0, lambda row: () if row.is_friend else (0.5, -0.5))
    for split in ("friend", "per_friend"):
        stats = ms.match_stats(window, comparison, no_duels, split, True, events=ds.events["multikill"])
        for res in ms.within_effect(stats).values():
            assert np.isnan(res["coef"]) and res["n_window"] > 0
        assert np.isnan(ms.bootstrap(stats, 5, seed=1)).all()
    rows = ms.per_friend_effects(ms.match_stats(window, comparison, no_duels, "per_friend", True), 1.0, 20, 1)
    assert rows and all(np.isnan(r["est"]) and np.isnan(r["shrunk"]) for r in rows.values())


# ---------------------------------------------------------------- match-level conditions

def _session_rows(ds, measure="a"):
    return ms.match_outcomes(ds.rows, ds.measure(measure))


def _reference_match_level(rows, level_of, reference, levels):
    """Player fixed effect recomputed over the rows given, level dummies split friend / other."""
    Z, y, pid = [], [], []
    for (m, p, f, v) in rows:
        lv = level_of(p, m)
        Z.append([float(lv == l and bool(f) == side) for l in levels for side in (True, False)])
        y.append(v)
        pid.append(p)
    Z, y, pid = np.array(Z), np.array(y), np.array(pid)
    for p in np.unique(pid):
        sel = pid == p
        Z[sel] -= Z[sel].mean(axis=0)
        y[sel] -= y[sel].mean()
    beta = np.linalg.lstsq(Z, y, rcond=1e-10)[0]
    return {l: beta[2 * i] for i, l in enumerate(levels)}


def test_match_level_effect_on_resampled_rows_equals_row_level_fit():
    ds = data("session")
    rows = _session_rows(ds)
    level_of = lambda p, m: ds.truth["session"][m]
    picks = [3, 3, 7, 9, 10, 11, 11, 14, 15, 16, 17, 18]
    by_match = {}
    for r in rows:
        by_match.setdefault(r[0], []).append(r)
    dup = [r for i in picks for r in by_match[FIRST + i]]
    got = ms.match_level_effect(dup, level_of, 2)
    want = _reference_match_level(dup, level_of, 2, [1, 3])
    assert set(got) == {1, 3}
    for l in (1, 3):
        assert got[l] == pytest.approx(want[l], abs=1e-9)
    # the weighted path the bootstrap uses is the same thing as repeating rows
    weights = {}
    for i in picks:
        weights[FIRST + i] = weights.get(FIRST + i, 0) + 1
    once = [r for mid in weights for r in by_match[mid]]
    weighted = ms.match_level_effect(once, level_of, 2, match_weights=weights)
    for l in (1, 3):
        assert weighted[l] == pytest.approx(want[l], abs=1e-9)


def test_session_effect_planted_in_match_one_is_recovered():
    ds = data("session")
    rows = _session_rows(ds)
    level_of = lambda p, m: ds.truth["session"][m]
    point = ms.match_level_effect(rows, level_of, 2)
    boot = ms.match_level_bootstrap(rows, level_of, 2, DRAWS, ms.seed_for(0, "session|1|a|friend"))
    levels = ms.match_level_levels(rows, level_of, 2)
    assert levels == [1, 3] and boot.shape == (DRAWS, 2)
    s1 = ms.summarise(point[1], boot[:, 0])
    assert covers(s1, 5.0) and s1["lo"] > 0, s1
    assert abs(s1["est"] - 5.0) < 2.0
    s3 = ms.summarise(point[3], boot[:, 1])
    assert s3["est"] < s1["est"] - 2.0  # level 3 carries no planted effect
    counts = ms.match_level_counts(rows, level_of, 2)
    assert counts[1]["n_players"] == 5 and counts[1]["n_matches"] > 60


def test_match_level_has_no_effect_without_a_planted_one():
    ds = data("none1")
    rows = _session_rows(ds)
    level_of = lambda p, m: ds.truth["session"][m]
    point = ms.match_level_effect(rows, level_of, 2)
    boot = ms.match_level_bootstrap(rows, level_of, 2, DRAWS, 4)
    for j, l in enumerate(ms.match_level_levels(rows, level_of, 2)):
        assert covers(ms.summarise(point[l], boot[:, j]), 0.0)


def _two_friend_rows(level_a_only=True):
    """Friend 1 plays only at level 2, friend 2 only at the reference level 1: no friend has both."""
    rows, levels = [], {}
    for i in range(6):
        rows.append((FIRST + i, 1, True, 10.0 + i))
        levels[(1, FIRST + i)] = 2
        rows.append((FIRST + i, 2, True, 2.0 + i))
        levels[(2, FIRST + i)] = 1
    return rows, (lambda p, m: levels.get((p, m)))


def test_match_level_counts_say_how_many_friends_hold_both_levels():
    rows, level_of = _two_friend_rows()
    counts = ms.match_level_counts(rows, level_of, 1)
    assert counts[2]["n_matches"] == 6 and counts[2]["ref_matches"] == 6
    assert counts[2]["n_both"] == 0
    # friend 2 also plays level 2 in two matches: now one friend holds both
    rows2 = rows + [(FIRST + 20, 2, True, 5.0), (FIRST + 21, 2, True, 6.0)]
    lv = {(FIRST + 20, 2): 2, (FIRST + 21, 2): 2}
    both = ms.match_level_counts(rows2, lambda p, m: lv.get((m, p)) or level_of(p, m), 1)
    assert both[2]["n_both"] == 1 and both[2]["n_matches"] == 8


def test_match_level_counts_leave_strangers_out_of_every_count():
    rows, level_of = _two_friend_rows()
    rows.append((FIRST, 99, False, 1.0))
    counts = ms.match_level_counts(rows, lambda p, m: 2 if p == 99 else level_of(p, m), 1)
    assert counts[2]["n_players"] == 1 and counts[2]["n_both"] == 0


def test_drop_overlap_removes_outcome_rows_from_the_comparison():
    ds = data("planted")
    window, comparison = mr.windows(ds.events["multikill"], ds.by_mp, 2, placebo=True)
    w2, c2 = ms.drop_overlap(window, comparison)
    assert set(w2) == set(c2)
    for mp in w2:
        assert not {r.round_number for r in w2[mp]} & {r.round_number for r in c2[mp]}
    assert sum(len(v) for v in c2.values()) <= sum(len(v) for v in comparison.values())
