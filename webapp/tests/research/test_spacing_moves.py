"""Offline toy contracts for scripts/spacing_moves.py: regions, visits, kept visits, moves and sequences."""

import json
from pathlib import Path
import sys

import numpy as np
import pytest

WEBAPP = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WEBAPP / "scripts"))
import spacing_measures as sm
import spacing_moves as mv

from app.control import engine
from app.control.geometry import GRID
from tests.replays.control_toys import blob, door_hall, toy_geometry, uv

# RoomsCorridor as in test_spacing_spread.py: rooms (96,96)-(176,176) and (336,96)-(416,176) px, corridor
# (176,128)-(336,136) px, 8 px cells of 1.12 m.
ROOM_A = (96, 96, 176, 176)
ROOM_B = (336, 96, 416, 176)
CORRIDOR = (176, 128, 336, 136)

# mid-cell pixel positions
POS_A = (140, 132)
POS_MID = (252, 132)
POS_B = (380, 132)


def rooms_corridor():
    return toy_geometry("RoomsCorridor", [ROOM_A, ROOM_B, CORRIDOR])


def callout(name, sup, x, y):
    u, v = uv(x, y)
    return {"name": name, "super": sup, "u": u, "v": v}


CALLOUTS = {"Toy": [callout("A Site", "A", 136, 132), callout("B Site", "B", 380, 132),
                    callout("Mid", "Mid", 256, 132)]}


def regions_for(geo, callouts=CALLOUTS, overrides=None):
    return mv.region_map("Toy", geo, sm.Paths(geo), callouts, overrides)


def stages(*parts):
    """[(t_from, (x, y))]: the player stands at each position from its time on, jumping between them."""
    pts = []
    for i, (t, (x, y)) in enumerate(parts):
        if i:
            px, py = parts[i - 1][1]
            pts.append((t - 0.01, px, py, 0))
        pts.append((t, x, y, 0))
    return pts


def make_round(geo, parts, *, t_end=30.0, deaths=None):
    data = blob({0: ("A", stages(*parts))}, t_end=t_end, deaths=deaths or {})
    return engine.RoundInputs(data, geo, engine.ControlLink())


def run(parts, dwell, *, t_end=30.0, deaths=None, regions=None):
    geo = rooms_corridor()
    rnd = make_round(geo, parts, t_end=t_end, deaths=deaths)
    if regions is None:
        regions, _ = regions_for(geo)
    raw = mv.visits(rnd, geo, regions, 0, 0.0, t_end)
    k = mv.kept(raw, dwell)
    return raw, k, mv.moves(k, raw)


def test_constants():
    assert mv.REGION_HZ == 2
    assert mv.DWELLS_S == (2.0, 5.0, 10.0)


def test_regions_follow_the_rooms_and_the_corridor():
    geo = rooms_corridor()
    regions, snapped = regions_for(geo)
    assert regions.shape == (GRID * GRID,) and regions.dtype == object
    assert snapped == []
    for x, y, want in [(100, 100, "A"), (170, 170, "A"), (340, 100, "B"), (412, 172, "B"), (252, 132, "Mid"),
                       (260, 132, "Mid")]:
        assert regions[geo.cell_of_px(x, y)] == want
    assert regions[geo.cell_of_px(20, 20)] is None          # not walkable


def test_a_callout_across_a_wall_does_not_win_by_flat_distance():
    geo = door_hall()
    callouts = {"Toy": [callout("W", "W", 180, 100), callout("E", "E", 300, 100)]}
    regions, snapped = regions_for(geo, callouts)
    beside_east = geo.cell_of_px(220, 100)
    beside_west = geo.cell_of_px(196, 100)
    assert regions[beside_east] == "E"      # W is 5 cells away flat, but a long way round by the door
    assert regions[beside_west] == "W"
    assert snapped == []


def test_a_callout_inside_the_wall_is_snapped_and_still_wins_its_side():
    geo = door_hall()
    callouts = {"Toy": [callout("In Wall", "X", 203, 150), callout("E", "E", 300, 100)]}
    assert not geo.walk.ravel()[geo.cell_of_px(203, 150)]
    regions, snapped = regions_for(geo, callouts)
    assert snapped == ["In Wall"]
    assert regions[geo.cell_of_px(188, 150)] == "X"
    assert regions[geo.cell_of_px(230, 150)] == "E"


def test_no_callouts_gives_no_regions():
    geo = rooms_corridor()
    regions, snapped = regions_for(geo, {"Toy": []})
    assert snapped == [] and all(r is None for r in regions)


def test_cells_no_callout_reaches_are_none():
    from tests.replays.control_toys import two_rooms
    geo = two_rooms()
    callouts = {"Toy": [callout("A Site", "A", 136, 132)]}
    regions, _ = regions_for(geo, callouts)
    assert regions[geo.cell_of_px(100, 100)] == "A"
    assert regions[geo.cell_of_px(340, 120)] is None


def test_override_replaces_cells_within_the_radius():
    geo = rooms_corridor()
    x, y = 136, 132
    u, v = uv(x, y)
    regions, _ = regions_for(geo, overrides={"Toy": [{"u": u, "v": v, "r_m": 3, "super": "C"}]})
    assert regions[geo.cell_of_px(x, y)] == "C"
    assert regions[geo.cell_of_px(x + 16, y)] == "C"                         # 2 cells = 2.24 m
    assert regions[geo.cell_of_px(x + 40, y)] == "A"                         # 5 cells = 5.6 m
    centres = geo.centres[:GRID * GRID]
    flat = np.sqrt(((centres - np.array(geo.px_of_uv(u, v))) ** 2).sum(1)) * geo.m_per_px
    walk = geo.walk.ravel()
    assert all(regions[i] == "C" for i in np.flatnonzero(walk & (flat <= 3)))
    assert all(regions[i] != "C" for i in np.flatnonzero(walk & (flat > 3)))


def test_the_overrides_file_loads_and_ignores_its_comment():
    path = WEBAPP / "scripts" / "spacing_regions.json"
    assert "_comment" in json.loads(path.read_text(encoding="utf-8"))
    assert mv.load_overrides(path) == {}


def test_visits_on_a_straight_stay_and_a_walk():
    geo = rooms_corridor()
    rnd = make_round(geo, [(0, POS_A), (4, POS_MID), (8, POS_B)], t_end=12.0)
    regions, _ = regions_for(geo)
    got = mv.visits(rnd, geo, regions, 0, 0.0, 12.0)
    assert [g[0] for g in got] == ["A", "Mid", "B"]
    assert got[0][1] == 0.0 and got[1][1] == 4.0 and got[2][1] == 8.0
    assert got[0][2] == 3.5 and got[1][2] == 7.5 and got[2][2] == 12.0


def test_short_region_between_two_long_ones_is_one_move_via_it():
    parts = [(0, POS_A), (10, POS_MID), (11, POS_B)]
    raw, k, m = run(parts, 2.0, t_end=21.0)
    assert [v[0] for v in raw] == ["A", "Mid", "B"]
    assert [v[0] for v in k] == ["A", "B"]
    assert m == [{"from": "A", "to": "B", "via": ["Mid"], "depart_t": 9.5, "arrive_t": 11.0}]
    raw, k, m = run(parts, 0.5, t_end=21.0)
    assert [(x["from"], x["to"], x["via"]) for x in m] == [("A", "Mid", []), ("Mid", "B", [])]
    assert (m[0]["depart_t"], m[0]["arrive_t"]) == (9.5, 10.0)
    assert (m[1]["depart_t"], m[1]["arrive_t"]) == (10.5, 11.0)


def test_boundary_jitter_is_no_move():
    parts = [(0, POS_A)]
    t = 10.0
    for i in range(12):
        parts.append((t, POS_MID if i % 2 == 0 else POS_A))
        t += 0.5
    parts.append((t, POS_A))
    raw, k, m = run(parts, 2.0, t_end=20.0)
    assert len(raw) > 5
    assert [v[0] for v in k] == ["A"] and m == []


def test_a_short_visit_between_the_same_region_is_dropped_by_dwell():
    parts = [(0, POS_A), (10, POS_B), (13, POS_A)]
    _, k, m = run(parts, 2.0, t_end=23.0)
    assert [(x["from"], x["to"]) for x in m] == [("A", "B"), ("B", "A")]
    assert (m[0]["depart_t"], m[0]["arrive_t"]) == (9.5, 10.0)
    assert (m[1]["depart_t"], m[1]["arrive_t"]) == (12.5, 13.0)
    _, k, m = run(parts, 5.0, t_end=23.0)
    assert m == [] and len(k) == 1 and k[0][0] == "A"


def test_none_samples_inside_a_region_do_not_end_the_visit():
    geo = rooms_corridor()
    regions, _ = regions_for(geo)
    regions = regions.copy()
    regions[geo.cell_of_px(*POS_A)] = None
    rnd = make_round(geo, [(0, (148, 132)), (4, POS_A), (8, (148, 132))], t_end=12.0)
    got = mv.visits(rnd, geo, regions, 0, 0.0, 12.0)
    assert got == [("A", 0.0, 12.0)]


def test_samples_stop_at_death():
    parts = [(0, POS_A), (10, POS_B)]
    raw, k, m = run(parts, 2.0, t_end=20.0, deaths={0: 15.0})
    assert raw[-1][0] == "B" and 14.0 <= raw[-1][2] <= 15.0
    assert m == [{"from": "A", "to": "B", "via": [], "depart_t": 9.5, "arrive_t": 10.0}]
    assert all((v[1] * 2) % 1 == 0 and (v[2] * 2) % 1 == 0 for v in raw)


def test_t_end_bounds_the_samples():
    geo = rooms_corridor()
    rnd = make_round(geo, [(0, POS_A)], t_end=30.0)
    regions, _ = regions_for(geo)
    assert mv.visits(rnd, geo, regions, 0, 2.0, 5.0) == [("A", 2.0, 5.0)]


def test_sequence_names_the_kept_regions():
    k = [("Defender Side", 0.0, 3.0), ("B", 4.0, 9.0), ("A", 10.0, 20.0)]
    assert mv.sequence(k) == "Defender Side > B > A"
    assert mv.sequence([]) == ""


def test_a_short_first_visit_is_merged_forward_into_the_next_kept_visit():
    raw = [("A", 0.0, 0.0), ("B", 0.5, 10.0)]
    assert mv.kept(raw, 5.0) == [("B", 0.0, 10.0)]
    assert mv.kept(raw, 0.5) == [("A", 0.0, 0.0), ("B", 0.5, 10.0)]


def test_a_chain_of_short_first_visits_merges_into_the_first_kept_one():
    raw = [("A", 0.0, 0.5), ("Mid", 1.0, 1.5), ("B", 2.0, 10.0), ("A", 10.5, 20.0)]
    assert mv.kept(raw, 5.0) == [("B", 0.0, 10.0), ("A", 10.5, 20.0)]


def test_a_first_visit_as_long_as_the_dwell_is_kept():
    raw = [("A", 0.0, 4.5), ("B", 5.0, 10.0)]
    assert mv.kept(raw, 5.0) == [("A", 0.0, 4.5), ("B", 5.0, 10.0)]


def test_a_round_of_only_short_visits_keeps_one_the_longest_ties_the_first():
    raw = [("A", 0.0, 0.5), ("B", 1.0, 2.5), ("C", 3.0, 4.5)]          # lengths 1.0, 2.0, 2.0
    assert mv.kept(raw, 10.0) == [("B", 0.0, 4.5)]
    assert mv.kept([("A", 0.0, 1.5), ("B", 2.0, 3.5)], 10.0) == [("A", 0.0, 3.5)]
    assert mv.kept([("A", 0.0, 0.0)], 10.0) == [("A", 0.0, 0.0)]
    assert mv.kept([], 5.0) == []


def test_a_short_spawn_edge_region_is_no_move_and_not_in_the_sequence():
    parts = [(0, POS_MID), (2, POS_A), (12, POS_B)]
    for dwell in (5.0, 10.0):
        raw, k, m = run(parts, dwell, t_end=30.0)
        assert [v[0] for v in k] == ["A", "B"] and k[0][1] == 0.0
        assert [(x["from"], x["to"], x["via"]) for x in m] == [("A", "B", [])]
        assert (m[0]["depart_t"], m[0]["arrive_t"]) == (11.5, 12.0)
        assert mv.sequence(k) == "A > B"
    # at dwell 2 the 2 s region is long enough to stay
    _, k, m = run(parts, 2.0, t_end=30.0)
    assert [(x["from"], x["to"]) for x in m] == [("Mid", "A"), ("A", "B")]
