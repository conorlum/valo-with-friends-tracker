"""Offline toy contracts for scripts/spacing_moves.py W4: triggers, move timing, plant classes and value inputs."""

import base64
from pathlib import Path
import sys

import numpy as np
import pytest

WEBAPP = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WEBAPP / "scripts"))
import clutch_measures as cm
import spacing_measures as sm
import spacing_moves as mv

from app.control import engine
from app.control.geometry import GRID
from app.replays import control_format as cf
from tests.moments.helpers import damage, kill, reveal
from tests.replays.control_toys import blob, toy_geometry, uv

ROOM_A = (96, 96, 176, 176)
ROOM_B = (336, 96, 416, 176)
CORRIDOR = (176, 128, 336, 136)
POS_A = (140, 132)
POS_MID = (252, 132)
POS_B = (380, 132)

SIDES = {0: "attack", 1: "attack", 5: "defense", 6: "defense", 7: "defense", 8: "defense"}
MOVE = {"from": "A", "to": "B", "via": [], "depart_t": 20.0, "arrive_t": 22.0}


def geometry():
    return toy_geometry("RoomsCorridor", [ROOM_A, ROOM_B, CORRIDOR])


def callout(name, sup, x, y):
    u, v = uv(x, y)
    return {"name": name, "super": sup, "u": u, "v": v}


CALLOUTS = {"Toy": [callout("A Site", "A", 136, 132), callout("B Site", "B", 380, 132),
                    callout("Mid", "Mid", 256, 132)]}


def regions_of(geo):
    return mv.region_map("Toy", geo, sm.Paths(geo), CALLOUTS)[0]


def stages(*parts):
    pts = []
    for i, (t, (x, y)) in enumerate(parts):
        if i:
            px, py = parts[i - 1][1]
            pts.append((t - 0.01, px, py, 0))
        pts.append((t, x, y, 0))
    return pts


def still(pos):
    return [(0, pos[0], pos[1], 0)]


def make(players=None, *, kills=(), util=(), spike=None, deaths=None, t_end=60.0, t_decided=None, sides=SIDES):
    """players = {slot: (group, points)}. Default: 0 and 1 (group A) in room A, 7 (group B) in room B."""
    geo = geometry()
    players = players or {0: ("A", still(POS_A)), 1: ("A", still(POS_A)), 7: ("B", still(POS_B))}
    data = blob(players, t_end=t_end, t_decided=t_decided, util=list(util), deaths=deaths or {})
    data["kills"] = list(kills)
    if spike is not None:
        data["player_state"] = {"spike": [{"t": spike, "s": "planted", "u": 0, "v": 0}]}   # real rows carry no slot
    link = engine.ControlLink(sides={s: v for s, v in sides.items() if s in players})
    return engine.RoundInputs(data, geo, link), data, geo


def control(*, knew=None, events=()):
    cells = [25 * GRID + x for x in range(20, 28)]
    walk = np.zeros(GRID * GRID, dtype=bool)
    walk[cells] = True
    header = {"hz": 16, "ticks": [160, 176], "cells": 8,
              "walk": base64.b64encode(np.packbits(walk).tobytes()).decode("ascii"),
              "checkpoints": [[0, 0, 0, 0]], "unknown_checkpoints": [[0, 0, 0]],
              "knew": {"A": knew or {}}, "knowledge_events": {"A": list(events)},
              "group_side": {"A": "attack", "B": "defense"}}
    return cm.ControlRound(cf.pack_data(header, {"states": b"", "coverage": b"", "control": b""}))


def run(rnd, data, geo, ctl, move=MOVE, mover=0):
    return mv.trigger(rnd, ctl, data, regions_of(geo), geo, move, mover)


def seen_run(t0, pos=POS_B):
    u, v = uv(*pos)
    return {"7": [[t0, t0 + 1.0, u, v]]}


# --- trigger ---------------------------------------------------------------------------------------------

def test_constants():
    assert mv.LOOKBACKS_S == (5.0, 10.0)
    assert mv.STAY_S == 10.0


def test_a_seen_run_three_seconds_before_is_seen_at_both_lookbacks():
    rnd, data, geo = make()
    got = run(rnd, data, geo, control(knew=seen_run(17.0)))
    for L in (5.0, 10.0):
        assert got[L]["kind"] == "seen" and got[L]["t"] == 17.0


def test_a_seen_run_seven_seconds_before_is_seen_at_ten_only():
    rnd, data, geo = make()
    got = run(rnd, data, geo, control(knew=seen_run(13.0)))
    assert got[10.0]["kind"] == "seen"
    assert got[5.0]["kind"] == "none"


def test_a_seen_run_after_departure_does_not_count():
    rnd, data, geo = make()
    got = run(rnd, data, geo, control(knew=seen_run(21.0)))
    assert got[5.0]["kind"] == "none" and got[10.0]["kind"] == "none"


def test_the_enemy_seen_in_region_b_names_region_b():
    rnd, data, geo = make()
    got = run(rnd, data, geo, control(knew=seen_run(17.0, POS_B)))
    assert got[5.0]["enemy_region"] == "B"
    got = run(rnd, data, geo, control(knew=seen_run(17.0, POS_A)))
    assert got[5.0]["enemy_region"] == "A"


def test_the_latest_event_wins_a_footsteps_two_seconds_before_beats_a_seen_run_four_before():
    rnd, data, geo = make()
    ctl = control(knew=seen_run(16.0), events=[[18.0, 7, "footsteps", "locate"]])
    got = run(rnd, data, geo, ctl)
    assert got[5.0]["kind"] == "heard" and got[5.0]["t"] == 18.0
    assert got[10.0]["kind"] == "heard"
    assert got[5.0]["enemy_region"] == "B"


@pytest.mark.parametrize("reason", ["footsteps", "gunfire", "tap", "orb"])
def test_sounds_are_heard(reason):
    rnd, data, geo = make()
    got = run(rnd, data, geo, control(events=[[18.0, 7, reason, "locate"]]))
    assert got[5.0]["kind"] == "heard"


@pytest.mark.parametrize("reason", ["damage", "kill", "reveal", "seen", "plant"])
def test_a_non_sound_knowledge_row_alone_is_not_heard(reason):
    rnd, data, geo = make()
    got = run(rnd, data, geo, control(events=[[19.0, 7, reason, "locate"]]))
    assert got[5.0]["kind"] == "none" and got[10.0]["kind"] == "none"


def test_ties_go_in_the_order_seen_heard_death_reveal_plant():
    rnd, data, geo = make(kills=[kill(18.0, 7, 1)], deaths={1: 18.0},
                          util=[reveal(18.0, 20.0, 0, 7)], spike=18.0)
    ctl = control(knew=seen_run(18.0), events=[[18.0, 7, "footsteps", "locate"]])
    assert run(rnd, data, geo, ctl)[5.0]["kind"] == "seen"
    assert run(rnd, data, geo, control(events=[[18.0, 7, "footsteps", "locate"]]))[5.0]["kind"] == "heard"
    assert run(rnd, data, geo, control())[5.0]["kind"] == "teammate_death"
    rnd2, data2, geo2 = make(util=[reveal(18.0, 20.0, 0, 7)], spike=18.0)
    assert run(rnd2, data2, geo2, control())[5.0]["kind"] == "reveal"
    rnd3, data3, geo3 = make(spike=18.0)
    assert run(rnd3, data3, geo3, control())[5.0]["kind"] == "plant"


def test_a_teammates_death_one_second_before_is_teammate_death():
    rnd, data, geo = make(kills=[kill(19.0, 7, 1)], deaths={1: 19.0})
    got = run(rnd, data, geo, control())
    assert got[5.0]["kind"] == "teammate_death" and got[5.0]["t"] == 19.0


def test_the_movers_own_death_and_an_enemys_death_are_not_teammate_deaths():
    rnd, data, geo = make(players={0: ("A", still(POS_A)), 1: ("A", still(POS_A)), 7: ("B", still(POS_B)),
                                   8: ("B", still(POS_B))},
                          kills=[kill(19.0, 0, 8)], deaths={8: 19.0})
    assert run(rnd, data, geo, control())[5.0]["kind"] == "none"


def test_a_teammates_reveal_two_seconds_before_is_a_reveal_with_the_enemys_region():
    rnd, data, geo = make(util=[reveal(18.0, 20.0, 1, 7)])
    got = run(rnd, data, geo, control())
    assert got[5.0]["kind"] == "reveal" and got[5.0]["t"] == 18.0
    assert got[5.0]["enemy_region"] == "B"


def test_an_enemys_reveal_of_the_movers_team_is_not_a_reveal_trigger():
    rnd, data, geo = make(util=[reveal(18.0, 20.0, 7, 0)])
    assert run(rnd, data, geo, control())[5.0]["kind"] == "none"


def test_a_plant_three_seconds_before_is_plant():
    rnd, data, geo = make(spike=17.0)
    got = run(rnd, data, geo, control())
    assert got[5.0]["kind"] == "plant" and got[5.0]["t"] == 17.0


def test_nothing_in_the_window_is_none_and_the_row_says_control_true():
    rnd, data, geo = make()
    got = run(rnd, data, geo, control())
    for L in (5.0, 10.0):
        assert got[L]["kind"] == "none" and got[L]["control"] is True


def test_no_control_drops_seen_and_heard_but_keeps_the_rest():
    rnd, data, geo = make(kills=[kill(19.0, 7, 1)], deaths={1: 19.0}, spike=15.0)
    got = run(rnd, data, geo, None)
    assert got[5.0]["kind"] == "teammate_death" and got[5.0]["control"] is False
    assert got[10.0]["control"] is False
    rnd, data, geo = make()
    got = run(rnd, data, geo, None)
    assert got[5.0]["kind"] == "none" and got[5.0]["control"] is False


def test_the_longer_lookback_can_find_an_older_event_the_shorter_cannot():
    rnd, data, geo = make(spike=12.0)
    got = run(rnd, data, geo, control())
    assert got[5.0]["kind"] == "none" and got[10.0]["kind"] == "plant"


# --- timing ----------------------------------------------------------------------------------------------

def timing_round(**kw):
    players = {0: ("A", stages((0, POS_A), (40, POS_B))), 1: ("A", still(POS_A)), 7: ("B", still(POS_B)),
               8: ("B", still(POS_A))}
    return make(players=players, **kw)


def test_arriving_after_the_plant():
    rnd, data, geo = timing_round()
    move = {"from": "A", "to": "B", "via": [], "depart_t": 41.0, "arrive_t": 43.0}
    got = mv.timing(rnd, data, regions_of(geo), geo, move, 38.0, 40.0)
    assert got["plant_class"] == "after_plant" and got["arrive_vs_plant"] == 3.0
    assert got["trigger_to_depart"] == 3.0 and got["depart_to_arrive"] == 2.0


def test_arriving_before_the_plant():
    rnd, data, geo = timing_round()
    move = {"from": "A", "to": "B", "via": [], "depart_t": 41.0, "arrive_t": 43.0}
    got = mv.timing(rnd, data, regions_of(geo), geo, move, None, 50.0)
    assert got["plant_class"] == "before_plant" and got["arrive_vs_plant"] == -7.0
    assert got["trigger_to_depart"] is None


def test_no_plant():
    rnd, data, geo = timing_round()
    move = {"from": "A", "to": "B", "via": [], "depart_t": 41.0, "arrive_t": 43.0}
    got = mv.timing(rnd, data, regions_of(geo), geo, move, 38.0, None)
    assert got["plant_class"] == "no_plant" and got["arrive_vs_plant"] is None


def test_the_first_fight_in_the_destination_after_arrival():
    rnd, data, geo = timing_round(util=[damage(44.0, 8, 1), damage(48.0, 0, 7), damage(52.0, 7, 0)],
                                  kills=[kill(55.0, 0, 7)])
    move = {"from": "A", "to": "B", "via": [], "depart_t": 41.0, "arrive_t": 43.0}
    got = mv.timing(rnd, data, regions_of(geo), geo, move, 38.0, 40.0)
    assert got["first_fight_after_arrive_s"] == 5.0          # the fight at 44 is in room A: ignored


def test_a_kill_in_the_destination_counts_and_a_fight_before_arrival_does_not():
    rnd, data, geo = timing_round(util=[damage(30.0, 7, 0)], kills=[kill(46.0, 0, 7)], deaths={7: 46.0})
    move = {"from": "A", "to": "B", "via": [], "depart_t": 41.0, "arrive_t": 43.0}
    got = mv.timing(rnd, data, regions_of(geo), geo, move, None, None)
    assert got["first_fight_after_arrive_s"] == 3.0


def test_a_damage_run_already_going_at_arrival_is_a_fight_from_arrival():
    move = {"from": "A", "to": "B", "via": [], "depart_t": 41.0, "arrive_t": 43.0}
    rnd, data, geo = timing_round(util=[damage(40.0, 0, 7, t1=46.0)])
    got = mv.timing(rnd, data, regions_of(geo), geo, move, 38.0, 40.0)
    assert got["first_fight_after_arrive_s"] == 0.0
    rnd, data, geo = timing_round(util=[damage(36.0, 0, 7, t1=39.0)])           # over before the arrival
    assert mv.timing(rnd, data, regions_of(geo), geo, move, 38.0, 40.0)["first_fight_after_arrive_s"] is None


def test_no_fight_in_the_destination_is_none():
    rnd, data, geo = timing_round(util=[damage(44.0, 8, 1)])
    move = {"from": "A", "to": "B", "via": [], "depart_t": 41.0, "arrive_t": 43.0}
    assert mv.timing(rnd, data, regions_of(geo), geo, move, None, None)["first_fight_after_arrive_s"] is None


# --- stayed while the other site fell --------------------------------------------------------------------

def stay_round(t_end=60.0):
    players = {0: ("A", still(POS_A)),                                   # stays in A
               1: ("A", stages((0, POS_A), (36, POS_MID))),              # leaves A 6 s after the plant
               2: ("A", still(POS_B)),                                   # was in the planter's own region
               3: ("A", still(POS_MID)),                                 # was not in a site
               4: ("A", stages((0, POS_A), (50, POS_MID))),              # leaves after 20 s
               5: ("B", still(POS_B))}                                   # the planter
    sides = {0: "defense", 1: "defense", 2: "defense", 3: "defense", 4: "defense", 5: "attack"}
    return make(players=players, sides=sides, t_end=t_end)


def test_a_defender_who_stays_twelve_seconds_is_listed_and_one_who_leaves_after_six_is_not():
    rnd, data, geo = stay_round()
    got = mv.stayed_while_other_fell(rnd, data, regions_of(geo), geo, 30.0, 5, [0, 1, 2, 3, 4])
    assert got == [0, 4]


def test_a_planter_outside_a_site_region_lists_nobody():
    players = {0: ("A", still(POS_A)), 5: ("B", still(POS_MID))}
    rnd, data, geo = make(players=players, sides={0: "defense", 5: "attack"})
    assert mv.stayed_while_other_fell(rnd, data, regions_of(geo), geo, 30.0, 5, [0]) == []


def test_a_dead_defender_is_not_listed():
    players = {0: ("A", still(POS_A)), 1: ("A", still(POS_A)), 5: ("B", still(POS_B))}
    rnd, data, geo = make(players=players, sides={0: "defense", 1: "defense", 5: "attack"}, deaths={1: 25.0})
    assert mv.stayed_while_other_fell(rnd, data, regions_of(geo), geo, 30.0, 5, [0, 1]) == [0]


# --- state_at and value_samples --------------------------------------------------------------------------

def value_round(extra_deaths=None):
    players = {0: ("A", still(POS_A)), 1: ("A", still(POS_A)), 7: ("B", still(POS_B)), 8: ("B", still(POS_B))}
    deaths = {1: 9.0, **(extra_deaths or {})}
    sides = {0: "attack", 1: "attack", 7: "defense", 8: "defense"}
    return make(players=players, sides=sides, deaths=deaths, t_end=60.0, t_decided=50.0)


def test_state_at_counts_alive_by_side_and_the_plant():
    rnd, _, _ = value_round()
    assert mv.state_at(rnd, 30.0, 8.0, 50.0) == {"a": 2, "d": 2, "planted": False}
    assert mv.state_at(rnd, 30.0, 10.0, 50.0) == {"a": 1, "d": 2, "planted": False}
    assert mv.state_at(rnd, 30.0, 28.0, 50.0)["planted"] is False
    assert mv.state_at(rnd, 30.0, 30.0, 50.0)["planted"] is True
    assert mv.state_at(rnd, None, 30.0, 50.0)["planted"] is False
    assert mv.state_at(rnd, 30.0, 50.0, 50.0) == {"a": 1, "d": 2, "planted": True}
    assert mv.state_at(rnd, 30.0, 50.5, 50.0) == {"decided": True}


def test_state_at_counts_a_death_only_the_database_knows():
    players = {0: ("A", still(POS_A)), 7: ("B", still(POS_B)), 8: ("B", still(POS_B))}
    geo = geometry()
    data = blob(players, t_end=60.0)
    link = engine.ControlLink(sides={0: "attack", 7: "defense", 8: "defense"}, db_deaths=((8, 12.0),))
    rnd = engine.RoundInputs(data, geo, link)
    assert mv.state_at(rnd, None, 11.0, 60.0)["d"] == 2
    assert mv.state_at(rnd, None, 13.0, 60.0)["d"] == 1


def test_value_samples_rows_every_two_seconds_per_team():
    rnd, _, _ = value_round()
    rows = mv.value_samples(rnd, 30.0, {}, {"A": "attack", "B": "defense"}, 0.0, 50.0)
    assert len(rows) == 26 * 2
    assert sorted({r["t"] for r in rows}) == [2.0 * k for k in range(26)]
    by = {(r["t"], r["team"]): r for r in rows}
    assert by[(0.0, "A")]["side"] == "attack" and by[(0.0, "B")]["side"] == "defense"
    assert by[(8.0, "A")]["now"]["a"] == 2 and by[(10.0, "A")]["now"]["a"] == 1
    assert by[(28.0, "A")]["now"]["planted"] is False and by[(30.0, "A")]["now"]["planted"] is True
    assert by[(6.0, "A")]["later"] == mv.state_at(rnd, 30.0, 21.0, 50.0)
    assert by[(6.0, "A")]["later"]["a"] == 1
    assert by[(40.0, "A")]["later"] == {"decided": True}
    assert by[(34.0, "A")]["later"] != {"decided": True}      # 49 is not past 50
    assert all(r["t_plant"] == 30.0 and r["starts"] == {} for r in rows)


def test_value_samples_starts_and_move_states():
    rnd, _, _ = value_round()
    move = {"from": "A", "to": "B", "via": [], "depart_t": 20.0, "arrive_t": 22.0}
    rows = mv.value_samples(rnd, 30.0, {"A": [move]}, {"A": "attack", "B": "defense"}, 0.0, 50.0)
    for r in rows:
        assert r["starts"] == ({"A>B": [20.0]} if r["team"] == "A" else {})
    assert move["state_depart"] == mv.state_at(rnd, 30.0, 20.0, 50.0)
    assert move["state_later"] == mv.state_at(rnd, 30.0, 35.0, 50.0)


def test_a_move_state_is_read_at_its_own_time_not_the_nearest_sample():
    rnd, _, _ = value_round(extra_deaths={8: 20.4})
    move = {"from": "A", "to": "B", "via": [], "depart_t": 20.5, "arrive_t": 23.0}
    mv.value_samples(rnd, 30.0, {"A": [move]}, {"A": "attack", "B": "defense"}, 0.0, 50.0)
    assert move["state_depart"]["d"] == 1                       # the 2 s sample at 20 still has two defenders
    assert mv.state_at(rnd, 30.0, 20.0, 50.0)["d"] == 2
    assert move["state_later"] == mv.state_at(rnd, 30.0, 35.5, 50.0)


def test_two_kinds_of_move_are_listed_apart_and_a_move_past_the_decision_has_a_decided_later():
    rnd, _, _ = value_round()
    m1 = {"from": "A", "to": "B", "via": [], "depart_t": 20.0, "arrive_t": 22.0}
    m2 = {"from": "A", "to": "Mid", "via": [], "depart_t": 38.0, "arrive_t": 40.0}
    m3 = {"from": "A", "to": "B", "via": [], "depart_t": 42.0, "arrive_t": 44.0}
    rows = mv.value_samples(rnd, None, {"A": [m1, m2, m3]}, {"A": "attack", "B": "defense"}, 0.0, 50.0)
    starts = next(r for r in rows if r["team"] == "A")["starts"]
    assert starts == {"A>B": [20.0, 42.0], "A>Mid": [38.0]}
    assert m2["state_later"] == {"decided": True}
    assert m1["state_later"] != {"decided": True}
