"""Offline toy contracts for scripts/spacing_measures.py: reach, disabled, traded, classes and reasons."""

import ast
import json
import math
from pathlib import Path
import socket
import sys

import numpy as np
import pytest

WEBAPP = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WEBAPP / "scripts"))
import spacing_measures as sm

from app.control import engine
from app.control.geometry import GRID
from app.moments.constants import GUN_CLASS
from tests.moments.helpers import damage, flash, kill, round_of, status, toy_ability
from tests.replays.control_toys import door_hall, open_hall, two_rooms

W = sm.WINDOWS_S
VICTIM, MATE, KILLER, ENEMY = 0, 1, 5, 6


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected network access")
    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


def still(side, x, y, yaw=0):
    return (side, [(0.0, x, y, yaw)])


def run(players, kills, *, util=(), geo=None, weapons=None, t_decided=None):
    """(rows, rnd, blob, paths). `weapons` = {kill index: page weapon}."""
    geo = geo or open_hall()
    rnd, blob = round_of(players, kills=kills, util=util, geo=geo, t_decided=t_decided)
    page = {str(i): {"weapon": w} for i, w in (weapons or {}).items()}
    paths = sm.Paths(geo)
    return sm.deaths(rnd, blob, page, paths), rnd, blob, paths


def open_scene(mate=(160, 257, 0), killer=(352, 200, 180), extra=None):
    players = {VICTIM: still("A", 160, 200), MATE: still("A", *mate), KILLER: still("B", *killer),
               ENEMY: still("B", 380, 120)}
    players.update(extra or {})
    return players


def only(rows):
    assert len(rows) == 1
    return rows[0]


# ------------------------------------------------------------------------------------------ constants


def test_constants():
    assert sm.RUN_MPS == 5.4
    assert sm.WINDOWS_S == (1.5, 3.0, 5.0, 10.0)
    assert sm.DISABLING == {"concussed", "stunned", "pulled", "levitated", "detained"}
    assert sm.GENERIC_WEAPONS == {"Weapon", "Primary", "Unknown"}


def test_guns_cover_the_game_data_and_impact_set():
    guns_json = json.loads((WEBAPP / "app" / "replays" / "guns.json").read_text(encoding="utf-8"))
    non_ability = {v["name"] for v in guns_json["archetypes"].values() if v["category"] != "ability"}
    assert non_ability <= sm.GUNS
    assert set(GUN_CLASS) <= sm.GUNS
    assert {"Bandit", "Warden", "Melee", "Headhunter", "Blade Storm", "Overdrive", "Tour De Force"} <= sm.GUNS
    tree = ast.parse((WEBAPP / "app" / "scoring" / "impact.py").read_text(encoding="utf-8"))
    proves = next(set(ast.literal_eval(n.value.args[0])) for n in ast.walk(tree)
                  if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "_KILL_PROVES_KILLER_ALIVE"
                                                        for t in n.targets))
    assert sm.GUNS == proves | {"Warden"}


# ------------------------------------------------------------------------------------------ the metric


class Counting:
    def __init__(self, topo):
        self.topo, self.calls = topo, 0

    def spread(self, *args, **kwargs):
        self.calls += 1
        return self.topo.spread(*args, **kwargs)


def test_metres_straight_and_diagonal():
    geo = open_hall()
    start = geo.cell_of_px(120, 150)
    m = sm.Paths(geo).metres(start)
    assert m.dtype == np.float32
    assert m[start] == 0
    assert m[start + 10] == pytest.approx(10 * geo.cell_m, abs=1e-4)
    assert m[start + 10 * GRID + 10] == pytest.approx(10 * math.sqrt(2) * geo.cell_m, abs=1e-4)


def test_metres_unreachable_is_nan():
    geo = two_rooms()
    m = sm.Paths(geo).metres(geo.cell_of_px(120, 120))
    assert np.isfinite(m[geo.cell_of_px(130, 130)])
    assert np.isnan(m[geo.cell_of_px(340, 120)])


def test_metres_cache_and_eviction():
    geo = open_hall()
    paths = sm.Paths(geo, cache_size=2)
    paths.topo = counter = Counting(paths.topo)
    a, b, c = (geo.cell_of_px(x, 150) for x in (110, 130, 150))
    first = paths.metres(a)
    assert paths.metres(a) is first and counter.calls == 1
    paths.metres(b)
    paths.metres(c)                   # evicts a, the oldest
    assert counter.calls == 3 and len(paths) == 2
    paths.metres(a)
    assert counter.calls == 4
    paths.clear()
    assert len(paths) == 0


def test_snap_walkable():
    geo = door_hall()
    wall = geo.cell_of_px(208, 150)
    assert not geo.walk_n[wall]
    cell, snapped = sm.snap_walkable(geo, wall)
    assert snapped and geo.walk_n[cell]
    assert cell == geo.cell_of_px(220, 150)       # the nearest centre by flat distance
    free = geo.cell_of_px(300, 150)
    assert sm.snap_walkable(geo, free) == (free, False)


def test_cell_at_and_missing():
    rnd, _ = round_of({0: still("A", 164, 204)}, geo=open_hall())    # mid-cell: uv rounding nudges a border
    assert sm.cell_at(rnd, rnd.geo, 0, 5.0) == rnd.geo.cell_of_px(164, 204)
    rnd.tracks.pop(0)
    assert sm.cell_at(rnd, rnd.geo, 0, 5.0) is None


# ------------------------------------------------------------------------------------------ reach


def door_scene():
    return {VICTIM: still("A", 160, 108), MATE: still("A", 150, 100, 0), KILLER: still("B", 232, 100, 180)}


def test_door_hall_reach_follows_the_path_not_the_flat_distance():
    geo = door_hall()
    rows, rnd, blob, paths = run(door_scene(), [kill(10, KILLER, VICTIM)], geo=geo)
    row = only(rows)
    p = rnd.pos(KILLER, 9.95)
    sight = engine.seen_from(geo, np.array([geo.cell_of_px(p[0], p[1])]), rnd.smokes_at(10)) & geo.walk_n
    m = paths.metres(geo.cell_of_px(150, 100))
    expected = float(np.nanmin(m[sight])) / sm.RUN_MPS
    mate = row["mates"][0]
    assert mate["slot"] == MATE
    assert mate["reach_s"] == pytest.approx(expected, abs=1e-2)
    flat = math.hypot(232 - 150, 0) * geo.m_per_px / sm.RUN_MPS
    assert mate["reach_s"] >= 2 * flat
    assert 5 < mate["reach_s"] < 10
    assert row["reach_best_s"] == pytest.approx(mate["reach_s"])
    assert row["classes"] == {1.5: "untradeable", 3.0: "untradeable", 5.0: "untradeable",
                              10.0: "tradeable_not_traded"}
    assert row["could_have"][10.0] == [MATE] and row["could_have"][5.0] == []


def test_open_hall_teammate_in_sight_has_reach_zero():
    row = only(run(open_scene(), [kill(10, KILLER, VICTIM)])[0])
    assert row["mates"][0]["reach_s"] == 0
    assert row["classes"] == {w: "tradeable_not_traded" for w in W}
    assert row["could_have"] == {w: [MATE] for w in W}
    assert row["na"] is None and row["traded"] is False
    assert row["reach_best_s"] == 0 and row["nearest_slot"] == MATE
    assert row["nearest_path_m"] == pytest.approx(math.hypot(0, 57) * open_hall().m_per_px, abs=1.5)


@pytest.mark.parametrize("reason", ["concussed", "stunned", "pulled", "levitated", "detained"])
def test_disabling_statuses_block_a_trade(reason):
    util = [status(8, 12, KILLER, MATE, status=reason)]
    row = only(run(open_scene(), [kill(10, KILLER, VICTIM)], util=util)[0])
    assert row["mates"][0]["disabled"] == reason
    assert row["classes"] == {w: "untradeable" for w in W}
    assert row["disabled_in_reach"] == {w: 1 for w in W}
    assert row["could_have"] == {w: [] for w in W}


@pytest.mark.parametrize("kind, reason", [("flash", "blinded"), ("nearsight", "nearsighted")])
def test_blinds_block_a_trade(kind, reason):
    util = [flash(8, KILLER, [[MATE, 8, 3]], k=kind)]
    row = only(run(open_scene(), [kill(10, KILLER, VICTIM)], util=util)[0])
    assert row["mates"][0]["disabled"] == reason
    assert row["classes"] == {w: "untradeable" for w in W}
    assert row["disabled_in_reach"] == {w: 1 for w in W}


def test_a_slow_does_not_disable_and_an_ended_status_does_not_count():
    for util in ([status(8, 12, KILLER, MATE, status="slowed")], [status(2, 6, KILLER, MATE)]):
        row = only(run(open_scene(), [kill(10, KILLER, VICTIM)], util=util)[0])
        assert row["mates"][0]["disabled"] is None
        assert row["classes"] == {w: "tradeable_not_traded" for w in W}
        assert row["disabled_in_reach"] == {w: 0 for w in W}


def test_disabled_function_reasons_and_friendly_rows():
    rnd, blob = round_of(open_scene(), util=[status(8, 12, None, MATE, status="stunned")])
    assert sm.disabled(rnd, blob, MATE, 9.95) == "stunned"
    assert sm.disabled(rnd, blob, MATE, 12.5) is None
    assert sm.disabled(rnd, blob, VICTIM, 9.95) is None


def test_a_smoke_between_teammate_and_killer_shrinks_the_sight_cells():
    players = open_scene(mate=(170, 200, 0))
    clear = only(run(players, [kill(10, KILLER, VICTIM)])[0])
    smoke = [toy_ability("Wraith", "4_Smoke", 256, 200, KILLER, t=4, t1=14)]
    smoked = only(run(players, [kill(10, KILLER, VICTIM)], util=smoke)[0])
    assert clear["mates"][0]["reach_s"] == 0
    assert smoked["mates"][0]["reach_s"] > 0


# ------------------------------------------------------------------------------------------ traded


def test_traded_within_the_window_wins_at_every_w():
    row = run(open_scene(), [kill(10, KILLER, VICTIM, 0), kill(14, MATE, KILLER, 1)])[0][0]
    assert row["traded"] is True and row["traded_by"] == MATE and row["traded_after_s"] == 4.0
    assert row["classes"] == {w: "traded" for w in W}
    assert row["trader_reach_s"] == 0
    assert row["trader_in_reach"] == {w: True for w in W}


def test_a_late_trade_is_not_a_trade():
    row = run(open_scene(), [kill(10, KILLER, VICTIM, 0), kill(17, MATE, KILLER, 1)])[0][0]
    assert row["traded"] is False and row["traded_by"] is None and row["traded_after_s"] is None
    assert row["classes"] == {w: "tradeable_not_traded" for w in W}
    assert row["trader_reach_s"] is None and row["trader_in_reach"] == {w: None for w in W}


def test_a_trader_who_was_blinded_has_no_reach():
    util = [flash(8, KILLER, [[MATE, 8, 3]])]
    row = run(open_scene(), [kill(10, KILLER, VICTIM, 0), kill(14, MATE, KILLER, 1)], util=util)[0][0]
    assert row["classes"] == {w: "traded" for w in W}
    assert row["trader_reach_s"] is None
    assert row["trader_in_reach"] == {w: None for w in W}


# ------------------------------------------------------------------------------------------ n/a classes


def test_last_alive_is_na():
    players = {VICTIM: still("A", 160, 200), KILLER: still("B", 352, 200)}
    row = only(run(players, [kill(10, KILLER, VICTIM)])[0])
    assert row["na"] == "last_alive"
    assert row["classes"] == {w: "na" for w in W}


def test_a_util_weapon_is_na():
    row = only(run(open_scene(), [kill(10, KILLER, VICTIM)], weapons={0: "Hot Hands"})[0])
    assert row["na"] == "util_or_spike" and row["weapon"] == "Hot Hands"
    assert row["classes"] == {w: "na" for w in W}


@pytest.mark.parametrize("weapon", ["Vandal", "Melee", "Bandit", "Warden", "Headhunter", "Weapon", None])
def test_guns_and_unknown_weapons_are_classed(weapon):
    weapons = {} if weapon is None else {0: weapon}
    row = only(run(open_scene(), [kill(10, KILLER, VICTIM)], weapons=weapons)[0])
    assert row["na"] is None
    assert row["classes"] == {w: "tradeable_not_traded" for w in W}
    assert row["generic_weapon"] is (weapon == "Weapon")


def test_na_order_last_alive_then_util_then_traded():
    players = {VICTIM: still("A", 160, 200), KILLER: still("B", 352, 200)}
    row = only(run(players, [kill(10, KILLER, VICTIM)], weapons={0: "Hot Hands"})[0])
    assert row["na"] == "last_alive"
    row = run(open_scene(), [kill(10, KILLER, VICTIM, 0), kill(13, MATE, KILLER, 1)], weapons={0: "Hot Hands"})[0][0]
    assert row["na"] == "util_or_spike" and row["traded"] is True and row["traded_by"] == MATE
    assert row["classes"] == {w: "na" for w in W}


# ------------------------------------------------------------------------------------------ snapping, filters


def test_a_killer_in_a_wall_is_snapped_and_the_death_still_classed():
    players = {VICTIM: still("A", 300, 200), MATE: still("A", 300, 150), KILLER: still("B", 208, 150, 0)}
    row = only(run(players, [kill(10, KILLER, VICTIM)], geo=door_hall())[0])
    assert row["killer_snapped"] is True
    assert row["classes"][10.0] == "tradeable_not_traded"
    assert "killer_cell_snapped" in row["coverage"]


def test_kills_after_t_decided_and_self_kills_have_no_row():
    rows = run(open_scene(), [kill(10, KILLER, VICTIM)], t_decided=8.0)[0]
    assert rows == []
    assert run(open_scene(), [kill(10, VICTIM, VICTIM)])[0] == []


def test_a_teammate_without_a_position_is_excluded_with_a_coverage_reason():
    players = open_scene(extra={2: still("A", 200, 230, 0)})
    rnd, blob = round_of(players, kills=[kill(10, KILLER, VICTIM)], geo=open_hall())
    blob["tracks"]["1"][0]["t0"] = 25.0
    rnd = engine.RoundInputs(blob, rnd.geo, engine.ControlLink())
    row = only(sm.deaths(rnd, blob, {}, sm.Paths(rnd.geo)))
    assert [m["slot"] for m in row["mates"]] == [2]
    assert "mate_position_missing:1" in row["coverage"]
    assert row["classes"] == {w: "tradeable_not_traded" for w in W}


def without_positions(slots, kills, *, weapons=None):
    """The open scene with these slots' tracks starting too late to have a position at the death."""
    rnd, blob = round_of(open_scene(), kills=kills, geo=open_hall())
    for s in slots:
        blob["tracks"][str(s)][0]["t0"] = 25.0
    rnd = engine.RoundInputs(blob, rnd.geo, engine.ControlLink())
    page = {str(i): {"weapon": w} for i, w in (weapons or {}).items()}
    return sm.deaths(rnd, blob, page, sm.Paths(rnd.geo))


def test_a_missing_killer_position_is_its_own_na_reason_not_a_guess():
    row = only(without_positions([KILLER], [kill(10, KILLER, VICTIM)]))
    assert row["na"] == "no_position"
    assert row["classes"] == {w: "na" for w in W}
    assert "killer_position_missing" in row["coverage"]
    assert row["could_have"] == {w: [] for w in W} and row["pair"] == {w: None for w in W}


def test_every_mate_without_a_position_is_no_position_not_untradeable():
    row = only(without_positions([MATE], [kill(10, KILLER, VICTIM)]))
    assert row["na"] == "no_position" and row["mates"] == []
    assert row["classes"] == {w: "na" for w in W}
    assert "mate_position_missing:1" in row["coverage"]


def test_no_position_never_overrides_the_earlier_rules():
    # traded > the W classes: a traded death stays traded though the killer's position is missing
    traded = only(without_positions([KILLER], [kill(10, KILLER, VICTIM, 0), kill(13, MATE, KILLER, 1)])[:1])
    assert traded["na"] is None and traded["classes"] == {w: "traded" for w in W}
    # util or spike > no_position; last alive > util or spike
    util = only(without_positions([KILLER], [kill(10, KILLER, VICTIM)], weapons={0: "Hot Hands"}))
    assert util["na"] == "util_or_spike"
    util = only(without_positions([MATE], [kill(10, KILLER, VICTIM)], weapons={0: "Hot Hands"}))
    assert util["na"] == "util_or_spike"
    players = {VICTIM: still("A", 160, 200), KILLER: still("B", 352, 200)}
    rnd, blob = round_of(players, kills=[kill(10, KILLER, VICTIM)], geo=open_hall())
    blob["tracks"][str(KILLER)][0]["t0"] = 25.0
    rnd = engine.RoundInputs(blob, rnd.geo, engine.ControlLink())
    assert only(sm.deaths(rnd, blob, {}, sm.Paths(rnd.geo)))["na"] == "last_alive"


def test_a_death_with_some_mates_positioned_is_classed_from_the_positioned_ones():
    players = open_scene(extra={2: still("A", 200, 230, 0)})
    rnd, blob = round_of(players, kills=[kill(10, KILLER, VICTIM)], geo=open_hall())
    blob["tracks"]["1"][0]["t0"] = 25.0
    rnd = engine.RoundInputs(blob, rnd.geo, engine.ControlLink())
    row = only(sm.deaths(rnd, blob, {}, sm.Paths(rnd.geo)))
    assert row["na"] is None and row["classes"][10.0] != "na"


def test_unreachable_teammate_has_no_path_and_the_row_is_json_safe():
    players = {VICTIM: still("A", 120, 120), MATE: still("A", 340, 140), KILLER: still("B", 150, 150)}
    row = only(run(players, [kill(10, KILLER, VICTIM)], geo=two_rooms())[0])
    mate = row["mates"][0]
    assert mate["path_m"] is None and mate["reach_s"] is None
    assert row["nearest_slot"] is None and row["nearest_path_m"] is None and row["reach_best_s"] is None
    assert row["classes"] == {w: "untradeable" for w in W}
    assert "no_reachable_sight_cell" in row["coverage"]
    json.dumps(row, allow_nan=False)


def test_no_reachable_sight_cell_is_not_reported_when_a_mate_reaches_one():
    row = only(run(open_scene(), [kill(10, KILLER, VICTIM)])[0])
    assert "no_reachable_sight_cell" not in row["coverage"]


def test_rows_of_normal_rounds_are_json_safe():
    row = only(run(door_scene(), [kill(10, KILLER, VICTIM)], geo=door_hall())[0])
    json.dumps(row, allow_nan=False)


# ------------------------------------------------------------------------------------------ reasons and pairs


def test_reasons_facing_and_fights():
    players = open_scene(mate=(160, 257, 180), extra={
        2: still("A", 200, 230, 0), 3: still("A", 200, 170, 0), ENEMY: still("B", 380, 120)})
    util = [damage(8, 2, ENEMY), damage(8.5, 3, KILLER)]
    row = only(run(players, [kill(10, KILLER, VICTIM)], util=util)[0])
    by = {m["slot"]: m for m in row["mates"]}
    assert by[1]["facing"] is False and by[2]["facing"] is True
    assert by[2]["in_fight"] is True       # damaged a different enemy 2 s before
    assert by[1]["in_fight"] is False
    assert by[3]["in_fight"] is False      # damage to the killer himself is not another fight


def test_facing_and_in_fight_functions():
    players = open_scene(mate=(160, 257, 0))
    rnd, blob = round_of(players, util=[damage(8, MATE, KILLER), damage(5, MATE, ENEMY)])
    assert sm.facing(rnd, MATE, 10, 352, 200) is True
    assert sm.facing(rnd, MATE, 10, 20, 257) is False
    assert sm.in_fight(rnd, blob, MATE, 10, KILLER, [KILLER, ENEMY]) is False      # 5 s ago is outside [t-3, t]
    assert sm.in_fight(rnd, blob, MATE, 10, KILLER, [ENEMY]) is False
    rnd, blob = round_of(players, util=[damage(8, ENEMY, MATE)])
    assert sm.in_fight(rnd, blob, MATE, 10, KILLER, [KILLER, ENEMY]) is True
    rnd, blob = round_of(players, util=[{"k": "shot", "t": 9, "by": MATE, "gun": "Vandal", "u": 1600, "v": 2500,
                                         "u1": 3800, "v1": 1200}])
    assert sm.in_fight(rnd, blob, MATE, 10, KILLER, [KILLER, ENEMY]) is True       # aimed at the other enemy


def test_a_damage_run_overlapping_the_window_is_a_fight_whatever_its_start():
    players = open_scene()
    # the run starts before the window [7, 10] but is still going at 9
    rnd, blob = round_of(players, util=[damage(5, MATE, ENEMY, t1=9)])
    assert sm.in_fight(rnd, blob, MATE, 10, KILLER, [KILLER, ENEMY]) is True
    rnd, blob = round_of(players, util=[damage(5, ENEMY, MATE, t1=9)])
    assert sm.in_fight(rnd, blob, MATE, 10, KILLER, [KILLER, ENEMY]) is True
    # ended before the window, or starts after the death: no
    rnd, blob = round_of(players, util=[damage(2, MATE, ENEMY, t1=4)])
    assert sm.in_fight(rnd, blob, MATE, 10, KILLER, [KILLER, ENEMY]) is False
    rnd, blob = round_of(players, util=[damage(11, MATE, ENEMY, t1=13)])
    assert sm.in_fight(rnd, blob, MATE, 10, KILLER, [KILLER, ENEMY]) is False


def test_a_long_damage_run_marks_the_mate_in_a_fight_in_the_row():
    players = open_scene(extra={2: still("A", 200, 230, 0)})
    row = only(run(players, [kill(10, KILLER, VICTIM)], util=[damage(4, 2, ENEMY, t1=9)])[0])
    assert {m["slot"]: m["in_fight"] for m in row["mates"]} == {1: False, 2: True}


def test_pair_is_the_victim_and_the_nearest_teammate_by_path():
    players = {VICTIM: still("A", 104, 100), 1: still("A", 120, 100), 2: still("A", 104, 250),
               KILLER: still("B", 232, 100, 180)}
    row = only(run(players, [kill(10, KILLER, VICTIM)], geo=door_hall())[0])
    paths = {m["slot"]: m["path_m"] for m in row["mates"]}
    assert paths[1] < paths[2]
    assert row["classes"][1.5] == "untradeable" and row["classes"][3.0] == "untradeable"
    assert row["pair"][1.5] == [VICTIM, 1] and row["pair"][3.0] == [VICTIM, 1]
    assert row["nearest_slot"] == 1 and row["nearest_path_m"] == paths[1]
    assert row["pair"][10.0] == ([VICTIM, 1] if row["classes"][10.0] == "untradeable" else None)
