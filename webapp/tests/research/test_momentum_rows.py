"""Offline contracts for the momentum research rows, events and windows (toy data, no database)."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import momentum_rows as mr

T1 = [1, 2, 3, 4, 5]
T2 = [6, 7, 8, 9, 10]


def stats_for(loadout=3900):
    return {mp: (0, 0, 0, loadout, 0) for mp in T1 + T2}


def impact_for():
    return {mp: (1.0, 0.5) for mp in T1 + T2}


def rnd(n, winner="A", kills=(), outcome=None, **kw):
    data = dict(
        round_id=1000 + n, round_number=n,
        outcome=outcome or f"Team {winner} Elimination Win",
        planted=False, plant_time=None, exploded=False, defused=False, defuse_time=None,
        kill_events=list(kills), stats=stats_for(), impact=impact_for(),
    )
    data.update(kw)
    return mr.RoundData(**data)


def match(rounds, **kw):
    t1 = sum(1 for r in rounds if r.outcome.startswith("Team A"))
    data = dict(
        match_id=9_000_001, map_name="Toymap",
        played_at=datetime(2026, 1, 2, 3, 4, tzinfo=timezone(timedelta(hours=-8))),
        team1_rounds_won=t1, team2_rounds_won=len(rounds) - t1,
        team1_mps=list(T1), team2_mps=list(T2),
        player_id={mp: 100 + mp for mp in T1 + T2},
        agent={mp: "Jett" for mp in T1 + T2},
        is_friend={101: True},
        rounds=rounds,
    )
    data.update(kw)
    return mr.MatchData(**data)


def toy(n=10, winners=None):
    winners = winners or "A" * n
    return match([rnd(i + 1, winners[i]) for i in range(n)])


def prs(m):
    rows, excl = mr.build_player_rounds(m)
    return rows, excl


def row_of(rows, mp, n):
    return next(r for r in rows if r.match_player_id == mp and r.round_number == n)


def kill(i, killer, victim, t):
    return (i, killer, victim, t)


# ---------------------------------------------------------------- side, half, score, loadouts

def test_side_and_half():
    rows, _ = prs(toy(26))
    want = {1: ("attack", 1), 12: ("attack", 1), 13: ("defense", 2), 24: ("defense", 2),
            25: ("attack", 3), 26: ("defense", 3)}
    for n, (side, half) in want.items():
        r = row_of(rows, 1, n)
        assert (r.side, r.half) == (side, half), n
        o = row_of(rows, 6, n)
        assert o.side == ("defense" if side == "attack" else "attack")


def test_score_before_round():
    rows, _ = prs(toy(5, "AABAB"))
    r = row_of(rows, 1, 4)
    assert (r.score_for, r.score_against) == (2, 1)
    o = row_of(rows, 6, 4)
    assert (o.score_for, o.score_against) == (1, 2)
    first = row_of(rows, 1, 1)
    assert (first.score_for, first.score_against) == (0, 0)


def test_loadouts_and_fields():
    m = toy(2)
    m.rounds[0].stats[1] = (2, 1, 0, 4500, 100)
    m.rounds[0].stats[2] = (0, 0, 0, 1000, 0)
    rows, _ = prs(m)
    r = row_of(rows, 1, 1)
    assert r.loadout == 4500
    assert r.team_loadout == 4500 + 1000 + 3 * 3900
    assert r.enemy_loadout == 5 * 3900
    assert r.econ_tier == "FULL_BUY"
    assert (r.kills, r.deaths) == (2, 1)
    assert (r.impact, r.death_impact) == (1.0, 0.5)
    assert r.player_id == 101 and r.is_friend is True
    assert row_of(rows, 6, 1).is_friend is False
    assert row_of(rows, 2, 1).econ_tier == "ECO"
    assert row_of(rows, 6, 1).team == 2 and r.team == 1


def test_missing_stats_drops_that_player_round():
    m = toy(2)
    del m.rounds[0].stats[3]
    rows, excl = prs(m)
    assert not any(r.match_player_id == 3 and r.round_number == 1 for r in rows)
    assert row_of(rows, 3, 2)
    assert row_of(rows, 4, 1)
    assert excl["missing_stats"] == 1


def test_surrender_and_equal_time_excluded_by_reason():
    r1 = rnd(1, outcome="Team A Surrendered Win")
    r2 = rnd(2, kills=[kill(1, 1, 6, 10.0), kill(2, 2, 7, 10.0)])
    r3 = rnd(3)
    rows, excl = prs(match([r1, r2, r3]))
    assert {r.round_number for r in rows} == {3}
    assert excl["surrendered"] == 1
    assert excl["equal_time_ambiguity"] == 1


# ---------------------------------------------------------------- duels

def test_duels_opening_kill_and_post_plant():
    m = toy(3)
    m.rounds[0].kill_events = [kill(1, 1, 6, 10.0)]
    m.rounds[1].planted = True
    m.rounds[1].plant_time = 30.0
    m.rounds[1].kill_events = [kill(2, 1, 6, 20.0), kill(3, 2, 7, 35.0)]
    rows, _ = prs(m)
    k = row_of(rows, 1, 1).duels
    assert k == [(1, 5, 5, "attack", False)]
    assert row_of(rows, 6, 1).duels == [(0, 5, 5, "defense", False)]
    assert row_of(rows, 3, 1).duels == []
    assert row_of(rows, 2, 2).duels == [(1, 5, 4, "attack", True)]
    assert row_of(rows, 1, 2).duels == [(1, 5, 5, "attack", False)]
    assert row_of(rows, 7, 2).duels == [(0, 4, 5, "defense", True)]


def test_post_plant_flag_exact():
    m = toy(1)
    m.rounds[0].planted = True
    m.rounds[0].plant_time = 30.0
    m.rounds[0].kill_events = [kill(1, 1, 6, 20.0), kill(2, 2, 7, 35.0)]
    rows, _ = prs(m)
    assert row_of(rows, 1, 1).duels[0][4] is False
    assert row_of(rows, 2, 1).duels == [(1, 5, 4, "attack", True)]
    assert row_of(rows, 7, 1).duels == [(0, 4, 5, "defense", True)]


# ---------------------------------------------------------------- events

def event_sets(kills):
    m = toy(1)
    m.rounds[0].kill_events = kills
    rows, _ = prs(m)
    return mr.events(rows, m)


def test_multikill_three_kills():
    ev = event_sets([kill(1, 1, 6, 10.0), kill(2, 1, 7, 25.0), kill(3, 1, 8, 40.0)])
    assert (1, 1) in ev["multikill"] and (1, 1) in ev["multikill_3k"]
    assert (1, 1) not in ev["multikill_quick"]


def test_quick_double():
    ev = event_sets([kill(1, 1, 6, 10.0), kill(2, 1, 7, 11.9)])
    assert (1, 1) in ev["multikill"] and (1, 1) in ev["multikill_quick"]
    assert (1, 1) not in ev["multikill_3k"]


def test_slow_double_is_none():
    ev = event_sets([kill(1, 1, 6, 10.0), kill(2, 1, 7, 12.1)])
    assert not ev["multikill"] and not ev["multikill_quick"] and not ev["multikill_3k"]


def test_exactly_two_seconds_is_quick():
    ev = event_sets([kill(1, 1, 6, 10.0), kill(2, 1, 7, 12.0)])
    assert (1, 1) in ev["multikill_quick"]


def test_team_kill_does_not_count():
    ev = event_sets([kill(1, 1, 2, 10.0), kill(2, 1, 6, 20.0), kill(3, 1, 7, 30.0)])
    assert not ev["multikill"]


def test_three_kills_with_quick_pair_is_3k_not_quick():
    ev = event_sets([kill(1, 1, 6, 10.0), kill(2, 1, 7, 11.0), kill(3, 1, 8, 40.0)])
    assert (1, 1) in ev["multikill"] and (1, 1) in ev["multikill_3k"]
    assert (1, 1) not in ev["multikill_quick"]


def test_first_kill_ties_by_id_and_environment():
    ev = event_sets([kill(5, 2, 7, 10.0), kill(4, 1, 6, 12.0)])
    assert ev["first_kill"] == {(2, 1)}
    ev = event_sets([kill(1, None, 6, 5.0), kill(2, 3, 7, 12.0)])
    assert ev["first_kill"] == {(3, 1)}
    ev = event_sets([])
    assert ev["first_kill"] == set()


def test_events_skip_surrendered_rounds():
    m = toy(2)
    m.rounds[0].kill_events = [kill(1, 1, 6, 10.0)]
    m.rounds[0].outcome = "Team A Surrendered Win"
    rows, _ = prs(m)
    assert mr.events(rows, m)["first_kill"] == set()


# ---------------------------------------------------------------- windows

def by_mp(m):
    rows, _ = prs(m)
    return mr.group_by_match_player(rows)


def rounds_of(rows):
    return sorted(r.round_number for r in rows)


def test_windows_k2():
    rb = by_mp(toy(10))
    res = mr.windows({(1, 5)}, rb, 2)
    window, comp = res
    assert rounds_of(window[1]) == [6, 7]
    assert rounds_of(comp[1]) == [1, 2, 3, 4, 8, 9, 10]


def test_windows_cross_halftime():
    rb = by_mp(toy(16))
    window, _ = mr.windows({(1, 12)}, rb, 2)
    assert rounds_of(window[1]) == [13, 14]


def test_window_at_last_round_drops_player_match():
    rb = by_mp(toy(10))
    res = mr.windows({(1, 10)}, rb, 2)
    window, comp = res
    assert 1 not in window and 1 not in comp
    assert res.dropped["no_window"] == 1


def test_overlapping_windows():
    rb = by_mp(toy(10))
    window, comp = mr.windows({(1, 5), (1, 6)}, rb, 2)
    assert rounds_of(window[1]) == [7, 8]
    assert rounds_of(comp[1]) == [1, 2, 3, 4, 9, 10]
    assert all(r.round_number not in (5, 6) for r in window[1] + comp[1])


def test_no_comparison_drops():
    rb = by_mp(toy(3))
    res = mr.windows({(1, 1)}, rb, 2)
    assert 1 not in res[0]
    assert res.dropped["no_comparison"] == 1


def test_placebo():
    rb = by_mp(toy(10))
    window, comp = mr.windows({(1, 5)}, rb, 2, placebo=True)
    assert rounds_of(window[1]) == [3, 4]
    assert 5 not in rounds_of(comp[1])
    res = mr.windows({(1, 1)}, rb, 2, placebo=True)
    assert 1 not in res[0]
    assert res.dropped["no_window"] == 1


def test_placebo_skips_event_rounds():
    rb = by_mp(toy(10))
    window, _ = mr.windows({(1, 5), (1, 4)}, rb, 2, placebo=True)
    assert rounds_of(window[1]) == [2, 3]


def test_clean_placebo_leaves_out_rounds_in_any_events_forward_window():
    """F4 / D12: events at 3 and 6, K=2. The declared placebo is [1, 2, 4, 5]; 4 and 5 are the round-3 event's
    outcome rounds, so the clean placebo keeps only [1, 2]. The comparison set is the same."""
    rb = by_mp(toy(10))
    events = {(1, 3), (1, 6)}
    declared, comp = mr.windows(events, rb, 2, placebo=True)
    clean, clean_comp = mr.windows(events, rb, 2, placebo=True, clean=True)
    assert rounds_of(declared[1]) == [1, 2, 4, 5]
    assert rounds_of(clean[1]) == [1, 2]
    assert rounds_of(clean_comp[1]) == rounds_of(comp[1]) == [1, 2, 9, 10]


def test_clean_flag_changes_nothing_without_placebo_and_by_default():
    rb = by_mp(toy(10))
    events = {(1, 3), (1, 6)}
    plain = mr.windows(events, rb, 2)
    same = mr.windows(events, rb, 2, clean=True)
    assert rounds_of(plain[0][1]) == rounds_of(same[0][1]) == [4, 5, 7, 8]
    assert rounds_of(plain[1][1]) == rounds_of(same[1][1])


def test_clean_placebo_drops_a_player_match_with_no_clean_round_left():
    rb = by_mp(toy(10))
    # the unknown event at round 1 leaves rounds 1-3 out of both sets: nothing is left of the clean placebo [1, 2]
    res = mr.windows({(1, 3), (1, 6)}, rb, 2, placebo=True, clean=True, unknown={(1, 1)})
    assert 1 not in res[0] and res.dropped["no_window"] == 1


# ---------------------------------------------------------------- rounds the replay engine rejects

def revive_four_kills(killer=1):
    """Four enemy kills by `killer`, then enemy 6 dies a second time (a revive): the engine rejects the round."""
    return [kill(1, killer, 6, 10.0), kill(2, killer, 7, 20.0), kill(3, killer, 8, 30.0),
            kill(4, killer, 9, 40.0), kill(5, 2, 6, 50.0)]


def test_multikill_in_a_rejected_round_is_an_event_and_its_window_is_outcomes():
    m = toy(10)
    m.rounds[4].kill_events = revive_four_kills()
    rows, excl = prs(m)
    assert excl["ambiguous_lifecycle"] == 1
    assert not any(r.round_number == 5 for r in rows)
    ev = mr.events(rows, m)
    assert (1, 5) in ev["multikill"] and (1, 5) in ev["multikill_3k"]
    window, comp = mr.windows(ev["multikill"], mr.group_by_match_player(rows), 2)
    assert rounds_of(window[1]) == [6, 7]
    assert rounds_of(comp[1]) == [1, 2, 3, 4, 8, 9, 10]  # 6 and 7 are not comparisons


def test_event_player_without_stats_in_the_event_round_still_has_the_event():
    m = toy(10)
    m.rounds[4].kill_events = [kill(1, 1, 6, 10.0), kill(2, 1, 7, 20.0), kill(3, 1, 8, 30.0)]
    del m.rounds[4].stats[1]
    rows, excl = prs(m)
    assert excl["missing_stats"] == 1
    ev = mr.events(rows, m)
    assert (1, 5) in ev["multikill_3k"]
    window, comp = mr.windows(ev["multikill"], mr.group_by_match_player(rows), 1)
    assert rounds_of(window[1]) == [6]
    assert 6 not in rounds_of(comp[1]) and 5 not in rounds_of(comp[1])


def test_first_kill_tie_between_players_is_unknown_not_an_event():
    m = toy(10)
    m.rounds[2].kill_events = [kill(1, 1, 6, 10.0), kill(2, 2, 7, 10.0)]
    rows, excl = prs(m)
    assert excl["equal_time_ambiguity"] == 1
    ev = mr.events(rows, m)
    assert not any(n == 3 for _, n in ev["first_kill"])
    unk = mr.unknown_events(m)
    assert unk["first_kill"] == {(1, 3), (2, 3)}


def test_first_kill_same_killer_tied_kills_is_known():
    m = toy(10)
    m.rounds[2].kill_events = [kill(1, 1, 6, 10.0), kill(2, 1, 7, 10.0)]
    rows, _ = prs(m)
    ev = mr.events(rows, m)
    assert (1, 3) in ev["first_kill"]
    assert (1, 3) in ev["multikill_quick"]  # a quick double needs only the player's own kill times
    assert (1, 3) not in mr.unknown_events(m)["first_kill"]


def test_quick_double_is_known_when_other_players_kills_tie():
    m = toy(10)
    m.rounds[2].kill_events = [kill(1, 1, 6, 10.0), kill(2, 2, 7, 10.0), kill(3, 1, 8, 11.5)]
    rows, _ = prs(m)
    ev = mr.events(rows, m)
    assert (1, 3) in ev["multikill_quick"] and (2, 3) not in ev["multikill"]
    assert (1, 3) not in mr.unknown_events(m)["multikill_quick"]
    assert mr.unknown_events(m)["multikill_quick"] == set()


def test_windows_leave_an_unknown_events_rounds_out_of_both_sets():
    rb = by_mp(toy(10))
    window, comp = mr.windows({(1, 1)}, rb, 2, unknown={(1, 3)})
    assert rounds_of(window[1]) == [2]
    assert rounds_of(comp[1]) == [6, 7, 8, 9, 10]  # rounds 3, 4, 5 could hold an event's window
    pw, pc = mr.windows({(1, 8)}, rb, 2, placebo=True, unknown={(1, 6)})
    assert 1 not in pw  # placebo rounds 6, 7 lie in the unknown event's window: none left


def test_unknown_events_empty_for_clean_matches_and_surrendered_rounds():
    m = toy(4)
    m.rounds[1].kill_events = [kill(1, 1, 6, 10.0), kill(2, 2, 7, 10.0)]
    m.rounds[1].outcome = "Team A Surrendered Win"
    unk = mr.unknown_events(m)
    assert all(not v for v in unk.values())
    assert not any(n == 2 for found in mr.events(prs(m)[0], m).values() for _, n in found)


def test_pistol_event_in_a_rejected_round_is_kept():
    m = toy(6)
    m.rounds[0].kill_events = revive_four_kills()
    rows, excl = prs(m)
    assert excl["ambiguous_lifecycle"] == 1
    ev = mr.after_round_events(rows, m)
    assert {(mp, 1) for mp in T1} <= ev["pistol_won"]
    assert {(mp, 1) for mp in T2} <= ev["pistol_lost"]
    window, comp = mr.windows(ev["pistol_won"], mr.group_by_match_player(rows), 1)
    assert rounds_of(window[1]) == [2]
    assert rounds_of(comp[1]) == [3, 4, 5, 6]


def test_pistol_with_unknown_winner_is_unknown():
    m = toy(6)
    m.rounds[0].outcome = "Unknown"
    unk = mr.unknown_events(m)
    assert unk["pistol_won"] == unk["pistol_lost"] == {(mp, 1) for mp in T1 + T2}


def test_clutch_in_a_rejected_round_is_unknown_for_everyone():
    m = toy(6)
    m.rounds[2].kill_events = revive_four_kills()
    rows, _ = prs(m)
    assert not any(n == 3 for _, n in mr.after_round_events(rows, m)["clutch_won"])
    assert mr.unknown_events(m)["clutch_won"] == {(mp, 3) for mp in T1 + T2}
    clean = toy(6)
    assert mr.unknown_events(clean)["clutch_won"] == set()


# ---------------------------------------------------------------- no future data (R2)

def test_no_future_data():
    a = toy(10)
    b = toy(10)
    for mp in T1 + T2:
        b.rounds[7].stats[mp] = (5, 5, 5, 9999, 9999)
        b.rounds[7].impact[mp] = (99.0, 99.0)
    b.rounds[7].kill_events = [kill(1, 1, 6, 10.0), kill(2, 1, 7, 20.0)]
    ra, _ = prs(a)
    rb_, _ = prs(b)
    early_a = sorted((r for r in ra if r.round_number <= 7), key=lambda r: (r.match_player_id, r.round_number))
    early_b = sorted((r for r in rb_ if r.round_number <= 7), key=lambda r: (r.match_player_id, r.round_number))
    assert len(early_a) == len(early_b) == 70
    for x, y in zip(early_a, early_b):
        assert x == y


# ---------------------------------------------------------------- serialisation and catalog

def test_round_trip_json():
    import json
    m = toy(3)
    m.rounds[0].kill_events = [kill(1, 1, 6, 10.0), kill(2, None, 7, 12.5)]
    d = json.loads(json.dumps(m.to_dict()))
    back = mr.MatchData.from_dict(d)
    assert back == m
    assert back.played_at.utcoffset() == timedelta(hours=-8)
    n = toy(1)
    n.played_at = None
    assert mr.MatchData.from_dict(json.loads(json.dumps(n.to_dict()))) == n


def test_quick_constant():
    assert mr.QUICK_DOUBLE_S == 2.0


def test_catalog_covers_new_files():
    import test_catalog as tc
    files = tc.all_files()
    assert "tests/research/test_momentum_rows.py" in files or any(f.endswith("test_momentum_rows.py") for f in files)
    assert tc.check(tc.load_catalog(), files) == []
