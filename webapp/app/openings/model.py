"""The opening predictor: a counting table with shrinkage, scored leave-one-match-out.

No learned model. A record is a dict: ``match`` (cluster key), ``label`` and
``ctx`` = (round_type, prev, last), prev in "won"/"lost"/"?" and last the previous
round's label in the same match and side, or "?".
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict

from app.services import stats_math

M = 5
MIN_ROUNDS = 30
MIN_MATCHES = 4
BOOT_DRAWS = 1000


def eligible(records) -> bool:
    records = list(records)
    return len(records) >= MIN_ROUNDS and len({r["match"] for r in records}) >= MIN_MATCHES


def _shrink(counts: Counter, parent: dict, vocab, m: float) -> dict:
    n = sum(counts.values())
    return {v: (counts.get(v, 0) + m * parent[v]) / (n + m) for v in vocab}


class Predictor:
    def __init__(self, train, vocab, m: float = M):
        self.vocab = list(vocab)
        self.m = m
        train = list(train)
        root_counts = Counter(r["label"] for r in train)
        n = len(train)
        self.root = {v: (root_counts.get(v, 0) + 1) / (n + len(self.vocab)) for v in self.vocab}
        by_type: dict = defaultdict(Counter)
        by_ctx: dict = defaultdict(Counter)
        for r in train:
            by_type[r["ctx"][0]][r["label"]] += 1
            by_ctx[tuple(r["ctx"])][r["label"]] += 1
        self.level1 = {t: _shrink(c, self.root, self.vocab, m) for t, c in by_type.items()}
        self.level2 = {
            ctx: _shrink(c, self.level1[ctx[0]], self.vocab, m) for ctx, c in by_ctx.items()
        }

    def predict(self, ctx) -> dict:
        ctx = tuple(ctx)
        if ctx in self.level2:
            return dict(self.level2[ctx])
        if ctx[0] in self.level1:
            return dict(self.level1[ctx[0]])
        return dict(self.root)


def baseline(train, vocab) -> dict:
    vocab = list(vocab)
    counts = Counter(r["label"] for r in train)
    n = sum(counts.values())
    return {v: (counts.get(v, 0) + 1) / (n + len(vocab)) for v in vocab}


def _ranked(p: dict) -> list:
    return sorted(p, key=lambda k: (-p[k], k))


def lomo(records, m: float = M) -> list:
    records = list(records)
    vocab = sorted({r["label"] for r in records})
    out = []
    for match in sorted({r["match"] for r in records}, key=str):
        train = [r for r in records if r["match"] != match]
        predictor = Predictor(train, vocab, m)
        p_a = baseline(train, vocab)
        rank_a = _ranked(p_a)
        for r in records:
            if r["match"] != match:
                continue
            p_b = predictor.predict(r["ctx"])
            rank_b = _ranked(p_b)
            actual = r["label"]
            out.append({
                "match": match,
                "actual": actual,
                "p_b": p_b,
                "p_a": p_a,
                "b_top1": rank_b[0] == actual,
                "b_top2": actual in rank_b[:2],
                "a_top1": rank_a[0] == actual,
                "a_top2": actual in rank_a[:2],
            })
    return out


def scores(results) -> dict:
    results = list(results)
    n = len(results)
    if n == 0:
        return {"n": 0}
    out: dict = {"n": n}
    for tag in ("b", "a"):
        p_key = "p_" + tag
        out[tag + "_top1"] = sum(1 for r in results if r[tag + "_top1"]) / n
        out[tag + "_top2"] = sum(1 for r in results if r.get(tag + "_top2", r[tag + "_top1"])) / n
        out[tag + "_logloss"] = sum(-math.log(r[p_key][r["actual"]]) for r in results) / n
        out[tag + "_brier"] = sum(
            sum((p - (1.0 if v == r["actual"] else 0.0)) ** 2 for v, p in r[p_key].items())
            for r in results
        ) / n
    return out


def ci(results, key: str, draws: int = BOOT_DRAWS, seed: int = 0):
    per_match: dict = {}
    for r in results:
        s, n = per_match.get(r["match"], (0.0, 0))
        per_match[r["match"]] = (s + float(r[key]), n + 1)

    def fn(sample):
        total = sum(n for _, n in sample)
        return sum(s for s, _ in sample) / total if total else None

    return stats_math.cluster_bootstrap_ci(fn, per_match, draws=draws, seed=seed)


def entropy_bits(labels) -> float:
    counts = Counter(labels)
    n = sum(counts.values())
    if n == 0 or len(counts) <= 1:
        return 0.0
    return float(-sum((c / n) * math.log2(c / n) for c in counts.values()))


def _estimate(sample) -> float | None:
    """Weighted mean of per-type differences over a list of per-match aggregates."""
    agg: dict = defaultdict(lambda: [0, 0.0, 0, 0.0])
    for match_agg in sample:
        for t, (n1, s1, n0, s0) in match_agg.items():
            a = agg[t]
            a[0] += n1
            a[1] += s1
            a[2] += n0
            a[3] += s0
    num = den = 0.0
    for n1, s1, n0, s0 in agg.values():
        if n1 and n0:
            w = n1 * n0 / (n1 + n0)
            num += w * (s1 / n1 - s0 / n0)
            den += w
    return num / den if den else None


def matters(records, outcome: str, split: str, draws: int = BOOT_DRAWS, seed: int = 0):
    per_match: dict = {}
    n_split = n_other = 0
    for r in records:
        value = r.get(outcome)
        if value is None:
            continue
        t = r["round_type"]
        agg = per_match.setdefault(r["match"], {}).setdefault(t, [0, 0.0, 0, 0.0])
        if r[split]:
            agg[0] += 1
            agg[1] += float(value)
            n_split += 1
        else:
            agg[2] += 1
            agg[3] += float(value)
            n_other += 1
    per_match = {k: {t: tuple(a) for t, a in v.items()} for k, v in per_match.items()}
    diff = _estimate(list(per_match.values()))
    if diff is None:
        return None
    lo, hi = stats_math.cluster_bootstrap_ci(_estimate, per_match, draws=draws, seed=seed)
    return {"diff": diff, "lo": lo, "hi": hi, "n_split": n_split, "n_other": n_other,
            "clear": bool(lo > 0 or hi < 0)}


def team_default(labels) -> str:
    counts = Counter(labels)
    parts = []
    for label, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        sep = " " if (" " in label or label == "Spawn") else ""
        parts.append(f"{n}{sep}{label}")
    return " ".join(parts)
