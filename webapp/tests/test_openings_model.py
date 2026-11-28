"""Opening predictability: the shrunk predictor, leave-one-match-out scoring, does-it-matter."""
from __future__ import annotations

import math

import pytest

from app.openings import model


def rec(match, label, ctx=("FULL_BUY", "?", "?")):
    return {"match": match, "label": label, "ctx": ctx}


def test_leakage_no_record_of_match_in_its_own_training(monkeypatch):
    seen = []
    real = model.Predictor

    class Recording(real):
        def __init__(self, train, vocab, m=model.M):
            seen.append({r["match"] for r in train})
            super().__init__(train, vocab, m)

    monkeypatch.setattr(model, "Predictor", Recording)
    records = [rec(mid, "A" if i % 2 else "B") for mid in range(1, 6) for i in range(4)]
    out = model.lomo(records)
    assert len(out) == len(records)
    assert len(seen) == 5
    for matches in seen:
        assert len(matches) == 4
    # every match was held out exactly once
    held = [({1, 2, 3, 4, 5} - s) for s in seen]
    assert sorted(next(iter(h)) for h in held) == [1, 2, 3, 4, 5]
    assert all(len(h) == 1 for h in held)


def test_always_a_is_perfect_and_zero_entropy():
    records = [rec(mid, "A") for mid in range(1, 6) for _ in range(6)]
    out = model.lomo(records)
    assert all(r["b_top1"] and r["a_top1"] for r in out)
    assert model.entropy_bits([r["label"] for r in records]) == 0.0


def test_entropy_two_equal_labels_is_one_bit():
    assert model.entropy_bits(["A", "B", "A", "B"]) == pytest.approx(1.0)


def test_context_matters_b_beats_a():
    records = []
    for mid in range(1, 7):
        for i in range(10):
            prev = "won" if i % 2 else "lost"
            label = "A" if prev == "won" else "B"
            records.append(rec(mid, label, ("FULL_BUY", prev, "?")))
    out = model.lomo(records)
    sc = model.scores(out)
    # hand table: 60 rounds, 30 A / 30 B; every held-out match has 5 A and 5 B in training-equal
    # counts of the other five, so the baseline ties and picks "A" (name order): right on the 30 A rounds.
    assert sc["a_top1"] == pytest.approx(30 / 60)
    assert sc["b_top1"] == pytest.approx(60 / 60)
    assert sc["b_top1"] > sc["a_top1"]


def test_shrinkage_math_exact():
    train = [rec(1, "A", ("FULL_BUY", "won", "A")), rec(2, "A", ("FULL_BUY", "won", "A")),
             rec(1, "B", ("FULL_BUY", "lost", "B")), rec(2, "B", ("FULL_BUY", "lost", "B"))]
    p = model.Predictor(train, ["A", "B"], m=5).predict(("FULL_BUY", "won", "A"))
    assert p["A"] == pytest.approx(4.5 / 7)
    assert p["B"] == pytest.approx(2.5 / 7)
    # unseen context falls back to its parent (round type level)
    q = model.Predictor(train, ["A", "B"], m=5).predict(("FULL_BUY", "won", "B"))
    assert q["A"] == pytest.approx(0.5)
    # unseen round type falls back to root
    r = model.Predictor(train, ["A", "B"], m=5).predict(("PISTOL", "?", "?"))
    assert r["A"] == pytest.approx(0.5)


def test_label_only_in_test_match_has_positive_p_and_finite_log_loss():
    records = [rec(1, "A"), rec(1, "A"), rec(2, "A"), rec(2, "A"), rec(3, "Z"), rec(3, "A")]
    out = model.lomo(records)
    z = [r for r in out if r["actual"] == "Z"][0]
    assert z["p_b"]["Z"] > 0 and z["p_a"]["Z"] > 0
    sc = model.scores(out)
    assert math.isfinite(sc["b_logloss"]) and math.isfinite(sc["a_logloss"])


def test_eligible_floor():
    def mk(n, k):
        return [rec(i % k, "A") for i in range(n)]
    assert model.eligible(mk(29, 5)) is False
    assert model.eligible(mk(30, 3)) is False
    assert model.eligible(mk(30, 4)) is True


def test_brier_and_log_loss_hand_case():
    results = [
        {"match": 1, "actual": "A", "p_b": {"A": 0.8, "B": 0.2}, "p_a": {"A": 0.5, "B": 0.5},
         "b_top1": True, "b_top2": True, "a_top1": True, "a_top2": True},
        {"match": 2, "actual": "B", "p_b": {"A": 0.6, "B": 0.4}, "p_a": {"A": 0.5, "B": 0.5},
         "b_top1": False, "b_top2": True, "a_top1": False, "a_top2": True},
    ]
    sc = model.scores(results)
    assert sc["b_logloss"] == pytest.approx((-math.log(0.8) - math.log(0.4)) / 2)
    assert sc["a_logloss"] == pytest.approx(math.log(2))
    assert sc["b_brier"] == pytest.approx(((0.04 + 0.04) + (0.36 + 0.36)) / 2)
    assert sc["a_brier"] == pytest.approx(0.5)
    assert sc["b_top1"] == pytest.approx(0.5)
    assert sc["b_top2"] == pytest.approx(1.0)


def _matters_records():
    out = []
    for mid in range(1, 5):
        for split, val in ((True, 1.0), (False, 0.0)):
            for _ in range(2):
                out.append({"match": mid, "round_type": "ECO", "won": val, "usual": split})
        for split in (True, False):
            for val in (1.0, 0.0):
                out.append({"match": mid, "round_type": "FULL_BUY", "won": val, "usual": split})
    return out


def test_matters_weighted_difference():
    res = model.matters(_matters_records(), "won", "usual")
    assert res["diff"] == pytest.approx(0.5)
    assert res["n_split"] > 0 and res["n_other"] > 0
    assert res["lo"] <= res["diff"] <= res["hi"] or res["lo"] > 0
    assert isinstance(res["clear"], bool)


def test_matters_none_without_both_groups_and_skips_none_outcomes():
    recs = [{"match": 1, "round_type": "ECO", "won": 1.0, "usual": True},
            {"match": 2, "round_type": "FULL_BUY", "won": 0.0, "usual": False},
            {"match": 2, "round_type": "ECO", "won": None, "usual": False}]
    assert model.matters(recs, "won", "usual") is None


def test_team_default():
    assert model.team_default(["A", "B", "A", "A", "B"]) == "3A 2B"
    assert model.team_default(["A", "A", "Mid", "B", "A"]) == "3A 1B 1Mid"
    assert model.team_default(["Spawn", "A", "A", "A", "A"]) == "4A 1 Spawn"


def test_ci_and_matters_deterministic():
    records = [rec(mid, "A" if (mid + i) % 3 else "B", ("FULL_BUY", "won" if i % 2 else "lost", "?"))
               for mid in range(1, 8) for i in range(6)]
    out = model.lomo(records)
    assert model.ci(out, "b_top1", draws=200, seed=3) == model.ci(out, "b_top1", draws=200, seed=3)
    lo, hi = model.ci(out, "b_top1", draws=200, seed=3)
    assert 0.0 <= lo <= hi <= 1.0
    r = _matters_records()
    assert model.matters(r, "won", "usual", draws=200, seed=2) == model.matters(r, "won", "usual", draws=200, seed=2)
