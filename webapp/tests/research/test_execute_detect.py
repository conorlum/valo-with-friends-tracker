"""Pure take detection (scripts/execute_detect.py): synthetic grids and tracks only."""

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import execute_detect as ed
from app.replays.choke_assets import Choke

UPU = 10000 / 1024 / 10      # uv_per_unit that makes one 1024-grid cell exactly 0.1 m
MPC = (10000 / 1024) / UPU / 100


def uv(px, py):
    """(u, v) of the centre of 1024-grid cell (px, py)."""
    return (px + .5) / 1024 * 10000, (py + .5) / 1024 * 10000


def grid(blobs, x0=80, y0=80, w=400, h=400):
    zone = np.zeros((h, w), dtype=np.uint8)
    for bx0, by0, bx1, by1 in blobs:
        zone[by0 - y0:by1 - y0, bx0 - x0:bx1 - x0] = 1
    return (x0, y0, w, h, zone.tobytes(), zone.tobytes())


def callout(name, px, py):
    u, v = uv(px, py)
    return {"name": name, "super": name.split()[0], "u": u, "v": v}


A_BLOB = (100, 100, 140, 140)
B_BLOB = (300, 200, 340, 240)
CALLOUTS = [callout("A Site", 120, 120), callout("B Site", 320, 220), callout("A Main", 120, 300)]


@pytest.fixture
def regions():
    return ed.site_regions(grid([A_BLOB, B_BLOB, (200, 400, 205, 404)]), CALLOUTS, MPC)


def test_regions_and_margin(regions):
    assert regions.sites == {"A", "B"}
    assert regions.site_at(*uv(120, 120)) == "A"
    assert regions.site_at(*uv(159, 120)) == "A"     # 2 m beyond the edge cell (139)
    assert regions.site_at(*uv(179, 120)) is None    # 4 m beyond
    assert regions.site_at(*uv(320, 220)) == "B"
    assert regions.site_at(*uv(202, 402)) is None    # the 20-cell blob is ignored
    assert regions.site_at(*uv(5000 // 10, 5000 // 10)) is None


def test_region_outside_stored_box_and_grid():
    g = grid([(100, 81, 140, 120)])                   # one px from the box's top edge
    r = ed.site_regions(g, [callout("A Site", 120, 100)], MPC)
    assert r.site_at(*uv(120, 81 - 25)) == "A"        # 2.5 m above, outside the stored box
    assert r.site_at(*uv(120, 0)) is None             # far outside the padded grid
    assert r.site_at(-5.0, -5.0) is None


def test_zone_less_part_labelled_by_nearest_callout():
    g = grid([(100, 100, 140, 140)])
    r = ed.site_regions(g, [callout("B Site", 125, 125), callout("A Site", 400, 400)], MPC)
    assert r.sites == {"B"}


def test_cell128():
    assert ed.cell128(0, 0) == 0
    assert ed.cell128(10000, 10000) == 127 * 128 + 127
    assert ed.cell128(5000, 2500) == 32 * 128 + 64


def test_entrances_and_bad_site():
    chokes = [Choke(1, "x", [5, 6], site="A"), Choke(2, "y", [9], site="B"),
              Choke(3, "z", [11], site="A", deleted=True), Choke(4, "w", [12])]
    assert ed.entrances(chokes, {"A", "B"}) == {"A": {1: {5, 6}}, "B": {2: {9}}}
    with pytest.raises(ValueError, match="7"):
        ed.entrances([Choke(7, "q", [1], site="D")], {"A", "B"})


def alive_always(t):
    return True


def entrance_for(*cell_sets):
    return {"A": {i + 1: set(c) for i, c in enumerate(cell_sets)}}


def trk(*pts):
    return [(t, *uv(px, py)) for t, px, py in pts]


def cell_of(px, py):
    return ed.cell128(*uv(px, py))


def test_entry_on_entrance_at_arrival_sample(regions):
    ent = {"A": {5: {cell_of(139, 120)}}}
    track = trk((0, 20, 20), (1, 139, 120))
    e = ed.entries(track, alive_always, 100, regions, ent)
    assert e["A"] == {"t": 1, "arrival": 1, "via": 5}


def test_entry_via_recent_entrance(regions):
    ent = {"A": {5: {cell_of(250, 120)}}}
    track = trk((0, 20, 20), (8.5, 250, 120), (10, 120, 120))
    e = ed.entries(track, alive_always, 100, regions, ent)
    assert e["A"] == {"t": 8.5, "arrival": 10, "via": 5}


def test_entry_last_sample_on_entrance_and_too_old(regions):
    ent = {"A": {5: {cell_of(250, 120)}}}
    track = trk(*[(float(t), 250, 120) for t in range(0, 11)] + [(11.0, 120, 120)])
    assert ed.entries(track, alive_always, 100, regions, ent)["A"]["t"] == 10.0
    old = trk((0, 250, 120), (7, 20, 20), (7.5, 120, 120))
    e = ed.entries(old, alive_always, 100, regions, ent)["A"]
    assert e == {"t": 7.5, "arrival": 7.5, "via": "zone"}
    # exactly the look-back limit still counts
    edge = trk((0, 250, 120), (6, 120, 120))
    assert ed.entries(edge, alive_always, 100, regions, ent)["A"]["via"] == 5


def test_entries_ignore_dead_and_after_decided(regions):
    ent = {"A": {5: {cell_of(250, 120)}}}
    track = trk((0, 250, 120), (3, 120, 120), (6, 120, 120))
    e = ed.entries(track, lambda t: t >= 5, 100, regions, ent)
    assert e["A"]["arrival"] == 6 and e["A"]["via"] == "zone"
    assert ed.entries(track, alive_always, 2, regions, ent) == {}
    assert ed.entries(track, lambda t: False, 100, regions, ent) == {}


def test_boundary_jitter_one_entry(regions):
    track = trk((0, 159, 120), (1, 161, 120), (2, 159, 120), (3, 161, 120), (4, 120, 120))
    e = ed.entries(track, alive_always, 100, regions, {})
    assert list(e) == ["A"] and e["A"]["arrival"] == 0


def ent(t, via="zone"):
    return {"t": t, "arrival": t, "via": via}


def test_takes_start_and_entrants():
    by = {1: {"A": ent(10, 3)}, 2: {"A": ent(14, 4)}, 3: {"A": ent(30)}}
    (take,) = ed.takes(by, None, None, {}, 100)
    assert take["site"] == "A" and take["start"] == 10
    assert [(x["slot"], x["t"], x["via"]) for x in take["entrants"]] == [(1, 10, 3), (2, 14, 4)]
    assert take["end"] == 100 and take["end_reason"] == "decided"


def test_takes_none_cases():
    assert ed.takes({1: {"A": ent(10)}, 2: {"A": ent(19)}}, None, None, {}, 100) == []
    assert ed.takes({1: {"A": ent(10)}}, None, None, {}, 100) == []


def test_take_late_pair_after_lone_entry():
    by = {1: {"A": ent(10)}, 2: {"A": ent(30)}, 3: {"A": ent(33)}}
    (take,) = ed.takes(by, None, None, {}, 100)
    assert take["start"] == 30 and len(take["entrants"]) == 2


def test_no_take_when_the_site_was_planted_before_the_run_began():
    by = {1: {"A": ent(5)}, 2: {"A": ent(15)}, 3: {"A": ent(16)}}
    assert ed.takes(by, 9, "A", {}, 100) == []
    assert ed.takes(by, 15, "A", {}, 100) == []                      # planted as the run began: not a take either
    miss = ed.misses("A", ed.takes(by, 9, "A", {}, 100), by)
    assert miss["site"] == "A" and set(miss["entries"]) == {1, 2, 3}
    (before,) = ed.takes(by, 17, "A", {}, 100)                       # entries up to the plant stay in the take
    assert before["start"] == 15 and (before["end"], before["end_reason"]) == (17, "plant")
    assert [e["slot"] for e in before["entrants"]] == [2, 3]
    other = {1: {"A": ent(5), "B": ent(20)}, 2: {"A": ent(15), "B": ent(21)}, 3: {"A": ent(16)}}
    assert ed.takes(other, 9, "A", {}, 100) == []                    # planted on A at 9: a run starting after it is out


def test_run_is_cut_at_the_takes_end_the_plant():
    # one attacker in at 10, plants at 12, a teammate in at 16: one entrant by the end, so not a take (a miss)
    by = {1: {"A": ent(10)}, 2: {"A": ent(16)}}
    assert ed.takes(by, 12, "A", {}, 100) == []
    assert ed.misses("A", [], by)["site"] == "A"
    # three entrants, the third after the plant: two entrants, and a split that only the late one made is gone
    by = {1: {"A": ent(10, 1)}, 2: {"A": ent(11, 1)}, 3: {"A": ent(16, 2)}}
    (take,) = ed.takes(by, 12, "A", {}, 100)
    assert [e["slot"] for e in take["entrants"]] == [1, 2] and take["end"] == 12
    assert ed.classify(take, [])["split"] is False and ed.classify(take, [])["split_gap"] is None
    assert em_spread(take) == {"first_to_second": 1.0, "first_to_third": None}
    # an entry at exactly the end counts
    by = {1: {"A": ent(10)}, 2: {"A": ent(12)}}
    (take,) = ed.takes(by, 12, "A", {}, 100)
    assert len(take["entrants"]) == 2


def em_spread(take):
    import execute_measures as em
    return em.spread(take)


def test_run_is_cut_at_the_wipe_and_at_the_decision():
    by = {1: {"A": ent(10)}, 2: {"A": ent(14)}, 3: {"A": ent(21)}}
    (take,) = ed.takes(by, None, None, {1: 16, 2: 17}, 100)              # 3 never dies: not wiped, run whole
    assert len(take["entrants"]) == 3
    by = {1: {"A": ent(10)}, 2: {"A": ent(14)}, 3: {"A": ent(21)}}
    (take,) = ed.takes(by, None, None, {1: 16, 2: 17, 3: 17.5}, 100)     # wiped at 17.5: nothing after it
    assert (take["end"], take["end_reason"]) == (17.5, "wiped") and len(take["entrants"]) == 2
    (take,) = ed.takes(by, None, None, {}, 15)                           # decided at 15
    assert take["end"] == 15 and [e["slot"] for e in take["entrants"]] == [1, 2]


def test_no_take_when_the_spike_is_down_on_the_other_site():
    by = {1: {"B": ent(20)}, 2: {"B": ent(22)}, 3: {"B": ent(23)}}
    assert ed.takes(by, 10, "A", {}, 100) == []                           # planted on A at 10, run starts at 20
    assert ed.takes(by, 20, "A", {}, 100) == []                           # planted as it began, on the other site
    (take,) = ed.takes(by, 21, "A", {}, 100)                              # planted after it began: still a take
    assert take["site"] == "B" and take["end_reason"] == "decided" and len(take["entrants"]) == 3


def test_take_end_plant_and_wiped():
    by = {1: {"A": ent(10)}, 2: {"A": ent(12)}}
    (t1,) = ed.takes(by, 25, "A", {}, 100)
    assert (t1["end"], t1["end_reason"]) == (25, "plant")
    (t2,) = ed.takes(by, 25, "B", {1: 18, 2: 20}, 100)
    assert (t2["end"], t2["end_reason"]) == (20, "wiped")
    (t3,) = ed.takes(by, None, None, {1: 18}, 100)
    assert t3["end_reason"] == "decided"
    (t4,) = ed.takes(by, 25, "A", {1: 18, 2: 20}, 100)
    assert t4["end_reason"] == "wiped"


def cast(t, area="A", side="attack", kinds=("smoke",), landed=None):
    c = {"side": side, "area": area, "kinds": list(kinds), "t": t}
    if landed is not None:
        c["signals"] = {"landed": landed}
    return c


TAKE_A = {"site": "A", "start": 30.0, "end": 60.0, "end_reason": "plant",
          "entrants": [{"slot": 1, "t": 30.0, "via": 1}, {"slot": 2, "t": 33.0, "via": 2}]}


def test_take_util_window_and_filters():
    inside = cast(0, landed=30 - 7.9)
    assert ed.take_util([inside], TAKE_A) == [inside]
    assert ed.take_util([cast(0, landed=30 - 8.1)], TAKE_A) == []
    assert len(ed.take_util([cast(0, landed=33)], TAKE_A)) == 1
    assert ed.take_util([cast(0, landed=33.1)], TAKE_A) == []
    assert ed.take_util([cast(30, side="defense")], TAKE_A) == []
    assert ed.take_util([cast(30, area="B")], TAKE_A) == []
    assert len(ed.take_util([cast(30, kinds=("status", "ult"))], TAKE_A)) == 1
    assert ed.take_util([cast(30, kinds=("teleport",))], TAKE_A) == []
    assert len(ed.take_util([cast(31)], TAKE_A)) == 1          # no signals: uses t
    assert len(ed.take_util([{"side": "attack", "area": "A", "kinds": ["smoke"], "t": 31, "signals": {}}],
                            TAKE_A)) == 1


def test_classify():
    assert ed.classify(TAKE_A, [])["dry"] is True
    k = ed.classify(TAKE_A, [cast(30)])
    assert k["dry"] is False and k["split"] is True and k["entrances"] == [1, 2]
    assert k["split_gap"] == 3.0
    take = dict(TAKE_A, entrants=[{"slot": 1, "t": 10.0, "via": 4}, {"slot": 2, "t": 14.2, "via": 9}])
    assert ed.classify(take, [])["split_gap"] == 4.2
    one = dict(TAKE_A, entrants=[{"slot": 1, "t": 10.0, "via": 4}, {"slot": 2, "t": 12.0, "via": 4}])
    k = ed.classify(one, [])
    assert k["split"] is False and k["split_gap"] is None and k["entrances"] == [4]
    z = dict(TAKE_A, entrants=[{"slot": 1, "t": 10.0, "via": 4}, {"slot": 2, "t": 12.0, "via": "zone"}])
    k = ed.classify(z, [])
    assert k["split"] is True and k["entrances"] == [4, "zone"]


def take_at(site, start):
    return {"site": site, "start": start, "end": start + 20, "end_reason": "decided",
            "entrants": [{"slot": 1, "t": start, "via": "zone"}, {"slot": 2, "t": start + 1, "via": "zone"}]}


def test_fakes():
    casts = [cast(20)]
    assert len(ed.fakes(casts, [take_at("B", 35)])) == 1
    assert ed.fakes(casts, [take_at("B", 45)]) == []
    assert ed.fakes(casts, []) == []
    assert ed.fakes(casts, [take_at("A", 25), take_at("B", 35)]) == []
    assert ed.fakes([cast(20, side="defense")], [take_at("B", 35)]) == []
    assert ed.fakes([cast(20, kinds=("heal",))], [take_at("B", 35)]) == []
    assert ed.fakes(casts, [take_at("B", 15)]) == []      # the take began before the cast


def test_misses():
    by = {1: {"B": ent(40, 2), "A": ent(10)}, 2: {"B": ent(44)}, 3: {}}
    miss = ed.misses("B", [take_at("A", 10)], by)
    assert miss["site"] == "B"
    assert miss["entries"] == {1: ent(40, 2), 2: ent(44)}
    assert ed.misses("B", [take_at("B", 40)], by) is None
    assert ed.misses(None, [], by) is None


def test_last_choke_before_includes_arrival_sample():
    cells = {cell_of(139, 120): 7, cell_of(250, 120): 9}
    track = trk((0, 250, 120), (4, 20, 20), (5, 139, 120))
    assert ed.last_choke_before(track, 5, cells) == 7
    assert ed.last_choke_before(trk((0, 250, 120), (7, 20, 20)), 7, cells) is None
    assert ed.last_choke_before(trk((0, 250, 120), (6, 20, 20)), 6, cells) == 9
    assert ed.last_choke_before(track, 5, {}) is None


def arrivals(site, counts, n):
    rows = []
    for choke, k in counts.items():
        rows += [{"map": "M", "site": site, "last_choke": choke, "gap": 1.0}] * k
    rows += [{"map": "M", "site": site, "last_choke": None, "gap": 9.0}] * (n - len(rows))
    return rows


def test_seed_threshold_and_tagged_untouched():
    chokes = {"M": [Choke(7, "a", [1]), Choke(9, "b", [2]), Choke(11, "c", [3], site="B"),
                    Choke(13, "d", [4], deleted=True)]}
    rows = arrivals("A", {7: 30, 9: 8, 11: 20, 13: 20}, 100)
    assert ed.seed_sites(rows, chokes) == {"M": {7: "A"}}
    assert chokes["M"][2].site == "B" and chokes["M"][0].site is None


def test_seed_never_retags_a_hand_choke_with_no_site():
    # the owner removed a wrong tag by hand (site None, source "hand"): seeding must leave it alone
    chokes = {"M": [Choke(7, "a", [1], source="hand"), Choke(9, "b", [2], source="auto"),
                    Choke(11, "c", [3], source="hand", site="B")]}
    rows = arrivals("A", {7: 40, 9: 40, 11: 10}, 100)
    assert ed.seed_sites(rows, chokes) == {"M": {9: "A"}}
    assert ed.seed_sites(arrivals("A", {7: 40}, 100), chokes) == {}


def test_seed_two_site_tie_goes_to_busier_site():
    chokes = {"M": [Choke(5, "a", [1])]}
    rows = arrivals("A", {5: 40}, 100) + arrivals("B", {5: 15}, 50)
    assert ed.seed_sites(rows, chokes) == {"M": {5: "A"}}
    rows = arrivals("A", {5: 20}, 100) + arrivals("B", {5: 30}, 150)
    assert ed.seed_sites(rows, chokes) == {"M": {5: "B"}}


def test_seed_denominator_counts_no_choke_arrivals():
    chokes = {"M": [Choke(5, "a", [1])]}
    assert ed.seed_sites(arrivals("A", {5: 10}, 100), chokes) == {"M": {5: "A"}}
    assert ed.seed_sites(arrivals("A", {5: 9}, 100), chokes) == {}


def test_seed_tie_uses_arrivals_through_the_choke():
    chokes = {"M": [Choke(5, "a", [1])]}
    rows = arrivals("A", {5: 60}, 500) + arrivals("B", {5: 90}, 100)
    assert ed.seed_sites(rows, chokes) == {"M": {5: "B"}}
    rows = arrivals("A", {5: 40}, 100) + arrivals("B", {5: 30}, 120)
    assert ed.seed_sites(rows, chokes) == {"M": {5: "A"}}
    rows = arrivals("A", {5: 30}, 100) + arrivals("B", {5: 30}, 120)
    assert ed.seed_sites(rows, chokes) == {"M": {5: "A"}}


def test_fakes_only_count_casts_on_sites():
    for area in ("Mid", "unknown"):
        assert ed.fakes([cast(20, area=area)], [take_at("B", 35)]) == []
    assert ed.fakes([cast(20, area="C")], [take_at("B", 35)], sites={"A", "B"}) == []
    assert len(ed.fakes([cast(20, area="C")], [take_at("B", 35)])) == 1


def test_takes_unseen_attacker_alive_is_not_wiped():
    by = {1: {"A": ent(10)}, 2: {"A": ent(12)}, 3: {}}
    (take,) = ed.takes(by, None, None, {1: 20, 2: 20}, 100)
    assert take["end_reason"] == "decided"
