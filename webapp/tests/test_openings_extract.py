"""Opener extraction: the pure, per-round functions in app.openings.extract."""
from app.coach import areas
from app.openings import extract as ex
from app.replays import control_format as cf
from app.replays import format as fmt

HZ = 16


def region_of(u, v, z):
    if u < 1000:
        return "Attacker Side"
    if u < 3000:
        return "A"
    if u < 5000:
        return "B"
    return "Mid"


def seg(t0, t1, u, v=500):
    n = int(round((t1 - t0) * HZ))
    return fmt.encode_segment(t0, [u] * n, [v] * n, [0] * n)


def blob_with(tracks=None, **extra):
    blob = {"hz": HZ, "players": [{"slot": 0, "agent": "X", "side": "A"}, {"slot": 1, "agent": "Y", "side": "B"},
                                  {"slot": 2, "agent": "Z", "side": "A"}],
            "tracks": {str(k): v for k, v in (tracks or {}).items()}, "alive": {}, "kills": [], "util": []}
    blob.update(extra)
    return blob


def opener_of(segments):
    blob = blob_with({0: segments})
    return ex.opener(ex.positions(blob, 0), region_of)


def test_opener_after_spawn():
    assert opener_of([seg(0, 3, 100), seg(3, 10, 2000)]) == ("A", 3.0)


def test_before_barrier_drop_ignored():
    assert opener_of([seg(-2, 0, 4000), seg(0.5, 6, 2000)])[0] == "A"


def test_flicker_dropped():
    assert opener_of([seg(0, 2, 100), seg(2, 2.5, 2000), seg(2.5, 7.5, 6000)])[0] == "Mid"


def test_sub_second_runs_dropped_before_choosing():
    segs = [seg(0, 0.5, 2000), seg(0.5, 1.5, 100), seg(1.5, 2.25, 2000), seg(2.25, 3.5, 100), seg(3.5, 5.5, 4000)]
    assert opener_of(segs)[0] == "B"


def test_never_leaves_spawn_and_empty_and_late():
    assert opener_of([seg(0, 40, 100)]) == ("Spawn", None)
    assert ex.opener([], region_of) == (None, None)
    assert opener_of([seg(0, 41, 100), seg(41, 45, 2000)]) == ("Spawn", None)


def test_none_region_breaks_no_run():
    def lookup(u, v, z):
        return None if u == 7000 else region_of(u, v, z)
    samples = [(0.0, 2000, 0, None), (0.25, 2000, 0, None), (0.5, 7000, 0, None), (0.75, 2000, 0, None),
               (1.0, 2000, 0, None)]
    assert ex.opener(samples, lookup) == ("A", 0.0)


def test_own_contact():
    def b(**kw):
        return blob_with(**kw)
    dmg = {"k": "damage", "by": 1, "target": 0, "t": 7.2}
    assert ex.own_contact(b(util=[dmg]), 0) == (7.2, "damage")
    kill = {"t": 5.0, "killer": 0, "victim": 1}
    assert ex.own_contact(b(util=[{**dmg, "t": 6.0}], kills=[kill]), 0) == (5.0, "kill")
    assert ex.own_contact(b(alive={"0": [[0, 12.0, "kill"]]}), 0) == (12.0, "death")
    assert ex.own_contact(b(alive={"0": [[0, 8.0, "left"]]}), 0) == (40.0, "none")
    assert ex.own_contact(b(util=[{**dmg, "by": 2, "target": 0}]), 0) == (40.0, "none")  # teammate
    assert ex.own_contact(b(util=[{**dmg, "by": 0, "target": 0}]), 0) == (40.0, "none")  # self
    assert ex.own_contact(b(util=[{**dmg, "t": 55.0}]), 0) == (40.0, "none")
    assert ex.own_contact(b(util=[{**dmg, "t": -3.0}]), 0) == (40.0, "none")


def test_first_duel():
    both = blob_with(kills=[{"t": 20, "killer": 0, "victim": 1}, {"t": 30, "killer": 1, "victim": 0}])
    assert ex.first_duel(both, 0) == "kill"
    assert ex.first_duel(blob_with(kills=[{"t": 5, "killer": 1, "victim": 0}]), 0) == "death"
    assert ex.first_duel(blob_with(kills=[{"t": 5, "killer": 0, "victim": 0}]), 0) == "death"
    assert ex.first_duel(blob_with(), 0) is None


def test_util_casts():
    blob = blob_with(util=[
        {"k": "ability", "by": 0, "t": 3.0, "kind": "Smoke"},
        {"k": "flash", "by": 0, "t": 3.2},
        {"k": "ability", "by": 0, "t": 4.0, "kind": "Bomb"},
        {"k": "ability", "by": 0, "t": 9.0, "kind": "Wall"},
        {"k": "ability", "by": 1, "t": 3.0, "kind": "Smoke"},
    ])
    assert ex.util_casts(blob, 0, 8.0) == 1
    assert ex.util_casts(blob, 0, 10.0) == 2


def test_util_placed_in_the_buy_phase_is_not_util_in_the_opening():
    for row in ({"k": "ability", "kind": "Wall"}, {"k": "flash"}, {"k": "nearsight"}):
        at_zero = blob_with(util=[{**row, "by": 0, "t": 0.0}])
        just_after = blob_with(util=[{**row, "by": 0, "t": 0.1}])
        assert ex.util_casts(at_zero, 0, 10.0) == 0, row
        assert ex.util_casts(just_after, 0, 10.0) == 1, row
    mixed = blob_with(util=[{"k": "ability", "by": 0, "t": 0.0, "kind": "Wall"},
                            {"k": "ability", "by": 0, "t": 0.0, "kind": "Cable"},
                            {"k": "ability", "by": 0, "t": 5.0, "kind": "Smoke"}])
    assert ex.util_casts(mixed, 0, 10.0) == 1
    assert ex.util_casts(blob_with(util=[{"k": "flash", "by": 0, "t": -0.1}]), 0, 10.0) == 0


def test_contact_kind_says_whether_the_player_killed_or_was_killed():
    assert ex.own_contact(blob_with(kills=[{"t": 5.0, "killer": 0, "victim": 1}]), 0) == (5.0, "kill")
    assert ex.own_contact(blob_with(kills=[{"t": 5.0, "killer": 1, "victim": 0}]), 0) == (5.0, "death")
    assert ex.own_contact(blob_with(kills=[{"t": 5.0, "killer": 0, "victim": 0}]), 0) == (5.0, "death")
    assert ex.own_contact(blob_with(kills=[{"t": 5.0, "killer": 1, "victim": 2}]), 0) == (40.0, "none")
    # the earlier of a kill and a death still wins
    both = blob_with(kills=[{"t": 9.0, "killer": 0, "victim": 1}, {"t": 4.0, "killer": 1, "victim": 0}])
    assert ex.own_contact(both, 0) == (4.0, "death")


def test_control_margin():
    r0 = cf.encode_totals([[(0, 160)], [], [], [], [], [], [], []])
    r1 = cf.encode_totals([[], [], [], [(1, 80)], [], [], [], []])
    summary = {"cells": 2, "group_side": {"A": "attack", "B": "defend"},
               "sections": [{"key": "r0", "seconds": 10.0, "totals": r0}, {"key": "r1", "seconds": 10.0, "totals": r1}]}
    assert ex.control_margin(summary, "A") == 0.125
    assert ex.control_margin(summary, "B") == -0.125
    summary["sections"] = summary["sections"][:1]
    assert ex.control_margin(summary, "A") is None


def test_region_lookup(monkeypatch):
    table = {"Ascent": [{"name": "Tree", "super": "Mid", "u": 100, "v": 100},
                        {"name": "Hall", "super": "A", "u": 9000, "v": 9000}]}
    monkeypatch.setattr(areas, "area_at", lambda *a, **k: None)
    look = ex.region_lookup("Ascent_99_1", "Ascent", {}, table)
    assert look(150, 150, None) == "Mid"
    assert look(8900, 9000, 5) == "A"
    assert ex.region_lookup("Nowhere", "Nowhere", {}, table)(1, 1, None) is None


def test_region_lookup_prefers_asset_key_and_memoises(monkeypatch):
    table = {"Ascent": [{"name": "T", "super": "Mid", "u": 0, "v": 0}],
             "Ascent_13_1": [{"name": "H", "super": "B", "u": 0, "v": 0}]}
    calls = []

    def fake(key, u, v, z, table=None, **kw):
        calls.append(key)
        return {"super": "P"}
    monkeypatch.setattr(areas, "area_at", fake)
    look = ex.region_lookup("Ascent_13_1", "Ascent", {"Ascent_13_1": object()}, table)
    assert look(10, 10, 55) == "P" and look(11, 11, 52) == "P"
    assert calls == ["Ascent_13_1"]


def _recording_area_at(monkeypatch, result=None):
    calls = []

    def fake(key, u, v, z, table=None, **kw):
        calls.append((key, kw.get("painted_table")))
        return result
    monkeypatch.setattr(areas, "area_at", fake)
    return calls


def test_a_later_layouts_own_paint_is_used(monkeypatch):
    calls = _recording_area_at(monkeypatch, {"super": "P"})
    painted = {"Ascent": object(), "Ascent_13_1": object()}
    table = {"Ascent": [{"name": "T", "super": "Mid", "u": 0, "v": 0}],
             "Ascent_13_1": [{"name": "H", "super": "B", "u": 0, "v": 0}]}
    assert ex.region_lookup("Ascent_13_1", "Ascent", painted, table)(1, 1, None) == "P"
    assert [k for k, _ in calls] == ["Ascent_13_1"]


def test_paint_and_callouts_fall_back_separately(monkeypatch):
    painted_base = {"Ascent": object()}
    table_later = {"Ascent": [{"name": "T", "super": "Mid", "u": 0, "v": 0}],
                   "Ascent_13_1": [{"name": "H", "super": "B", "u": 0, "v": 0}]}
    # a later layout with callouts but no paint of its own: the base paint, the later layout's callouts
    calls = _recording_area_at(monkeypatch, None)
    assert ex.region_lookup("Ascent_13_1", "Ascent", painted_base, table_later)(1, 1, None) == "B"
    assert [k for k, _ in calls] == ["Ascent"]
    # a later layout with paint but no callouts of its own: its paint, the base callouts
    calls = _recording_area_at(monkeypatch, None)
    painted_later = {"Ascent_13_1": object()}
    table_base = {"Ascent": [{"name": "T", "super": "Mid", "u": 0, "v": 0}]}
    assert ex.region_lookup("Ascent_13_1", "Ascent", painted_later, table_base)(1, 1, None) == "Mid"
    assert [k for k, _ in calls] == ["Ascent_13_1"]
    # the base layout itself
    calls = _recording_area_at(monkeypatch, None)
    assert ex.region_lookup("Ascent", "Ascent", painted_base, table_base)(1, 1, None) == "Mid"
    assert [k for k, _ in calls] == ["Ascent"]


UPU = 0.5  # uv per unit: 1 m = 100 * UPU = 50 uv


def spawn_blob(slot_tracks):
    return blob_with(slot_tracks)


def spawn_opener(blob, slot=0):
    return ex.round_openers(blob, region_of, uv_per_unit=UPU)[slot]["opener"], \
        ex.round_openers(blob, region_of, uv_per_unit=UPU)[slot]["entered_at"]


def test_revision_and_radius():
    assert ex.OPENER_REVISION == 2
    assert ex.SPAWN_RADIUS_M == 5.0


def test_start_points():
    blob = blob_with({0: [seg(0, 3, 4000)], 1: [seg(-2, 3, 4300)], 2: []})
    pts = ex.start_points(blob)
    assert pts["A"] == [(4000, 500)]
    assert pts["B"] == [(4300, 500)]


def test_own_start_area_is_spawn_even_in_a_nearby_region():
    blob = blob_with({0: [seg(0, 3, 4000), seg(3, 10, 2000)]})
    assert ex.round_openers(blob, region_of)[0]["opener"] == "B"  # no uv_per_unit: today's behaviour
    assert spawn_opener(blob) == ("A", 3.0)


def test_a_teammates_start_area_is_spawn_too():
    blob = blob_with({0: [seg(0, 1, 4000), seg(1, 4, 4290), seg(4, 10, 2000)], 2: [seg(0, 10, 4300)]})
    assert spawn_opener(blob) == ("A", 4.0)
    alone = blob_with({0: [seg(0, 1, 4000), seg(1, 4, 4290), seg(4, 10, 2000)]})
    assert spawn_opener(alone) == ("B", 1.0)


def test_an_enemy_start_point_is_not_spawn():
    blob = blob_with({0: [seg(0, 1, 100), seg(1, 4, 4290), seg(4, 10, 2000)], 1: [seg(0, 10, 4300)]})
    assert spawn_opener(blob) == ("B", 1.0)


def test_metres_conversion():
    near = blob_with({0: [seg(0, 1, 4000), seg(1, 3, 4245), seg(3, 10, 2000)]})  # 245 uv = 4.9 m
    far = blob_with({0: [seg(0, 1, 4000), seg(1, 3, 4255), seg(3, 10, 2000)]})  # 255 uv = 5.1 m
    assert spawn_opener(near) == ("A", 3.0)
    assert spawn_opener(far) == ("B", 1.0)


def test_opener_in_spawn_behaves_like_a_super():
    samples = [(0.0, 10, 0, None), (0.25, 10, 0, None), (0.5, 10, 0, None), (0.75, 10, 0, None),
               (1.0, 3000, 0, None), (1.25, 3000, 0, None), (1.5, 3000, 0, None), (1.75, 3000, 0, None)]
    assert ex.opener(samples, lambda u, v, z: "A" if u == 10 else "B", lambda u, v: u == 10) == ("B", 1.0)
    assert ex.opener(samples, lambda u, v, z: "A" if u == 10 else "B") == ("A", 0.0)


def test_round_openers():
    blob = blob_with({0: [seg(0, 3, 100), seg(3, 10, 2000)], 1: [seg(0, 10, 100)]},
                     kills=[{"t": 6.0, "killer": 0, "victim": 1}],
                     util=[{"k": "flash", "by": 0, "t": 4.0}])
    out = ex.round_openers(blob, region_of)
    assert set(out) == {0, 1, 2}
    assert out[0] == {"opener": "A", "entered_at": 3.0, "contact_t": 6.0, "contact_kind": "kill",
                      "first_duel": "kill", "util_casts": 1}
    assert out[1]["opener"] == "Spawn" and out[1]["contact_kind"] == "death"
    assert out[2]["opener"] is None
