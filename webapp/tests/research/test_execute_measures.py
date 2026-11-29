"""Per-take measures and outcome (scripts/execute_measures.py): plain dicts only."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import execute_measures as em
from app.services import util_model

DEF = {5, 6, 7, 8, 9}


def take(start=10.0, end=25.0, entrants=(10.0, 11.0, 14.0)):
    return {"site": "A", "start": start, "end": end, "end_reason": "decided",
            "entrants": [{"slot": i, "t": t, "via": 1} for i, t in enumerate(entrants)]}


def flash(landed=8.0, pop=None, effects=()):
    signals = {"landed": landed}
    if pop is not None:
        signals["pop"] = pop
    return {"t": landed - 1, "side": "attack", "kind": "blind", "kinds": ["blind"], "area": "A",
            "signals": signals, "effects": list(effects)}


def test_flash_lead_pop_before_and_after_start():
    assert em.flash_leads(take(10.0), [flash(pop=9.0)])[0]["lead"] == 1.0
    row = em.flash_leads(take(10.0), [flash(pop=11.0)])[0]
    assert row["lead"] == -1.0 and row["pop_known"] is True


def test_flash_lead_without_pop_uses_landing():
    row = em.flash_leads(take(10.0), [flash(landed=7.0)])[0]
    assert row["lead"] == 3.0 and row["pop_known"] is False


def test_flash_blinded_only_for_defenders():
    on_def = {"target": 5, "how": "blind", "t0": 9.0, "t1": 11.0}
    on_att = {"target": 1, "how": "blind", "t0": 9.0, "t1": 11.0}
    assert em.flash_leads(take(), [flash(pop=9.0, effects=[on_def])], DEF)[0]["blinded"] is True
    assert em.flash_leads(take(), [flash(pop=9.0, effects=[on_att])], DEF)[0]["blinded"] is False


def test_flash_ignores_non_blind_casts():
    smoke = {"t": 1, "side": "attack", "kind": "smoke", "kinds": ["smoke"], "signals": {"landed": 5}}
    assert em.flash_leads(take(), [smoke]) == []
    ult = {"t": 1, "side": "attack", "kind": "ult", "kinds": ["blind", "ult"], "signals": {"landed": 5}}
    assert em.flash_leads(take(), [ult]) == []
    ult["kinds"] = ["smoke", "ult"]
    assert em.smoke_timing(take(), [ult]) == []


def smoke(on=None, landed=5.0):
    signals = {"landed": landed}
    if on is not None:
        signals["on"] = on
    return {"t": 4.0, "side": "attack", "kind": "smoke", "kinds": ["smoke"], "area": "A", "signals": signals}


def test_smoke_timing():
    row = em.smoke_timing(take(8.0, 25.0), [smoke([[5, 20]])])[0]
    assert row == {"lead": 3.0, "faded": True}
    assert em.smoke_timing(take(8.0, 25.0), [smoke([[5, 30]])])[0]["faded"] is False
    assert em.smoke_timing(take(8.0, 25.0), [smoke(landed=6.0)])[0]["lead"] == 2.0


def test_spread():
    assert em.spread(take(entrants=(10, 11, 14))) == {"first_to_second": 1.0, "first_to_third": 4.0}
    assert em.spread(take(entrants=(10, 11))) == {"first_to_second": 1.0, "first_to_third": None}


def cast_with(effect):
    return {"t": 8.0, "side": "attack", "kind": "blind", "kinds": ["blind"], "area": "A", "signals": {"landed": 9.0},
            "effects": [effect]}


def test_payoff():
    eff = {"target": 5, "how": "blind", "t0": 12.0, "t1": 14.0}
    util = [cast_with(eff)]
    assert em.payoff(take(), util, [{"t": 13.0, "killer": 1, "victim": 5}], DEF) == 1
    assert em.payoff(take(), util, [{"t": 14.0, "killer": 1, "victim": 5}], DEF) == 0
    stun = [cast_with({"target": 5, "how": "stun", "t0": 12.0, "t1": 14.0})]
    assert em.payoff(take(), stun, [{"t": 13.0, "killer": 6, "victim": 5}], DEF) == 0
    assert em.payoff(take(), stun, [{"t": 13.0, "killer": 1, "victim": 5}], DEF) == 1
    conc = [cast_with({"target": 5, "how": "concussed", "t0": 12.0, "t1": 14.0})]   # the real util.json spelling
    assert em.payoff(take(), conc, [{"t": 13.0, "killer": 1, "victim": 5}], DEF) == 1
    for how in ("nearsighted", "nearsight", "reveal", "slowed", "hindered", "suppressed"):
        weak = [cast_with({"target": 5, "how": how, "t0": 12.0, "t1": 14.0})]
        assert em.payoff(take(), weak, [{"t": 13.0, "killer": 1, "victim": 5}], DEF) == 0
    assert em.payoff(take(), util, [{"t": 13.0, "killer": 1, "victim": 2}], DEF) == 0
    assert em.payoff(take(), util, [{"t": 30.0, "killer": 1, "victim": 5}], DEF) == 0
    assert em.payoff(take(), util, [{"t": 13.0, "killer": None, "victim": 5}], DEF) == 0
    odd = [cast_with({"how": "blind", "t0": 12.0, "t1": 14.0})]
    assert em.payoff(take(), odd, [{"t": 13.0, "killer": 1, "victim": 5}], DEF) == 0


def toy_model():
    obs = [(5, 4, False, 10.0, None, True), (5, 4, False, 10.0, None, False), (5, 4, False, 30.0, None, True),
           (5, 3, False, 30.0, None, True), (4, 3, True, 40.0, 35.0, True), (4, 3, True, 40.0, 35.0, False),
           (3, 3, True, 50.0, 35.0, False)]
    return util_model.fit(obs)


def alive(t):
    return (5, 4) if t < 20 else (4, 3)


def run_outcome(model, t_plant=None, tk=None, offset=0.0):
    kills = [{"t": 12.0, "killer": 1, "victim": 5}, {"t": 15.0, "killer": 6, "victim": 2},
             {"t": 40.0, "killer": 1, "victim": 7}]
    return em.outcome(tk or take(), "A", "attack", kills, alive, model, offset, t_plant, attackers={0, 1, 2, 3, 4})


def test_outcome_basic():
    out = run_outcome(toy_model())
    assert out["planted"] is True and out["won"] is True
    assert out["kills"] == 1 and out["deaths"] == 1
    assert out["state"] == "5v4" and out["a"] == 5 and out["d"] == 4
    assert 0 <= out["p_start"] <= 1 and 0 <= out["p_end"] <= 1
    assert out["dp"] == out["p_end"] - out["p_start"]


def test_outcome_without_model():
    out = run_outcome(None)
    assert all(out[k] is None for k in ("p_start", "p_take", "p_end", "dp"))
    assert out["state"] == "5v4"


def test_outcome_plant_ends_take():
    model = toy_model()
    tk = take(10.0, 30.0)
    tk["end_reason"] = "plant"
    out = run_outcome(model, t_plant=30.0, tk=tk, offset=1.0)
    a, d = alive(10.0)
    assert out["p_start"] == util_model.p_side(model, "attack", a, d, False, 3.0, None)
    assert out["p_take"] == util_model.p_side(model, "attack", a, d, False, 11.0, None)
    a, d = alive(30.0)
    assert out["p_end"] == util_model.p_side(model, "attack", a, d, True, 31.0, 31.0)


def test_load_model(tmp_path):
    path = tmp_path / "win_model.json"
    assert em.load_model(path) is None
    path.write_text(json.dumps({"version": util_model.VERSION + 1, "n": 1, "cells": {}}), encoding="utf-8")
    assert em.load_model(path) is None
    good = toy_model()
    path.write_text(json.dumps(good), encoding="utf-8")
    assert em.load_model(path) == good
