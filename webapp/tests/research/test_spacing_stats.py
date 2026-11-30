"""Offline contracts for the spacing research's analysis, value, report and CSVs (W5)."""

import csv
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import spacing_stats as ss

WS = (1.5, 3.0, 5.0, 10.0)
LABELS = {"u1": {0: "Ann", 1: "Bob", 2: "Cy", 3: "player 1"}}


def death(cls, *, side="attack", phase="pre_plant", victim=0, uuid="u1", mates=(1, 2), **changes):
    row = {
        "uuid": uuid, "round": 1, "t": 20.0, "link": f"/replays/{uuid}?round=1&t=20", "map": "Ascent", "side": side,
        "phase": phase, "victim": victim, "killer": 5, "killer_agent": "Jett", "victim_agent": "Omen",
        "weapon": "Vandal", "na": None, "traded": cls == "traded", "traded_by": 1 if cls == "traded" else None,
        "traded_after_s": 2.0 if cls == "traded" else None, "trader_reach_s": None,
        "trader_in_reach": {w: None for w in WS}, "mates": [{"slot": s, "path_m": 10.0, "reach_s": 2.0,
                                                              "disabled": None, "facing": True, "in_fight": False}
                                                             for s in mates],
        "nearest_slot": mates[0] if mates else None, "nearest_path_m": 10.0, "reach_best_s": None,
        "classes": {w: cls for w in WS}, "could_have": {w: [] for w in WS},
        "disabled_in_reach": {w: 0 for w in WS}, "pair": {w: None for w in WS}, "coverage": [],
    }
    row.update(changes)
    return row


def test_class_shares_overall_and_by_side_and_phase():
    plan = ([("traded", "attack", "pre_plant")] * 2 + [("traded", "attack", "post_plant")]
            + [("tradeable_not_traded", "attack", "pre_plant")] * 1 + [("untradeable", "attack", "pre_plant")]
            + [("traded", "defense", "pre_plant")] + [("tradeable_not_traded", "defense", "post_plant")] * 2
            + [("untradeable", "defense", "post_plant")] * 2)
    assert len(plan) == 10
    rows = [death(c, side=s, phase=p) for c, s, p in plan]
    t = ss.death_tables(rows, LABELS)
    cell = t["players"]["Ann"]["overall"][3.0]
    assert cell["n"] == 10
    assert cell["shares"] == pytest.approx({"traded": .4, "tradeable_not_traded": .3, "untradeable": .3, "na": 0})
    atk = t["players"]["Ann"]["by_side"]["attack"][3.0]
    assert atk["n"] == 5 and atk["shares"]["traded"] == pytest.approx(.6)
    post = t["players"]["Ann"]["by_phase"]["post_plant"][3.0]
    assert post["n"] == 5 and post["shares"]["untradeable"] == pytest.approx(.4)
    assert t["players"]["Ann"]["by_map"]["Ascent"][3.0]["n"] == 10


def test_class_shares_include_na():
    rows = ([death("traded")] * 4 + [death("tradeable_not_traded")] * 3 + [death("untradeable")] * 2
            + [death("na", na="last_alive")])
    cell = ss.death_tables(rows, LABELS)["players"]["Ann"]["overall"][3.0]
    assert cell["n"] == 10 and cell["n_na"] == 1 and cell["n_classified"] == 9
    assert cell["shares"] == pytest.approx({"traded": .4, "tradeable_not_traded": .3, "untradeable": .2, "na": .1})
    assert sum(cell["shares"].values()) == pytest.approx(1)


def test_strangers_are_pooled_never_named():
    t = ss.death_tables([death("traded", victim=3), death("traded", victim=0)], LABELS)
    assert "player 1" not in t["players"] and set(t["players"]) == {"Ann"}
    assert t["others"]["overall"][3.0]["n"] == 1


def test_pair_blame_counts_once_for_victim_and_nearest():
    pair = {w: [0, 1] for w in WS}
    t = ss.death_tables([death("untradeable", pair=pair)], LABELS)
    assert t["pairs"][("Ann", "Bob")]["blame"][3.0] == 1
    assert sum(p["blame"][3.0] for p in t["pairs"].values()) == 1
    assert t["pairs"][("Ann", "Cy")]["blame"][3.0] == 0


def test_teammate_could_have_counts_with_reasons_and_json_string_keys():
    mates = [{"slot": 1, "path_m": 5, "reach_s": 1, "disabled": None, "facing": True, "in_fight": True},
             {"slot": 2, "path_m": 8, "reach_s": 2, "disabled": None, "facing": False, "in_fight": False}]
    row = death("tradeable_not_traded", mates=(1, 2), could_have={w: [1, 2] for w in WS})
    row["mates"] = mates
    t = ss.death_tables([row], LABELS)
    bob = t["teammates"]["Bob"][3.0]
    assert bob["count"] == 1 and bob["reasons"] == {"in a fight": 1} and bob["left"] == {"Ann": 1}
    assert t["teammates"]["Cy"][3.0]["reasons"] == {"facing away": 1}
    stored = {str(w): v for w, v in row["classes"].items()}
    row["classes"], row["could_have"] = stored, {str(w): [1] for w in WS}
    assert ss.death_tables([row], LABELS)["players"]["Ann"]["overall"][3.0]["n"] == 1


def test_pair_spacing_median_and_tradeable_share():
    spacing = [{"uuid": "u1", "pairs": {(0, 1): [10, 20, 30], "1-2": [5]}}]
    out_of_reach = [{"slot": s, "path_m": 90.0, "reach_s": None, "disabled": None, "facing": True, "in_fight": False}
                    for s in (1, 2)]
    rows = [death("traded", trader_in_reach={w: True for w in WS}),
            death("tradeable_not_traded", could_have={w: [1] for w in WS}),
            death("untradeable")]
    rows[2]["mates"] = out_of_reach
    t = ss.death_tables(rows, LABELS, spacing)
    ab = t["pairs"][("Ann", "Bob")]
    assert ab["median_spacing_m"] == 20 and ab["n_samples"] == 3
    assert ab["tradeable_share"][3.0] == pytest.approx(2 / 3)     # traded by Bob and could have: both tradeable
    assert ab["trade_rate"][3.0] == pytest.approx(1 / 2)
    assert t["pairs"][("Bob", "Cy")]["median_spacing_m"] == 5


def mate_row(slot, reach, disabled=None, **extra):
    return {"slot": slot, "path_m": 10.0, "reach_s": reach, "disabled": disabled, "facing": True,
            "in_fight": False, **extra}


def test_a_mate_in_reach_counts_even_when_another_mate_made_the_trade():
    # Ann dies twice, Bob (1) and Cy (2) both in reach at 0 s: Cy trades the first, nobody trades the second
    mates = [mate_row(1, 0.0), mate_row(2, 0.0)]
    first = death("traded", mates=(1, 2), traded_by=2, trader_in_reach={w: True for w in WS})
    first["mates"] = mates
    second = death("tradeable_not_traded", mates=(1, 2), could_have={w: [1, 2] for w in WS})
    second["mates"] = mates
    t = ss.death_tables([first, second], LABELS)
    ab, ac = t["pairs"][("Ann", "Bob")], t["pairs"][("Ann", "Cy")]
    assert ab["n"][3.0] == 2 and ab["tradeable"][3.0] == 2 and ab["traded"][3.0] == 0
    assert ab["tradeable_share"][3.0] == 1.0 and ab["trade_rate"][3.0] == 0.0
    assert ac["tradeable"][3.0] == 2 and ac["traded"][3.0] == 1
    assert ac["tradeable_share"][3.0] == 1.0 and ac["trade_rate"][3.0] == 0.5


@pytest.mark.parametrize("mate, counts", [
    (mate_row(1, 2.0), {1.5: 0, 3.0: 1, 5.0: 1, 10.0: 1}),          # reach <= W
    (mate_row(1, None), {1.5: 0, 3.0: 0, 5.0: 0, 10.0: 0}),         # no reachable sight cell
    (mate_row(1, 0.0, disabled="blinded"), {1.5: 0, 3.0: 0, 5.0: 0, 10.0: 0}),
])
def test_the_mate_row_decides_for_every_class(mate, counts):
    for cls in ("traded", "tradeable_not_traded", "untradeable"):
        row = death(cls, mates=(1,), traded_by=2 if cls == "traded" else None)
        row["mates"] = [mate]
        row["could_have"] = {w: [] for w in WS}
        t = ss.death_tables([row], LABELS)
        assert t["pairs"][("Ann", "Bob")]["tradeable"] == counts, cls


def test_the_na_class_adds_no_pair_death():
    row = death("na", na="util_or_spike")
    row["mates"] = [mate_row(1, 0.0)]
    assert ss.death_tables([row], LABELS)["pairs"] == {}


def test_a_mate_can_have_both_reasons_and_each_counts():
    mates = [mate_row(1, 1, facing=False, in_fight=True), mate_row(2, 1, facing=True, in_fight=False),
             mate_row(3, 1, facing=False, in_fight=False)]
    row = death("tradeable_not_traded", mates=(1, 2, 3), could_have={w: [1, 2, 3] for w in WS})
    row["mates"] = mates
    labels = {"u1": {0: "Ann", 1: "Bob", 2: "Cy", 3: "Di"}}
    t = ss.death_tables([row], labels)["teammates"]
    assert t["Bob"][3.0]["reasons"] == {"in a fight": 1, "facing away": 1}
    assert t["Cy"][3.0]["reasons"] == {"no cause found": 1}
    assert t["Di"][3.0]["reasons"] == {"facing away": 1}


def test_na_weapons_and_coverage_counts():
    rows = [death("na", na="util_or_spike", weapon="Aftershock"), death("na", na="util_or_spike", weapon="Aftershock"),
            death("na", na="last_alive"),
            death("na", coverage=["killer_position_missing"], na=None)]
    t = ss.death_tables(rows, LABELS)
    assert t["na_weapons"] == {"Aftershock": 2}
    assert t["coverage"]["killer_position_missing"] == 1 and t["coverage"]["last_alive"] == 1
    assert t["coverage"]["deaths"] == 4


def spread_rows(won_mean, lost_mean, matches=10):
    out = []
    for m in range(matches):
        for rnd, won, mean in ((1, True, won_mean), (2, False, lost_mean)):
            for t in (0, 2, 4):
                out.append({"match_id": f"m{m}", "round": rnd, "team": "t1", "side": "attack", "won": won, "t": t,
                            "mean_pair_m": mean + (t - 2) + (m % 3), "largest_group": 3})
    return out


def test_spread_compare_separates_and_ties():
    c = ss.spread_compare(spread_rows(10, 30))["attack"]["mean_pair_m"]
    assert c["won"]["median"] < c["lost"]["median"] and c["ci"][1] < 0
    c = ss.spread_compare(spread_rows(20, 20))["attack"]["mean_pair_m"]
    assert c["delta"] == 0 and c["ci"][0] <= 0 <= c["ci"][1]


# --- value ---------------------------------------------------------------------------------------------------

@pytest.fixture
def toy(monkeypatch):
    calls = []

    def p_side(model, side, a, d, planted, t, t_plant):
        calls.append((side, a, d, planted, t, t_plant))
        p = 0.5 + 0.1 * (a - d)
        return p if side == "attack" else 1 - p
    monkeypatch.setattr(ss.util_model, "p_side", p_side)
    return calls


def st(a, d, planted=False):
    return {"a": a, "d": d, "planted": planted}


def mv(match, rnd=1, depart=20.0, now=(3, 3), later=(3, 3), kind=("A", "B"), side="attack", team="t1", winner="attack",
       t_plant=None, later_state=None, slot=0, **kw):
    row = {"match_id": match, "uuid": match, "round": rnd, "team": team, "side": side, "map": "Ascent", "dwell": 5.0,
           "from": kind[0], "to": kind[1], "depart_t": depart, "arrive_t": depart + 3, "slot": slot,
           "state_depart": st(*now), "state_later": later_state or st(*later), "clock_offset": 5.0,
           "t_plant": t_plant, "winner": winner}
    row.update(kw)
    return row


def sm(match, t=22.0, now=(3, 3), later=(3, 3), side="attack", team="t1", starts=None, winner="attack"):
    return {"match_id": match, "t": t, "team": team, "side": side, "now": st(*now), "later": st(*later),
            "t_plant": None, "starts": starts or {}, "clock_offset": 5.0, "winner": winner}


def test_move_delta_from_stored_states(toy):
    out = ss.move_value([mv("m1", later=(3, 2))], [sm("b")], None)
    row = out["rows"][0]
    assert row["n"] == 1 and row["mean_delta"] == pytest.approx(0.1) and row["baseline"] == pytest.approx(0)


def test_decided_later_takes_the_round_result(toy):
    won = ss.move_value([mv("m1", later_state={"decided": True}, winner="attack")], [sm("b")], None)["rows"][0]
    lost = ss.move_value([mv("m1", later_state={"decided": True}, winner="defense")], [sm("b")], None)["rows"][0]
    assert won["mean_delta"] == pytest.approx(0.5) and lost["mean_delta"] == pytest.approx(-0.5)
    by_team = ss.move_value([mv("m1", later_state={"decided": True}, winner="t1")], [sm("b")], None)["rows"][0]
    assert by_team["mean_delta"] == pytest.approx(0.5)


def test_decided_sample_later_is_the_result(toy):
    sample = sm("b", winner="defense")
    sample["later"] = {"decided": True}
    row = ss.move_value([mv("m1", later=(3, 3))], [sample], None)["rows"][0]
    assert row["baseline"] == pytest.approx(-0.5)


def test_no_baseline_is_dropped_and_counted(toy):
    out = ss.move_value([mv("m1", now=(2, 2))], [sm("b"), sm("m1")], None)
    assert out["no_baseline"] == {"attack A>B": 1}
    assert out["rows"][0]["n"] == 0
    # same match never counts, nor does another time bucket or planted state
    assert ss.move_value([mv("m1")], [sm("m1"), sm("b", t=45.0)], None)["no_baseline"] == {"attack A>B": 1}


def test_no_plant_passes_none_not_a_type_error(toy):
    ss.move_value([mv("m1", later=(3, 2))], [sm("b")], None)
    assert toy and all(call[5] is None for call in toy)
    toy.clear()
    ss.move_value([mv("m1", t_plant=30.0, now=(3, 3, ), later=(3, 2))], [sm("b")], None)
    assert any(call[5] == 35.0 for call in toy)           # plant time + clock offset


def test_team_moves_merge_within_five_seconds(toy):
    five = [mv("m1", depart=20.0 + i, slot=i, later=(3, 3 - (i % 2))) for i in range(5)]
    row = ss.move_value(five, [sm("b")], None)["rows"][0]
    assert row["n"] == 1 and row["player_moves"] == 5
    assert row["mean_delta"] == pytest.approx(sum(0.1 if i % 2 else 0 for i in range(5)) / 5)
    sixth = ss.move_value(five + [mv("m1", depart=28.0, slot=5)], [sm("b")], None)["rows"][0]
    assert sixth["n"] == 2 and sixth["player_moves"] == 6


def test_lift_is_shrunk_and_small_kinds_are_too_few(toy):
    moves = [mv(f"m{i % 10}", rnd=i // 10 + 1, later=(3, 2)) for i in range(30)]
    row = ss.move_value(moves, [sm("base")], None)["rows"][0]
    assert row["n"] == 30 and row["status"] == "ok"
    assert row["lift"] == pytest.approx(0.1 * 30 / 50)
    assert row["ci"][0] == pytest.approx(0.06) and row["ci"][1] == pytest.approx(0.06)
    few = ss.move_value([mv(f"m{i}", later=(3, 2)) for i in range(9)], [sm("base")], None)["rows"][0]
    assert few["status"] == "too few" and few["n"] == 9 and few["lift"] is None


def test_baseline_excludes_moments_where_the_team_starts_the_move(toy):
    samples = [sm("b1", starts={"A>B": [30.0]}, later=(3, 2)), sm("b2", starts={"A>C": [30.0]})]
    row = ss.move_value([mv("m1")], samples, None)["rows"][0]
    assert row["baseline"] == pytest.approx(0)            # b1 (Delta 0.1) was left out


def test_value_ignores_other_dwells(toy):
    out = ss.move_value([mv("m1", dwell=2.0)], [sm("b")], None)
    assert out["rows"] == []


# --- report and CSVs -----------------------------------------------------------------------------------------

def full_inputs():
    deaths = [death("traded"), death("tradeable_not_traded", could_have={w: [1] for w in WS}),
              death("untradeable", pair={w: [0, 1] for w in WS}, side="defense", phase="post_plant"),
              death("na", na="util_or_spike", weapon="Aftershock"), death("na", victim=3, killer_agent="Omen")]
    trig = {5.0: {"kind": "seen", "t": 17.0, "enemy_region": "B", "control": True},
            10.0: {"kind": "none", "t": None, "enemy_region": None, "control": True}}
    moves = [mv(f"m{i}", later=(3, 2), uuid="u1", link="/replays/u1?round=1&t=20", agent="Jett", trigger=trig,
                plant_class="no_plant", depart_to_arrive=3.0, arrive_vs_plant=None,
                first_fight_after_arrive_s=2.0, via=["Mid"]) for i in range(12)]
    samples = [sm("base"), sm("base2", later=(3, 2))]
    seqs = [{"uuid": "u1", "round": 1, "map": "Ascent", "side": "attack", "slot": 0, "sequence": "Attacker Side > A"}]
    return dict(deaths=deaths, labels=LABELS, spread_rows=spread_rows(10, 30), moves=moves, sequences=seqs,
                samples=samples, model={"cells": {}}, stayed=[{"uuid": "u1", "round": 1, "slots": [1]}],
                spacing=[{"uuid": "u1", "pairs": {(0, 1): [10, 12]}}])


HEADINGS = ["## Coverage", "## Sight note", "## Part A: deaths", "## Team spread", "## Part B: moves",
            "## Triggers", "## Timing and plant classes", "## Stayed while another fell", "## Value of moves",
            "## Not applicable weapons"]


def test_report_section_order_and_content(tmp_path, toy):
    text = ss.write_report(tmp_path, **full_inputs()).read_text(encoding="utf-8")
    at = [text.index(h) for h in HEADINGS]
    assert at == sorted(at) and text.index("# Spacing report") < at[0]
    assert "walls and smokes" in text and "Aftershock" in text and "Ann" in text
    assert "killer_position_missing" not in text or "killer_position_missing" in text.split("## Sight note")[0]


def rows_in(text, head, nxt):
    block = text.split(head)[1].split(nxt)[0]
    return [[c.strip() for c in line.strip("|").split("|")] for line in block.splitlines()
            if line.startswith("|") and not line.startswith("| ---")][1:]


def test_trigger_and_timing_tables_count_each_dwell_apart(tmp_path, toy):
    trig = {5.0: {"kind": "seen", "t": 17.0, "enemy_region": "B", "control": True},
            10.0: {"kind": "none", "t": None, "enemy_region": None, "control": True}}
    moves = [mv("m1", dwell=d, later=(3, 2), uuid="u1", trigger=trig, plant_class="no_plant", depart_to_arrive=3.0,
                first_fight_after_arrive_s=2.0) for d in (2.0, 5.0, 10.0)]     # one move seen at three dwells
    text = ss.write_report(tmp_path, moves=moves).read_text(encoding="utf-8")
    triggers = rows_in(text, "## Triggers", "## Timing")
    assert [r[:4] for r in triggers] == [[lb, d, kind, "1"] for lb, kind in (("5.0", "seen"), ("10.0", "none"))
                                         for d in ("2.0", "5.0", "10.0")]
    timing = rows_in(text, "## Timing and plant classes", "## Stayed")
    assert [r[:3] for r in timing] == [[d, "no_plant", "1"] for d in ("2.0", "5.0", "10.0")]


def test_coverage_lists_generic_weapons_no_position_and_unreachable_pairs(tmp_path, toy):
    deaths = [death("traded", weapon="Weapon", generic_weapon=True), death("traded", weapon="Primary", generic_weapon=True),
              death("traded", weapon="Weapon", generic_weapon=True), death("traded"),
              death("na", na="no_position", coverage=["killer_position_missing"]),
              death("untradeable", coverage=["no_reachable_sight_cell"])]
    spread = [{**r, "unreachable_pairs": 2} for r in spread_rows(10, 30, matches=1)][:3]
    spread[0]["unreachable_pairs"] = 0
    text = ss.write_report(tmp_path, deaths=deaths, labels=LABELS, spread_rows=spread).read_text(encoding="utf-8")
    cov = {r[0]: r[1] for r in rows_in(text, "## Coverage", "## Sight note")}
    assert cov["generic weapon Weapon"] == "2" and cov["generic weapon Primary"] == "1"
    assert cov["no_position"] == "1" and cov["killer_position_missing"] == "1"
    assert cov["no_reachable_sight_cell"] == "1"
    assert cov["unreachable spread pairs"] == "4"


def test_no_position_deaths_stay_in_the_class_shares():
    rows = [death("traded"), death("na", na="no_position")]
    cell = ss.death_tables(rows, LABELS)["players"]["Ann"]["overall"][3.0]
    assert cell["n"] == 2 and cell["n_na"] == 1 and cell["shares"]["na"] == 0.5
    assert ss.death_tables(rows, LABELS)["coverage"]["no_position"] == 1


def test_report_has_no_judgement_words(tmp_path, toy):
    text = ss.write_report(tmp_path, **full_inputs()).read_text(encoding="utf-8")
    assert not re.search(r"\b(should|good|bad|better|worse|avoid|mistake)\b", text, re.IGNORECASE)


def test_every_heading_appears_with_empty_inputs(tmp_path):
    text = ss.write_report(tmp_path).read_text(encoding="utf-8")
    assert all(h in text for h in HEADINGS) and "no rows" in text


def test_privacy_and_opponent_wording(tmp_path, toy):
    inputs = full_inputs()
    for d in inputs["deaths"]:
        d["killer_name"] = "RealStranger#NA1"
    out = tmp_path / "x"
    ss.write_report(out, **inputs)
    ss.write_csv(out, inputs["deaths"], inputs["moves"], inputs["labels"])
    for name in ("report.md", "deaths.csv", "moves.csv"):
        text = (out / name).read_text(encoding="utf-8")
        assert "RealStranger" not in text
    assert "the enemy Jett" in (out / "deaths.csv").read_text(encoding="utf-8")
    report = (out / "report.md").read_text(encoding="utf-8")
    assert "player 1" not in report.split("## Part B: moves")[0]


def test_output_must_be_under_temp(toy):
    with pytest.raises(ValueError):
        ss.write_report(Path.cwd() / "spacing-out-should-not-exist")
    with pytest.raises(ValueError):
        ss.write_csv(Path.cwd() / "spacing-out-should-not-exist", [], [])
    assert not (Path.cwd() / "spacing-out-should-not-exist").exists()


def test_csv_headers_and_values(tmp_path):
    inputs = full_inputs()
    dpath, mpath = ss.write_csv(tmp_path, inputs["deaths"], inputs["moves"], inputs["labels"])
    deaths_header = (["uuid", "round", "t", "link", "map", "side", "phase", "victim_label", "victim_agent", "killer",
                      "weapon", "na", "traded", "traded_by_label", "traded_after_s", "trader_reach_s"]
                     + [f"trader_in_reach_{w}" for w in WS] + [f"class_{w}" for w in WS]
                     + ["reach_best_s", "nearest_label", "nearest_path_m"]
                     + [f"disabled_in_reach_{w}" for w in WS] + [f"could_have_{w}" for w in WS])
    moves_header = (["uuid", "round", "link", "map", "side", "label", "agent", "dwell", "from", "to", "via", "depart_t",
                     "arrive_t", "trigger_5.0", "trigger_t_5.0", "enemy_region_5.0", "trigger_10.0",
                     "trigger_t_10.0", "enemy_region_10.0", "trigger_to_depart_5.0", "trigger_to_depart_10.0",
                     "depart_to_arrive", "arrive_vs_plant", "plant_class", "first_fight_after_arrive_s", "control"])
    with dpath.open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert list(rows[0]) == deaths_header and len(rows) == 5
    assert rows[1]["could_have_3.0"] == "Bob" and rows[0]["victim_label"] == "Ann" and rows[0]["killer"] == "the enemy Jett"
    assert rows[0]["traded_by_label"] == "Bob"
    with mpath.open(encoding="utf-8", newline="") as f:
        mrows = list(csv.DictReader(f))
    assert list(mrows[0]) == moves_header and len(mrows) == 12
    assert mrows[0]["trigger_5.0"] == "seen" and mrows[0]["trigger_to_depart_5.0"] == "3.0"
    assert mrows[0]["label"] == "Ann" and mrows[0]["via"] == "Mid"


def test_move_tables_counts_and_top_sequences():
    moves = [mv("m1", rnd=1, kind=("A", "B"), uuid="u1"), mv("m1", rnd=1, kind=("A", "B"), uuid="u1", slot=1),
             mv("m1", rnd=2, kind=("A", "B"), uuid="u1")]
    seqs = [{"uuid": "u1", "round": r, "map": "Ascent", "side": "attack", "slot": 0, "sequence": f"S{r % 12}"}
            for r in range(30)]
    t = ss.move_tables(moves, seqs)
    assert t["counts"] == [{"map": "Ascent", "side": "attack", "dwell": 5.0, "from": "A", "to": "B", "moves": 3,
                            "rounds": 2}]
    assert len(t["top_sequences"]["Ascent"]["attack"]) == 10
    assert len(t["per_round"]) == 30
