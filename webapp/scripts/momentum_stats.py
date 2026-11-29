"""Momentum research statistics: cross-fit duel expectation, within-player-match effects, cluster bootstrap.

Pure numpy and database-free. It never imports `momentum_rows` or anything under `app.models`; rows are
duck-typed on the PlayerRound fields (match_id, round_number, player_id, match_player_id, side, half,
score_for, score_against, loadout, team_loadout, enemy_loadout, kills, impact, death_impact, duels,
is_friend). The analysis it serves is pre-declared in
docs/superpowers/specs/2026-11-26-momentum-research-design.md.

Choices fixed here:
- Shrinkage (`per_friend`): the variance of the per-friend estimates is the SAMPLE variance (ddof=1) around
  their own mean, tau^2 = max(0, var(estimates) - mean(variances)), shrunk_i = pooled + tau^2/(tau^2+v_i) *
  (est_i - pooled). The pooled value is passed in; it is not recomputed.
- The p-value is 2 x the share of bootstrap draws at or beyond 0 on the other side of the point estimate,
  capped at 1. All draws on one side gives p = 0, reported as "< 2/draws" (the smallest non-zero value p can
  take). Draws that are NaN are dropped and counted (`n_dropped`).
- D10 / D11 row floor: a printed CI, p, Holm or BH value needs at least MIN_MATCHES matches that hold observations
  behind the figure; `floored` is the below-floor result (raw figure kept, everything else NaN).
- Only the friend coefficient is ever returned (R7): the other players' coefficient is fitted but not exposed.
- A row's friend / non-friend split is `row.is_friend`; per-friend splits key on `row.player_id`.
- A match key is `row.match_id`; a player-match is one `match_player_id` (unique across matches).
"""

from __future__ import annotations

import zlib
from collections import defaultdict

import numpy as np

from app.services import stats_math

FOLDS = 5
NA_DEFINED = "n/a: defined by the event"
CONTROL_NAMES = ("loadout", "team_loadout", "enemy_loadout", "attack", "half2", "half3", "round", "score_diff")
_RCOND = 1e-10
MIN_MATCHES = 20  # D10 / D11: matches holding observations behind a figure before it gets a CI, p, Holm or BH value
PER_FRIEND_MIN_MATCHES = MIN_MATCHES  # D10: the same floor for a friend's own row
# [events, window rounds, comparison rounds, duels, player-matches, window observations, window rounds with one]
N_COUNTS = 7


# ------------------------------------------------------------------------------------------------ expectation

def default_fold(match_id) -> int:
    return int(match_id) % FOLDS


def _cell_matrix() -> np.ndarray:
    """Design of every (own_alive, enemy_alive, side, post_plant) cell: one-hot (own, enemy) 5x5, side,
    post_plant, side x post_plant. Cell index = ((own-1)*5 + enemy-1)*4 + side*2 + post."""
    X = np.zeros((100, 28))
    for own in range(1, 6):
        for enemy in range(1, 6):
            for side in (0, 1):
                for post in (0, 1):
                    i = ((own - 1) * 5 + (enemy - 1)) * 4 + side * 2 + post
                    X[i, (own - 1) * 5 + (enemy - 1)] = 1.0
                    X[i, 25] = side
                    X[i, 26] = post
                    X[i, 27] = side * post
    return X


_CELLS = _cell_matrix()


def _cell_index(own, enemy, side, post_plant) -> int:
    own = min(max(int(own), 1), 5)
    enemy = min(max(int(enemy), 1), 5)
    return ((own - 1) * 5 + (enemy - 1)) * 4 + (1 if side == "attack" else 0) * 2 + (1 if post_plant else 0)


def duel_expectation(duels, fold_of=None) -> np.ndarray:
    """Cross-fit expected win probability per duel.

    `duels` is a list of (match_id, won, own_alive, enemy_alive, side, post_plant). Each fold (fold_of(match_id),
    default match_id % 5) is valued by a logistic fit on the other folds only, so a match is never valued by a
    fit that saw it. The fit is on the 100 state cells with counts as weights (identical to the row-level fit)."""
    fold_of = fold_of or default_fold
    n = len(duels)
    if n == 0:
        return np.zeros(0)
    fold_cache: dict = {}
    fold_ids = np.empty(n, dtype=np.int64)
    cells = np.empty(n, dtype=np.int64)
    won = np.empty(n)
    for i, (match_id, w, own, enemy, side, post) in enumerate(duels):
        f = fold_cache.get(match_id)
        if f is None:
            f = fold_cache[match_id] = int(fold_of(match_id))
        fold_ids[i] = f
        cells[i] = _cell_index(own, enemy, side, post)
        won[i] = w
    folds = np.unique(fold_ids)
    count = {f: np.bincount(cells[fold_ids == f], minlength=100).astype(float) for f in folds}
    wins = {f: np.bincount(cells[fold_ids == f], weights=won[fold_ids == f], minlength=100) for f in folds}
    total_n = sum(count.values())
    total_w = sum(wins.values())

    out = np.empty(n)
    for f in folds:
        train_n = total_n - count[f]
        train_w = total_w - wins[f]
        used = train_n > 0
        if not used.any():
            p_cells = np.full(100, 0.5)
        else:
            beta = stats_math.fit_logistic(_CELLS[used], train_w[used] / train_n[used], weights=train_n[used])
            p_cells = stats_math.predict_proba(beta, _CELLS)
        mask = fold_ids == f
        out[mask] = p_cells[cells[mask]]
    return out


def fit_duel_expectation(duels, fold_of=None) -> np.ndarray:
    """Duel residuals won - p_hat, aligned with `duels` (see duel_expectation)."""
    if not len(duels):
        return np.zeros(0)
    won = np.array([d[1] for d in duels], dtype=float)
    return won - duel_expectation(duels, fold_of)


def _z(values) -> np.ndarray:
    v = np.asarray(values, dtype=float)
    if v.size == 0:
        return v
    sd = v.std()
    return (v - v.mean()) / sd if sd > 0 else np.zeros_like(v)


def combined_scores(player_rounds, residual_sum) -> list:
    """Measure (b) per player-round: the mean of the z-scores (over all player-rounds given) of the round's duel
    residual sum (0 without duels), impact and -death_impact."""
    rows = list(player_rounds)
    res = np.asarray(residual_sum, dtype=float)
    if len(res) != len(rows):
        raise ValueError(f"residual_sum has {len(res)} values for {len(rows)} player-rounds")
    imp = np.array([r.impact for r in rows], dtype=float)
    dth = np.array([-r.death_impact for r in rows], dtype=float)
    return [float(x) for x in (_z(res) + _z(imp) + _z(dth)) / 3.0]


# ------------------------------------------------------------------------------------------------ measures

class Measure:
    """A named outcome. `values(row)` returns the observations the row contributes (one per duel for the
    duel-level measure, one for a round-level measure); `scale` turns the coefficient into reporting units."""

    def __init__(self, name: str, scale: float, values):
        self.name = name
        self.scale = scale
        self.values = values


class Prepared:
    """One cross-fit pass over a data set's player-rounds: duel residuals, per-round residual sums and the
    combined score, keyed by (match_player_id, round_number)."""

    def __init__(self, player_rounds, fold_of=None):
        self.rows = list(player_rounds)
        duels = []
        self.start = []
        for r in self.rows:
            self.start.append(len(duels))
            for d in r.duels:
                duels.append((r.match_id,) + tuple(d))
        self.start.append(len(duels))
        self.residuals = fit_duel_expectation(duels, fold_of)
        cs = np.concatenate([[0.0], np.cumsum(self.residuals)])
        start = np.array(self.start)
        self.residual_sum = cs[start[1:]] - cs[start[:-1]]
        self.combined = np.array(combined_scores(self.rows, self.residual_sum))
        self.index = {(r.match_player_id, r.round_number): i for i, r in enumerate(self.rows)}

    def _i(self, row) -> int:
        return self.index[(row.match_player_id, row.round_number)]


def measure_a(prep: Prepared) -> Measure:
    """State-adjusted duel win rate, percentage points."""
    def values(row):
        i = prep._i(row)
        return prep.residuals[prep.start[i]:prep.start[i + 1]]
    return Measure("a", 100.0, values)


def measure_b(prep: Prepared) -> Measure:
    """Combined per-round score, SD units."""
    return Measure("b", 1.0, lambda row: (prep.combined[prep._i(row)],))


def kills_measure() -> Measure:
    return Measure("kills", 1.0, lambda row: (float(row.kills),))


def first_blood_measure(first_kill_keys) -> Measure:
    """Rate of making the round's first kill, percentage points. `first_kill_keys` is a set of
    (match_player_id, round_number), e.g. momentum_rows.events(...)["first_kill"] over every match."""
    keys = first_kill_keys
    return Measure("first_blood", 100.0,
                   lambda row: (1.0 if (row.match_player_id, row.round_number) in keys else 0.0,))


def na_reason(event_name: str, measure_name: str):
    """First-blood rate after a first kill is 0 by construction (event rounds are never outcome rounds)."""
    if event_name == "first_kill" and measure_name == "first_blood":
        return NA_DEFINED
    return None


def controls_of(row) -> list:
    return [
        row.loadout / 1000.0, row.team_loadout / 5000.0, row.enemy_loadout / 5000.0,
        1.0 if row.side == "attack" else 0.0, 1.0 if row.half == 2 else 0.0, 1.0 if row.half == 3 else 0.0,
        row.round_number / 10.0, (row.score_for - row.score_against) / 5.0,
    ]


# ------------------------------------------------------------------------------------------------ within-match fits

class MatchStats(dict):
    """{match_id: (XtX, Xty, counts)} plus the layout the solver needs."""
    groups: list
    group_cols: list
    scale: float
    split: str


def _solve(XtX: np.ndarray, Xty: np.ndarray) -> np.ndarray:
    return np.linalg.lstsq(XtX, Xty, rcond=_RCOND)[0]


def drop_overlap(window_rows: dict, comparison_rows: dict):
    """Take placebo (or any outcome) rows out of the comparison rows so no row is counted twice; a player-match
    left without comparison rows drops out. Returns (window, comparison)."""
    window, comparison = {}, {}
    for mp, rows in window_rows.items():
        taken = {r.round_number for r in rows}
        rest = [r for r in comparison_rows.get(mp, []) if r.round_number not in taken]
        if rest and rows:
            window[mp] = rows
            comparison[mp] = rest
    return window, comparison


def match_stats(window_rows: dict, comparison_rows: dict, measure: Measure, split: str = "friend",
                controls: bool = True, events=None, drop_controls: tuple = ()) -> MatchStats:
    """Per match: X'X and X'y of the within-player-match model, plus counts.

    Rows are {match_player_id: [rows]} (the output of momentum_rows.windows, placebo rows already removed from
    the comparison rows). Every observation is demeaned within its player-match (Frisch-Waugh), so the fixed
    effect is nested in a match. Window columns are split friend / other (split="friend") or one per friend plus
    other (split="per_friend"); controls are shared. `events` is the event set {(match_player_id, round)} used
    only for the event counts. counts = {group: [n_events, n_window, n_comparison, n_duels, n_player_matches]}
    for the friend groups only. `drop_controls` names controls (CONTROL_NAMES) left out of the model while the
    rest stay (D9: ("score_diff",)); the default drops none."""
    if split not in ("friend", "per_friend"):
        raise ValueError(f"unknown split {split!r}")
    unknown = [n for n in drop_controls if n not in CONTROL_NAMES]
    if unknown:
        raise ValueError(f"unknown controls {unknown!r}")
    keep = [i for i, n in enumerate(CONTROL_NAMES) if n not in drop_controls]
    if split == "friend":
        groups: list = ["friend"]
    else:
        groups = sorted({r.player_id for rows in window_rows.values() for r in rows if r.is_friend})
    k = len(groups) + 1  # the last window column is "other"
    group_cols = list(range(len(groups))) if split == "per_friend" else [0]
    if split == "friend":
        k = 2
    n_ctrl = len(keep) if controls else 0
    p = k + n_ctrl
    col_of = {g: i for i, g in enumerate(groups)} if split == "per_friend" else {}

    event_count: dict = defaultdict(int)
    for mp, _ in (events or ()):
        event_count[mp] += 1

    out = MatchStats()
    out.groups, out.group_cols, out.scale, out.split = groups, group_cols, measure.scale, split
    for mp, wrows in window_rows.items():
        crows = comparison_rows.get(mp)
        if not wrows or not crows:
            continue
        match_id = wrows[0].match_id
        is_friend = bool(wrows[0].is_friend)
        if split == "friend":
            wcol = 0 if is_friend else 1
            group = "friend" if is_friend else None
        else:
            wcol = col_of[wrows[0].player_id] if is_friend else k - 1
            group = wrows[0].player_id if is_friend else None

        ys: list = []
        cols: list = []
        ctrl: list = []
        for rows, col in ((wrows, wcol), (crows, -1)):
            for row in rows:
                vals = measure.values(row)
                m = len(vals)
                if m == 0:
                    continue
                ys.extend(float(v) for v in vals)
                cols.extend([col] * m)
                if n_ctrl:
                    c = controls_of(row)
                    c = [c[i] for i in keep]
                    ctrl.extend([c] * m)
        entry = out.get(match_id)
        if entry is None:
            entry = out[match_id] = [np.zeros((p, p)), np.zeros(p), {}]
        if group is not None:
            cnt = entry[2].setdefault(group, [0] * N_COUNTS)
            cnt[0] += event_count.get(mp, 0)
            cnt[1] += len(wrows)
            cnt[2] += len(crows)
            cnt[3] += sum(len(r.duels) for r in wrows)
            cnt[4] += 1
            n_vals = [len(measure.values(r)) for r in wrows]
            cnt[5] += sum(n_vals)
            cnt[6] += sum(1 for v in n_vals if v)
        n = len(ys)
        if n < 2:
            continue
        y = np.asarray(ys)
        colv = np.asarray(cols)
        Z = np.zeros((n, p))
        sel = colv >= 0
        Z[np.nonzero(sel)[0], colv[sel]] = 1.0
        if n_ctrl:
            Z[:, k:] = np.asarray(ctrl)
        Z -= Z.mean(axis=0)
        y = y - y.mean()
        entry[0] += Z.T @ Z
        entry[1] += Z.T @ y
    for entry in out.values():
        for g in groups:
            entry[2].setdefault(g, [0] * N_COUNTS)
    return out


def _counts(stats: MatchStats, ids):
    tot = {g: [0, 0, 0, 0, 0, 0] for g in stats.groups}
    matches = {g: set() for g in stats.groups}
    for m in ids:
        for g, c in stats[m][2].items():
            if g not in tot:
                continue
            for j in range(4):
                tot[g][j] += c[j]
            tot[g][4] += c[5]
            tot[g][5] += c[6]
            if c[5] > 0:  # a match counts only when it holds an observation (measure a: a window duel)
                matches[g].add(m)
    return tot, matches


def within_effect(stats: MatchStats, match_ids=None) -> dict:
    """Solve the summed matrices (match_ids may repeat: a match drawn twice adds twice). Returns
    {"friend" | friend id: {coef, n_events, n_window, n_comparison, n_duels, n_matches, n_obs_rounds}}; coef is
    in the measure's reporting units. n_window counts every window round; n_obs_rounds and n_matches count only
    the window rounds and matches that hold an observation of the measure (measure a: a duel), the matches
    "behind the figure" for the D11 floor. The other players' coefficient is not returned (R7)."""
    ids = list(stats) if match_ids is None else list(match_ids)
    if not stats or not ids:
        return {g: {"coef": float("nan"), "n_events": 0, "n_window": 0, "n_comparison": 0, "n_duels": 0,
                    "n_matches": 0, "n_obs_rounds": 0} for g in stats.groups}
    p = next(iter(stats.values()))[1].shape[0]
    XtX = np.zeros((p, p))
    Xty = np.zeros(p)
    for m in ids:
        XtX += stats[m][0]
        Xty += stats[m][1]
    beta = _solve(XtX, Xty)
    tot, matches = _counts(stats, ids)
    out = {}
    for g, col in zip(stats.groups, stats.group_cols):
        n_ev, n_w, n_c, n_d, n_obs, n_obs_rounds = tot[g]
        out[g] = {
            # no window observation (e.g. measure a with no duel in the window) is no data, not a zero
            "coef": float(beta[col] * stats.scale) if n_w > 0 and n_obs > 0 else float("nan"),
            "n_events": n_ev, "n_window": n_w, "n_comparison": n_c, "n_duels": n_d,
            "n_matches": len(matches[g]), "n_obs_rounds": n_obs_rounds,
        }
    return out


def seed_for(base: int, key: str) -> int:
    """A condition's seed: the base seed plus a stable hash of its key ("condition|K|measure|friend")."""
    return (int(base) + zlib.crc32(key.encode("utf-8"))) % (2 ** 32)


def bootstrap(stats: MatchStats, draws: int, seed: int) -> np.ndarray:
    """Cluster bootstrap by match over the per-match matrices. Resamples match keys with rng.integers (as
    stats_math._resample); a match drawn twice adds twice. Returns the draws of the friend coefficient in
    reporting units: shape (draws,) for split="friend", (draws, n_friends) for "per_friend". A draw that
    leaves a group without window rows is NaN."""
    keys = list(stats)
    n = len(keys)
    G = len(stats.groups)
    out = np.full((draws, G), np.nan)
    if n:
        A = np.stack([stats[k][0].ravel() for k in keys])
        B = np.stack([stats[k][1] for k in keys])
        W = np.array([[stats[k][2][g][5] for g in stats.groups] for k in keys], dtype=float).reshape(n, G)
        p = B.shape[1]
        rng = np.random.default_rng(seed)
        for d in range(draws):
            idx = rng.integers(0, n, size=n)
            c = np.bincount(idx, minlength=n).astype(float)
            beta = _solve((c @ A).reshape(p, p), c @ B)
            nw = c @ W
            for j, col in enumerate(stats.group_cols):
                if nw[j] > 0:
                    out[d, j] = beta[col] * stats.scale
    return out[:, 0] if stats.split == "friend" else out


# ------------------------------------------------------------------------------------------------ summaries

def summarise(point: float, draws) -> dict:
    """{est, lo, hi, p, var, p_label, n_draws, n_dropped} from the point estimate and its bootstrap draws (NaN
    draws are dropped and counted in n_dropped). p = 2 x the share of draws at or past 0 on the other side of the
    point, capped at 1; with none past 0 it is 0, labelled "< 2/n_draws"."""
    d = np.asarray(draws, dtype=float)
    dropped = int(d.size - np.isfinite(d).sum())
    d = d[np.isfinite(d)]
    if d.size == 0:
        nan = float("nan")
        return {"est": float(point), "lo": nan, "hi": nan, "p": nan, "var": nan, "p_label": "n/a", "n_draws": 0,
                "n_dropped": dropped}
    lo, hi = np.percentile(d, [2.5, 97.5])
    if point > 0:
        other = float(np.mean(d <= 0))
    elif point < 0:
        other = float(np.mean(d >= 0))
    else:
        other = 1.0
    p = min(1.0, 2.0 * other)
    label = f"< {2.0 / d.size:g}" if p == 0 else f"{p:.3g}"
    return {"est": float(point), "lo": float(lo), "hi": float(hi), "p": p,
            "var": float(np.var(d, ddof=1)) if d.size > 1 else float("nan"), "p_label": label,
            "n_draws": int(d.size), "n_dropped": dropped}


def floored(point: float) -> dict:
    """The result of a figure below the D11 row floor: the raw figure, and no CI, p or variance."""
    nan = float("nan")
    return {"est": float(point), "lo": nan, "hi": nan, "p": nan, "var": nan, "p_label": "n/a", "n_draws": 0,
            "n_dropped": 0, "below_floor": True}


def per_friend(estimates, variances, pooled: float) -> list:
    """Empirical-Bayes shrinkage toward the pooled friend effect (R6): tau^2 = max(0, var(estimates, ddof=1) -
    mean(variances)); shrunk_i = pooled + tau^2/(tau^2 + v_i) * (est_i - pooled)."""
    est = np.asarray(estimates, dtype=float)
    var = np.asarray(variances, dtype=float)
    if est.size < 2:
        tau2 = 0.0
    else:
        tau2 = max(0.0, float(np.var(est, ddof=1) - var.mean()))
    out = []
    for e, v in zip(est, var):
        denom = tau2 + v
        weight = tau2 / denom if denom > 0 else 0.0
        out.append(float(pooled + weight * (e - pooled)))
    return out


def per_friend_effects(stats: MatchStats, pooled: float, draws: int, seed: int) -> dict:
    """{friend id: {summarise(...) keys, counts, shrunk}} from a split="per_friend" stats object.

    D10: a friend with fewer than PER_FRIEND_MIN_MATCHES matches holding their outcome rounds keeps `est` and the
    counts, but lo/hi/p/var/shrunk are NaN and p_label is "n/a"; only friends at or above the floor enter
    per_friend(...) (tau^2 and the shrinkage). A friend with no window rounds at all is left out."""
    if stats.split != "per_friend":
        raise ValueError("per_friend_effects needs split='per_friend' stats")
    nan = float("nan")
    point = within_effect(stats)
    d = bootstrap(stats, draws, seed)
    rows = {}
    for j, g in enumerate(stats.groups):
        counts = {k: v for k, v in point[g].items() if k != "coef"}
        if counts["n_window"] == 0:
            continue
        est = point[g]["coef"]
        s = summarise(est, d[:, j]) if np.isfinite(est) and counts["n_matches"] >= PER_FRIEND_MIN_MATCHES else None
        if s is None or not np.isfinite(s["var"]):
            s = floored(est)
            if not (np.isfinite(est) and counts["n_matches"] < MIN_MATCHES):
                del s["below_floor"]  # n/a for another reason (no observation, or too few finite draws)
        rows[g] = {**s, **counts, "shrunk": nan}
    ids = [g for g in rows if np.isfinite(rows[g]["var"])]
    shrunk = per_friend([rows[g]["est"] for g in ids], [rows[g]["var"] for g in ids], pooled)
    for g, s in zip(ids, shrunk):
        rows[g]["shrunk"] = s
    return rows


def holm(pvals) -> list:
    """Holm step-down adjusted p-values, in the input order (NaNs are left out of the family)."""
    p = np.asarray(pvals, dtype=float)
    ok = np.nonzero(np.isfinite(p))[0]
    out = np.full(p.shape, np.nan)
    order = ok[np.argsort(p[ok], kind="stable")]
    m = len(order)
    running = 0.0
    for rank, i in enumerate(order):
        running = max(running, (m - rank) * p[i])
        out[i] = min(1.0, running)
    return [float(x) for x in out]


def bh(pvals) -> list:
    """Benjamini-Hochberg q-values, in the input order (NaNs are left out of the family)."""
    p = np.asarray(pvals, dtype=float)
    ok = np.nonzero(np.isfinite(p))[0]
    out = np.full(p.shape, np.nan)
    order = ok[np.argsort(p[ok], kind="stable")]
    m = len(order)
    running = 1.0
    for rank in range(m - 1, -1, -1):
        i = order[rank]
        running = min(running, p[i] * m / (rank + 1))
        out[i] = min(1.0, running)
    return [float(x) for x in out]


# ------------------------------------------------------------------------------------------------ naive comparison

def naive_career_effect(window_rows: dict, comparison_rows: dict, measure: Measure, career_rows=None) -> float:
    """The comparison the design avoids (the good-day test): friends' window observations minus the player's
    career mean over all their rows (`career_rows`, default the window plus comparison rows given), in the
    measure's reporting units."""
    pool = career_rows
    if pool is None:
        pool = [r for d in (window_rows, comparison_rows) for rows in d.values() for r in rows]
    total: dict = defaultdict(float)
    count: dict = defaultdict(int)
    for r in pool:
        vals = measure.values(r)
        total[r.player_id] += float(np.sum(vals))
        count[r.player_id] += len(vals)
    diffs = []
    for rows in window_rows.values():
        for r in rows:
            if not r.is_friend or not count.get(r.player_id):
                continue
            mean = total[r.player_id] / count[r.player_id]
            diffs.extend(float(v) - mean for v in measure.values(r))
    return float(np.mean(diffs) * measure.scale) if diffs else float("nan")


# ------------------------------------------------------------------------------------------------ match-level

def match_outcomes(player_rounds, measure: Measure) -> list:
    """[(match_id, player_id, is_friend, y)]: the mean of the measure over the player's observations in the
    match, times the measure's scale. Player-matches with no observation are left out."""
    total: dict = defaultdict(float)
    count: dict = defaultdict(int)
    meta: dict = {}
    for r in player_rounds:
        key = (r.match_id, r.player_id)
        vals = measure.values(r)
        total[key] += float(np.sum(vals))
        count[key] += len(vals)
        meta[key] = bool(r.is_friend)
    return [(m, pid, meta[(m, pid)], total[(m, pid)] / count[(m, pid)] * measure.scale)
            for (m, pid) in total if count[(m, pid)]]


def _level_of(level_of, player_id, match_id):
    if callable(level_of):
        return level_of(player_id, match_id)
    return level_of.get((player_id, match_id))


def match_level_levels(match_rows, level_of, reference) -> list:
    return sorted({_level_of(level_of, r[1], r[0]) for r in match_rows} - {reference, None}, key=str)


class _MatchLevelData:
    def __init__(self, match_rows, level_of, reference):
        kept = []
        for r in match_rows:
            level = _level_of(level_of, r[1], r[0])
            if level is not None and np.isfinite(r[3]):
                kept.append((r, level))
        self.levels = sorted({lv for _, lv in kept} - {reference}, key=str)
        pos = {lv: i for i, lv in enumerate(self.levels)}
        players: dict = {}
        self.pidx = np.array([players.setdefault(r[1], len(players)) for r, _ in kept], dtype=np.int64)
        self.n_players = len(players)
        matches: dict = {}
        self.midx = np.array([matches.setdefault(r[0], len(matches)) for r, _ in kept], dtype=np.int64)
        self.n_matches = len(matches)
        self.y = np.array([r[3] for r, _ in kept], dtype=float)
        friend = np.array([bool(r[2]) for r, _ in kept], dtype=bool)
        Z = np.zeros((len(kept), 2 * len(self.levels)))
        for i, (_, lv) in enumerate(kept):
            j = pos.get(lv)
            if j is not None:
                Z[i, 2 * j + (0 if friend[i] else 1)] = 1.0
        self.Z = Z
        self.friend_cols = list(range(0, 2 * len(self.levels), 2))
        self.players_of = [r[1] for r, _ in kept]
        self.friend = friend
        self.match_ids = list(matches)

    def fit(self, w: np.ndarray) -> np.ndarray:
        """Friend coefficient per level, player fixed effect re-demeaned under row weights w (a match drawn
        twice weighs 2, the same as duplicating its rows)."""
        P = self.n_players
        sw = np.bincount(self.pidx, weights=w, minlength=P)
        safe = np.where(sw > 0, sw, 1.0)
        yd = self.y - (np.bincount(self.pidx, weights=w * self.y, minlength=P) / safe)[self.pidx]
        if not self.levels:
            return np.zeros(0)
        Zd = np.empty_like(self.Z)
        for j in range(self.Z.shape[1]):
            col = self.Z[:, j]
            Zd[:, j] = col - (np.bincount(self.pidx, weights=w * col, minlength=P) / safe)[self.pidx]
        A = Zd.T @ (Zd * w[:, None])
        b = Zd.T @ (w * yd)
        beta = _solve(A, b)
        out = beta[self.friend_cols].astype(float)
        n_friend = (self.Z[:, self.friend_cols] * w[:, None]).sum(axis=0)
        out[n_friend <= 0] = np.nan
        return out


def match_level_effect(match_rows, level_of, reference, match_weights=None) -> dict:
    """Friend effect of each non-reference level against the reference level, within player (a player fixed
    effect over their matches, recomputed over the rows given, duplicates included). `match_rows` is
    [(match_id, player_id, is_friend, y)]; `level_of` is a callable (player_id, match_id) -> level (None leaves
    the row out) or a dict keyed that way; level dummies are split friend / other and only the friend coefficient
    is returned. `match_weights` {match_id: multiplicity} is the same as repeating those rows."""
    data = _MatchLevelData(match_rows, level_of, reference)
    if match_weights is None:
        w = np.ones(len(data.y))
    else:
        mids = [r[0] for r in match_rows if _level_of(level_of, r[1], r[0]) is not None and np.isfinite(r[3])]
        w = np.array([float(match_weights.get(m, 1)) for m in mids])
    return dict(zip(data.levels, (float(x) for x in data.fit(w))))


def match_level_bootstrap(match_rows, level_of, reference, draws: int, seed: int) -> np.ndarray:
    """Cluster bootstrap of match_level_effect: resamples match ids, re-demeans the player effect each draw.
    Shape (draws, n_levels), levels in match_level_levels order."""
    data = _MatchLevelData(match_rows, level_of, reference)
    out = np.full((draws, len(data.levels)), np.nan)
    if not data.n_matches or not data.levels:
        return out
    rng = np.random.default_rng(seed)
    M = data.n_matches
    for d in range(draws):
        idx = rng.integers(0, M, size=M)
        c = np.bincount(idx, minlength=M).astype(float)
        out[d] = data.fit(c[data.midx])
    return out


def match_level_counts(match_rows, level_of, reference) -> dict:
    """{level: {n_matches, n_players, ref_matches, n_both}} over the friends' rows with a finite outcome: the
    matches and players at each non-reference level, the matches at the reference level, and how many friends
    hold both (a level no friend shares with the reference has no within-player contrast: n_both is 0)."""
    friend_rows = [(r, _level_of(level_of, r[1], r[0])) for r in match_rows if r[2] and np.isfinite(r[3])]
    at_ref = [r for r, lv in friend_rows if lv == reference]
    ref_players = {r[1] for r in at_ref}
    ref_matches = len({r[0] for r in at_ref})
    out = {}
    for lv in match_level_levels(match_rows, level_of, reference):
        rows = [r for r, got in friend_rows if got == lv]
        players = {r[1] for r in rows}
        out[lv] = {"n_matches": len({r[0] for r in rows}), "n_players": len(players),
                   "ref_matches": ref_matches, "n_both": len(players & ref_players)}
    return out
