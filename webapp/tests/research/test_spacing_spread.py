"""Offline toy contracts for scripts/spacing_measures.py: team spread and pair spacing."""

from pathlib import Path
import sys

import pytest

WEBAPP = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WEBAPP / "scripts"))
import spacing_measures as sm

from app.control import engine
from tests.replays.control_toys import blob, door_hall, open_hall, toy_geometry

# RoomsCorridor: two 10 x 10-cell rooms, (96,96)-(176,176) and (336,96)-(416,176) px, joined by a corridor one cell
# wide and 20 cells long, (176,128)-(336,136) px.
ROOM_A = (96, 96, 176, 176)
ROOM_B = (336, 96, 416, 176)
CORRIDOR = (176, 128, 336, 136)


def rooms_corridor():
    return toy_geometry("RoomsCorridor", [ROOM_A, ROOM_B, CORRIDOR])


def still(side, x, y, yaw=0):
    return (side, [(0.0, x, y, yaw)])


def make(players, geo, *, deaths=None, t_end=30.0, sides=None):
    data = blob(players, t_end=t_end, deaths=deaths or {})
    link = engine.ControlLink(sides=sides or {})
    return engine.RoundInputs(data, geo, link), data


def cells(rnd, slots):
    return {s: sm.snap_walkable(rnd.geo, sm.cell_at(rnd, rnd.geo, s, 1.0))[0] for s in slots}


def line_round(**kw):
    # mid-cell x, 9 cells (10.08 m) apart in a line
    players = {0: still("A", 100, 204), 1: still("A", 172, 204), 2: still("A", 244, 204)}
    return make(players, open_hall(), **kw)


def test_constants():
    assert sm.SPREAD_STEP_S == 2.0
    assert sm.GROUP_M == 15.0


def test_line_of_three_is_one_chained_group():
    rnd, _ = line_round()
    paths = sm.Paths(rnd.geo)
    rows = sm.spread(rnd, paths, 0.0, 6.0)
    assert [r["t"] for r in rows] == [0.0, 2.0, 4.0, 6.0]
    c = cells(rnd, [0, 1, 2])
    d01 = float(paths.metres(c[0])[c[1]])
    d12 = float(paths.metres(c[1])[c[2]])
    d02 = float(paths.metres(c[0])[c[2]])
    assert d01 == pytest.approx(9 * rnd.geo.cell_m, abs=1e-3)
    assert d02 > sm.GROUP_M                       # the ends alone are not within 15 m
    for r in rows:
        assert r["team"] == "A" and r["alive"] == 3
        assert r["largest_group"] == 3
        assert r["mean_pair_m"] == pytest.approx((d01 + d12 + d02) / 3, abs=1e-3)
        assert r["unreachable_pairs"] == 0


def test_far_apart_players_are_separate_groups():
    players = {0: still("A", 100, 204), 1: still("A", 100 + 8 * 20, 204), 2: still("A", 100 + 8 * 40, 204)}
    rnd, _ = make(players, open_hall())
    row = sm.spread(rnd, sm.Paths(rnd.geo), 0.0, 0.0)[0]
    assert row["largest_group"] == 1


def test_side_comes_from_the_link_or_is_none():
    rnd, _ = line_round(sides={0: "attack", 1: "attack", 2: "attack"})
    assert sm.spread(rnd, sm.Paths(rnd.geo), 0.0, 0.0)[0]["side"] == "attack"
    rnd, _ = line_round()
    assert sm.spread(rnd, sm.Paths(rnd.geo), 0.0, 0.0)[0]["side"] is None


def test_two_teams_get_their_own_rows():
    players = {0: still("A", 100, 204), 1: still("A", 108, 204), 5: still("B", 300, 120), 6: still("B", 308, 120)}
    rnd, _ = make(players, open_hall(), sides={0: "attack", 5: "defense"})
    rows = sm.spread(rnd, sm.Paths(rnd.geo), 0.0, 0.0)
    assert {(r["team"], r["side"]) for r in rows} == {("A", "attack"), ("B", "defense")}


def test_rooms_joined_by_a_corridor_make_two_groups_of_two():
    geo = rooms_corridor()
    players = {0: still("A", 100, 132), 1: still("A", 100, 108), 2: still("A", 404, 132), 3: still("A", 404, 108)}
    rnd, _ = make(players, geo)
    paths = sm.Paths(geo)
    row = sm.spread(rnd, paths, 0.0, 0.0)[0]
    assert row["largest_group"] == 2
    assert row["alive"] == 4 and row["unreachable_pairs"] == 0
    c = cells(rnd, [0, 2])
    across = float(paths.metres(c[0])[c[2]])
    assert across > 20 * geo.cell_m
    pair = sm.pair_spacing(rnd, paths, 0.0, 0.0)
    assert pair[(0, 2)] == [pytest.approx(across, abs=1e-3)]
    assert pair[(0, 1)][0] < sm.GROUP_M


def test_a_death_drops_the_player_and_a_lone_survivor_gives_no_row():
    players = {0: still("A", 100, 204), 1: still("A", 172, 204), 2: still("A", 244, 204)}
    rnd, _ = make(players, open_hall(), deaths={2: 5.0})
    rows = sm.spread(rnd, sm.Paths(rnd.geo), 0.0, 8.0)
    assert [(r["t"], r["alive"]) for r in rows] == [(0.0, 3), (2.0, 3), (4.0, 3), (6.0, 2), (8.0, 2)]
    rnd, _ = make(players, open_hall(), deaths={1: 5.0, 2: 5.0})
    rows = sm.spread(rnd, sm.Paths(rnd.geo), 0.0, 8.0)
    assert [r["t"] for r in rows] == [0.0, 2.0, 4.0]
    pairs = sm.pair_spacing(rnd, sm.Paths(rnd.geo), 0.0, 8.0)
    assert len(pairs[(1, 2)]) == 3 and len(pairs[(0, 1)]) == 3 and (0, 2) in pairs


def test_a_team_with_one_alive_from_the_start_gives_nothing():
    players = {0: still("A", 100, 204), 5: still("B", 300, 120), 6: still("B", 308, 120)}
    rnd, _ = make(players, open_hall())
    rows = sm.spread(rnd, sm.Paths(rnd.geo), 0.0, 4.0)
    assert {r["team"] for r in rows} == {"B"}


def test_sampling_grid():
    rnd, _ = line_round()
    paths = sm.Paths(rnd.geo)
    assert [r["t"] for r in sm.spread(rnd, paths, 0.0, 7.9)] == [0.0, 2.0, 4.0, 6.0]
    assert [r["t"] for r in sm.spread(rnd, paths, 1.0, 7.0)] == [1.0, 3.0, 5.0, 7.0]
    assert sm.spread(rnd, paths, 5.0, 4.0) == []
    assert sm.pair_spacing(rnd, paths, 5.0, 4.0) == {}


def test_pair_spacing_on_the_line():
    rnd, _ = line_round()
    paths = sm.Paths(rnd.geo)
    pairs = sm.pair_spacing(rnd, paths, 0.0, 4.0)
    assert sorted(pairs) == [(0, 1), (0, 2), (1, 2)]
    nine = 9 * rnd.geo.cell_m
    assert pairs[(0, 1)] == [pytest.approx(nine, abs=1e-3)] * 3
    assert pairs[(1, 2)] == [pytest.approx(nine, abs=1e-3)] * 3
    assert pairs[(0, 2)] == [pytest.approx(2 * nine, abs=1e-3)] * 3


def test_pair_across_a_wall_uses_the_path_not_the_flat_distance():
    geo = door_hall()
    players = {0: still("A", 180, 100), 1: still("A", 236, 100)}
    rnd, _ = make(players, geo)
    paths = sm.Paths(geo)
    got = sm.pair_spacing(rnd, paths, 0.0, 0.0)[(0, 1)][0]
    c = cells(rnd, [0, 1])
    assert got == pytest.approx(float(paths.metres(c[0])[c[1]]), abs=1e-3)
    flat = 56 * geo.m_per_px
    assert got > 3 * flat


def test_unreachable_pairs_are_skipped_and_counted():
    from tests.replays.control_toys import two_rooms
    geo = two_rooms()
    players = {0: still("A", 120, 120), 1: still("A", 132, 132), 2: still("A", 340, 120)}
    rnd, _ = make(players, geo)
    paths = sm.Paths(geo)
    row = sm.spread(rnd, paths, 0.0, 0.0)[0]
    assert row["unreachable_pairs"] == 2 and row["alive"] == 3
    assert row["mean_pair_m"] == pytest.approx(sm.pair_spacing(rnd, paths, 0.0, 0.0)[(0, 1)][0], abs=1e-3)
    assert row["largest_group"] == 2
    assert (0, 2) not in sm.pair_spacing(rnd, paths, 0.0, 0.0)


def test_a_missing_position_leaves_the_player_out_of_that_sample():
    players = {0: still("A", 100, 204), 1: still("A", 172, 204), 2: still("A", 244, 204)}
    rnd, data = make(players, open_hall())
    data["tracks"]["2"][0]["t0"] = 25.0
    rnd = engine.RoundInputs(data, rnd.geo, engine.ControlLink())
    row = sm.spread(rnd, sm.Paths(rnd.geo), 0.0, 0.0)[0]
    assert row["alive"] == 2 and row["largest_group"] == 2
    assert (0, 2) not in sm.pair_spacing(rnd, sm.Paths(rnd.geo), 0.0, 0.0)
