"""The values build (W4): what holding a cell or an area is worth, in round-win points, from decoded round records.
Pure: no database. Values are adjusted (R7: the round result minus Critical Util's stored estimator), cluster-bootstrapped
by match (R10), labelled by R12, and checked against held-out matches (R13).

`build` returns {"meta": {...}, "cells": {(side, window_key | "any"): {array slice}}}; every cell array lines up with
meta["walk"] (the grid cells walkable in at least one round, ascending).
"""
from __future__ import annotations

import io
from typing import NamedTuple

import numpy as np

from app.services import stats_math, util_model

CALCULATION_VERSION = 1
MIN_ROUNDS = 10
MIN_MATCHES = 3
DRAWS = 1000
SEED = 0
NO_GAIN_PTS = 3.0
RIDGE_LAMBDA = 25.0
FOLDS = 5

SIDES = ("attack", "defense")
LABELS = ("no_data", "no_gain", "unclear", "value")     # codes 0..3
_CHUNK_COLS = 2000                                       # 1000 draws x 2000 columns x 8 bytes = 16 MB per array


class RoundIn(NamedTuple):
    match_id: object
    record: dict
    clock_offset: float
    covered: bool


# ---- labels (R12) ---------------------------------------------------------

def label_for(lo, hi, passes_n: bool = True) -> str:
    if not passes_n or lo is None or hi is None or not (np.isfinite(lo) and np.isfinite(hi)):
        return "no_data"
    if lo <= 0.0 <= hi:
        return "no_gain" if hi < NO_GAIN_PTS else "unclear"
    return "value"


# ---- the bootstrap (R10) --------------------------------------------------

_PICKS: dict = {}


def _pick_counts(M: int, draws: int, seed: int) -> np.ndarray:
    """[draws, M]: how often each match is picked in each draw, drawing one `rng.integers(0, M, size=M)` per draw in
    order, exactly as stats_math._resample does."""
    key = (M, draws, seed)
    if key not in _PICKS:
        rng = np.random.default_rng(seed)
        out = np.zeros((draws, M), dtype=np.float64)
        for i in range(draws):
            out[i] = np.bincount(rng.integers(0, M, size=M), minlength=M)
        if len(_PICKS) > 64:
            _PICKS.clear()
        _PICKS[key] = out
    return _PICKS[key]


def cluster_bootstrap_matrix(sums, counts, other_sums=None, other_counts=None, draws: int = DRAWS,
                             seed: int = SEED, alpha: float = 0.05):
    """95% percentile intervals for J statistics at once. `sums`/`counts` are [M, J] per match. With `other_*` the
    statistic is mean(held) - mean(other); without, mean(sums)/mean(counts). A draw where a column's statistic is
    undefined (an empty group) is dropped for that column only. Returns (lo[J], hi[J]); NaN when no draw is defined."""
    sums = np.asarray(sums, dtype=np.float64)
    counts = np.asarray(counts, dtype=np.float64)
    M, J = sums.shape
    lo = np.full(J, np.nan)
    hi = np.full(J, np.nan)
    if M == 0 or J == 0:
        return lo, hi
    C = _pick_counts(M, draws, seed)
    two = other_sums is not None
    if two:
        other_sums = np.asarray(other_sums, dtype=np.float64)
        other_counts = np.asarray(other_counts, dtype=np.float64)
    for a in range(0, J, _CHUNK_COLS):
        b = min(J, a + _CHUNK_COLS)
        with np.errstate(divide="ignore", invalid="ignore"):
            n1 = C @ counts[:, a:b]
            stat = np.where(n1 > 0, (C @ sums[:, a:b]) / n1, np.nan)
            if two:
                n2 = C @ other_counts[:, a:b]
                stat = stat - np.where(n2 > 0, (C @ other_sums[:, a:b]) / n2, np.nan)
        stat[~np.isfinite(stat)] = np.nan
        ok = np.isfinite(stat).any(axis=0)
        if ok.any():
            q = np.nanpercentile(stat[:, ok], [100 * alpha / 2, 100 * (1 - alpha / 2)], axis=0)
            idx = np.flatnonzero(ok) + a
            lo[idx], hi[idx] = q[0], q[1]
    return lo, hi


# ---- the sample table -----------------------------------------------------

class MatchSamples(NamedTuple):
    match_id: object
    wcode: np.ndarray       # int[N]: index into the window keys
    rid: np.ndarray         # int[N]: round id (rows of one round are adjacent)
    res: np.ndarray         # float[N]: (won - expected) x 100
    exp: np.ndarray         # float[N]: expected win probability
    won: np.ndarray         # float[N]: 0 / 1
    held: np.ndarray        # bool[N, J]: the side held the cell for the whole window
    con: np.ndarray         # bool[N, J]: the cell was contested in the window
    a_held: np.ndarray      # bool[N, A]: the side controlled the area
    a_con: np.ndarray       # bool[N, A]: the area was contested (D12: half claimed, neither side at 90%)


def _walk_cells(record) -> np.ndarray:
    out = []
    for start, n in record["walk"]:
        out.append(np.arange(start, start + n, dtype=np.int64))
    return np.concatenate(out) if out else np.zeros(0, dtype=np.int64)


def _match_key(mid):
    """Sorted match order: ints numerically first, then anything else by text."""
    if isinstance(mid, (int, np.integer)) and not isinstance(mid, bool):
        return (0, int(mid), "")
    return (1, 0, str(mid))


def _expected(model, side, alive, plant, end, offset) -> float:
    planted = plant is not None and plant <= end
    return util_model.p_side(model, side, int(alive[0]), int(alive[1]), planted, end + offset,
                             None if plant is None else plant + offset)


def _side_samples(counted, side, model, walk_all, area_names, window_keys) -> list:
    from app.controlvalue import record as rec

    J, A = len(walk_all), len(area_names)
    a_pos = {n: i for i, n in enumerate(area_names)}
    w_pos = {k: i for i, k in enumerate(window_keys)}
    by_match: dict = {}
    for rid, r in enumerate(counted):
        by_match.setdefault(r.match_id, []).append((rid, r))
    out = []
    for mid in sorted(by_match, key=_match_key):
        rows = []
        for rid, r in by_match[mid]:
            record = r.record
            won = 1.0 if record["winner"] == side else 0.0
            for w in record["windows"]:
                if w.get("alive") is None:
                    continue
                e = _expected(model, side, w["alive"], record["plant"], w["end"], r.clock_offset)
                held = rec.cell_mask(record, w["key"], side)[walk_all]
                con = rec.cell_mask(record, w["key"], "contested")[walk_all]
                ah = np.zeros(A, dtype=bool)
                an = np.zeros(A, dtype=bool)
                for name, s in w["areas"].items():
                    if name in a_pos:
                        ah[a_pos[name]] = s == side
                for name in w.get("contested_areas") or ():       # absent in a record made before the field
                    if name in a_pos:
                        an[a_pos[name]] = True
                rows.append((w_pos[w["key"]], rid, (won - e) * 100.0, e, won, held, con, ah, an))
        if not rows:
            continue
        out.append(MatchSamples(
            mid, np.array([x[0] for x in rows]), np.array([x[1] for x in rows]),
            np.array([x[2] for x in rows]), np.array([x[3] for x in rows]), np.array([x[4] for x in rows]),
            np.array([x[5] for x in rows], dtype=bool).reshape(len(rows), J),
            np.array([x[6] for x in rows], dtype=bool).reshape(len(rows), J),
            np.array([x[7] for x in rows], dtype=bool).reshape(len(rows), A),
            np.array([x[8] for x in rows], dtype=bool).reshape(len(rows), A)))
    return out


# ---- one effect table -----------------------------------------------------

def _effects(blocks) -> dict:
    """blocks: one (res[N], rid[N], H[N, J], Cn[N, J]) per match with samples. R8/R9/R10/R12."""
    M = len(blocks)
    J = blocks[0][2].shape[1] if blocks else 0
    S_h = np.zeros((M, J)); N_h = np.zeros((M, J)); S_o = np.zeros((M, J)); N_o = np.zeros((M, J))
    R_h = np.zeros((M, J), dtype=np.int64); R_o = np.zeros((M, J), dtype=np.int64)
    con = np.zeros(J); total = 0
    for i, (res, rid, H, Cn) in enumerate(blocks):
        n = len(res)
        S_h[i] = res @ H
        N_h[i] = H.sum(0)
        S_o[i] = res.sum() - S_h[i]
        N_o[i] = n - N_h[i]
        starts = np.flatnonzero(np.r_[True, rid[1:] != rid[:-1]])
        R_h[i] = np.logical_or.reduceat(H, starts, axis=0).sum(0)
        R_o[i] = np.logical_or.reduceat(~H, starts, axis=0).sum(0)
        con += Cn.sum(0)
        total += n
    n_held, n_other = R_h.sum(0), R_o.sum(0)
    m_held, m_other = (R_h > 0).sum(0), (R_o > 0).sum(0)
    passes = (n_held >= MIN_ROUNDS) & (n_other >= MIN_ROUNDS) & (m_held >= MIN_MATCHES) & (m_other >= MIN_MATCHES)
    value = np.full(J, np.nan); lo = np.full(J, np.nan); hi = np.full(J, np.nan)
    idx = np.flatnonzero(passes)
    if idx.size:
        with np.errstate(divide="ignore", invalid="ignore"):
            value[idx] = S_h[:, idx].sum(0) / N_h[:, idx].sum(0) - S_o[:, idx].sum(0) / N_o[:, idx].sum(0)
        lo[idx], hi[idx] = cluster_bootstrap_matrix(S_h[:, idx], N_h[:, idx], S_o[:, idx], N_o[:, idx])
    label = np.zeros(J, dtype=np.int8)
    for j in idx:
        label[j] = LABELS.index(label_for(lo[j], hi[j]))
    shown = label > 0
    value[~shown] = np.nan
    lo[~shown] = np.nan
    hi[~shown] = np.nan
    return {
        "value": np.round(value, 1).astype(np.float32), "lo": np.round(lo, 1).astype(np.float32),
        "hi": np.round(hi, 1).astype(np.float32),
        "contested": (np.round(con / total, 3) if total else np.zeros(J)).astype(np.float32),
        "n_held": np.minimum(n_held, 32767).astype(np.int16), "n_other": np.minimum(n_other, 32767).astype(np.int16),
        "label": label,
    }


def _blocks(per_match, wcode=None, cells=True) -> list:
    out = []
    for m in per_match:
        keep = slice(None) if wcode is None else (m.wcode == wcode)
        res, rid = m.res[keep], m.rid[keep]
        if not len(res):
            continue
        if cells:
            out.append((res, rid, m.held[keep], m.con[keep]))
        else:
            out.append((res, rid, m.a_held[keep], m.a_con[keep]))
    return out


# ---- the map check (R13) --------------------------------------------------

def _ridge(X, y, penalty, lam):
    n, p = X.shape
    gram = X.T @ X + np.diag(lam * penalty + 1e-8)
    try:
        return np.linalg.solve(gram, X.T @ y)
    except np.linalg.LinAlgError:
        return np.linalg.pinv(gram) @ (X.T @ y)


def oof_predict(X, y, folds, penalty, lam: float = RIDGE_LAMBDA) -> np.ndarray:
    """Out-of-fold ridge predictions: each row is predicted by a fit that never saw its fold."""
    X = np.asarray(X, dtype=float); y = np.asarray(y, dtype=float); folds = np.asarray(folds)
    pen = np.asarray(penalty, dtype=float)
    pred = np.zeros(len(y))
    for k in np.unique(folds):
        test = folds == k
        if test.all():
            continue
        beta = _ridge(X[~test], y[~test], pen, lam)
        pred[test] = X[test] @ beta
    return pred


def _map_check(per_match, n_windows, n_areas) -> dict:
    mids = [m.match_id for m in per_match]
    if len(mids) < 4:
        return {"folds": 0, "loss_expected": None, "loss_areas": None, "improves": None,
                "note": "too few matches to check"}
    if n_areas == 0:
        return {"folds": 0, "loss_expected": None, "loss_areas": None, "improves": None, "note": "no areas to check"}
    K = min(FOLDS, len(mids))
    X, y, e, won, folds = [], [], [], [], []
    for i, m in enumerate(per_match):                  # per_match is in sorted match order
        onehot = np.zeros((len(m.res), n_windows))
        onehot[np.arange(len(m.res)), m.wcode] = 1.0
        X.append(np.hstack([m.a_held.astype(float), onehot]))
        y.append(m.res / 100.0); e.append(m.exp); won.append(m.won)
        folds.append(np.full(len(m.res), i % K))
    X, y, e, won, folds = (np.vstack(X), np.concatenate(y), np.concatenate(e), np.concatenate(won),
                           np.concatenate(folds))
    penalty = np.r_[np.ones(n_areas), np.zeros(n_windows)]
    pred = oof_predict(X, y, folds, penalty)
    le = stats_math.log_loss(e, won)
    la = stats_math.log_loss(np.clip(e + pred, 0.01, 0.99), won)
    improves = bool(la < le)
    return {"folds": int(K), "loss_expected": round(float(le), 4), "loss_areas": round(float(la), 4),
            "improves": improves,
            "note": "areas improve out-of-fold prediction" if improves else "areas do not improve out-of-fold prediction"}


# ---- contests -------------------------------------------------------------

def _contests(counted, model, side) -> dict:
    """Per area: how many contests there were and how many this side won, and the adjusted figure over the contests
    it won (the round result minus the stored estimator at the win time). The figure follows the area rules (R9,
    R12): it shows only when the won contests cover at least MIN_ROUNDS distinct rounds from at least MIN_MATCHES
    matches (distinct rounds, not contests: one round can hold several), else it is stored as None with the label
    "no_data". `n_rounds` and `matches` are always the won contests' own."""
    stats: dict = {}
    for rid, r in enumerate(counted):
        rec = r.record
        won_round = 1.0 if rec["winner"] == side else 0.0
        for name, rows in rec["contests"].items():
            s = stats.setdefault(name, {"n": 0, "won": 0, "unresolved": 0, "adj": {}, "rounds": set()})
            for t, winner, tw, alive in rows:
                s["n"] += 1
                if winner is None:
                    s["unresolved"] += 1
                elif winner == side:
                    s["won"] += 1
                    s["rounds"].add(rid)
                    exp = _expected(model, side, alive, rec["plant"], tw, r.clock_offset) if alive else 0.5
                    s["adj"].setdefault(r.match_id, []).append((won_round - exp) * 100.0)
    out = {}
    for name in sorted(stats):
        s = stats[name]
        matches = len(s["adj"])
        row = {"n": s["n"], "won": s["won"], "unresolved": s["unresolved"], "n_rounds": len(s["rounds"]),
               "matches": matches, "label": "no_data", "value": None, "lo": None, "hi": None}
        if len(s["rounds"]) >= MIN_ROUNDS and matches >= MIN_MATCHES:
            mids = sorted(s["adj"], key=_match_key)
            sums = np.array([[sum(s["adj"][m])] for m in mids])
            cnts = np.array([[len(s["adj"][m])] for m in mids], dtype=float)
            lo, hi = cluster_bootstrap_matrix(sums, cnts)
            lo, hi = _num(lo[0]), _num(hi[0])
            label = label_for(lo, hi)
            if label != "no_data":
                row.update(label=label, value=round(float(sums.sum() / cnts.sum()), 1),
                           lo=round(lo, 1), hi=round(hi, 1))
        out[name] = row
    return out


# ---- build ----------------------------------------------------------------

def _num(x):
    return None if x is None or not np.isfinite(x) else float(x)


def build(rounds, model: dict) -> dict:
    uncovered = [r for r in rounds if not r.covered]
    covered = [r for r in rounds if r.covered]
    no_winner = [r for r in covered if r.record.get("winner") is None]
    counted = [r for r in covered if r.record.get("winner") is not None]

    walk_all = np.array(sorted(set().union(*[set(_walk_cells(r.record).tolist()) for r in counted])), dtype=np.int64) \
        if counted else np.zeros(0, dtype=np.int64)
    area_names = sorted(set().union(*[set(r.record["areas"]) for r in counted])) if counted else []
    wins: dict = {}
    for r in counted:
        for w in r.record["windows"]:
            if w.get("alive") is not None:
                wins.setdefault(w["key"], {"label": w["label"], "rounds": set()})["rounds"].add(id(r))

    def order(k):
        kind, n = k.split(":")
        return (0 if kind == "pre" else 1, int(n))

    window_keys = sorted(wins, key=order)
    windows = [{"key": k, "label": wins[k]["label"], "n_rounds": len(wins[k]["rounds"])} for k in window_keys]

    cells: dict = {}
    area_out: dict = {}
    contest_out: dict = {}
    check: dict = {}
    n_matches = len({r.match_id for r in counted})
    for side in SIDES:
        per_match = _side_samples(counted, side, model, walk_all, area_names, window_keys)
        area_out[side] = {}
        for key in window_keys + ["any"]:
            code = None if key == "any" else window_keys.index(key)
            cells[(side, key)] = _effects(_blocks(per_match, code, True)) if per_match else _empty(len(walk_all))
            eff = _effects(_blocks(per_match, code, False)) if per_match and area_names else None
            area_out[side][key] = {}
            for j, name in enumerate(area_names):
                if eff is None:
                    break
                lab = int(eff["label"][j])
                area_out[side][key][name] = {
                    "value": _num(eff["value"][j]), "lo": _num(eff["lo"][j]), "hi": _num(eff["hi"][j]),
                    "n_held": int(eff["n_held"][j]), "n_other": int(eff["n_other"][j]), "label": LABELS[lab],
                    "contested_share": _num(eff["contested"][j]),
                }
        contest_out[side] = _contests(counted, model, side)
        check[side] = _map_check(per_match, len(window_keys), len(area_names))
    meta = {
        "version": CALCULATION_VERSION, "rounds": len(counted), "matches": n_matches,
        "left_out_uncovered": len(uncovered), "left_out_no_winner": len(no_winner),
        "walk": [int(c) for c in walk_all], "areas_list": area_names, "windows": windows,
        "areas": area_out, "contests": contest_out, "map_check": check,
    }
    return {"meta": meta, "cells": cells}


def _empty(J) -> dict:
    return {"value": np.full(J, np.nan, dtype=np.float32), "lo": np.full(J, np.nan, dtype=np.float32),
            "hi": np.full(J, np.nan, dtype=np.float32), "contested": np.zeros(J, dtype=np.float32),
            "n_held": np.zeros(J, dtype=np.int16), "n_other": np.zeros(J, dtype=np.int16),
            "label": np.zeros(J, dtype=np.int8)}


# ---- storage --------------------------------------------------------------

def pack_slice(slice_: dict) -> bytes:
    buf = io.BytesIO()
    np.savez_compressed(buf, **{k: np.asarray(v) for k, v in slice_.items()})
    return buf.getvalue()


def unpack_slice(data: bytes) -> dict:
    with np.load(io.BytesIO(data), allow_pickle=False) as z:
        return {k: z[k] for k in z.files}
