"""Offline contracts for the momentum research exploratory conditions (toy data, no database)."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import momentum_rows as mr

T1 = [1, 2, 3, 4, 5]
T2 = [6, 7, 8, 9, 10]
FULL = 4500
FORCE = 3900
ECO = 1000
SAVE = 0


def stats_for(loadout=FORCE):
    return {mp: (0, 0, 0, loadout, 0) for mp in T1 + T2}


def impact_for():
    return {mp: (1.0, 0.5) for mp in T1 + T2}


def rnd(n, winner="A", kills=(), **kw):
    data = dict(
        round_id=1000 + n, round_number=n, outcome=f"Team {winner} Elimination Win",
        planted=False, plant_time=None, exploded=False, defused=False, defuse_time=None,
        kill_events=list(kills), stats=stats_for(), impact=impact_for(),
    )
    data.update(kw)
    return mr.RoundData(**data)


def match(rounds, **kw):
    t1 = sum(1 for r in rounds if r.outcome.startswith("Team A"))
    data = dict(
        match_id=9_000_001, map_name="Toymap",
        played_at=datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc),
        team1_rounds_won=t1, team2_rounds_won=len(rounds) - t1,
        team1_mps=list(T1), team2_mps=list(T2),
        player_id={mp: 100 + mp for mp in T1 + T2},
        agent={mp: "Jett" for mp in T1 + T2},
        is_friend={101: True},
        rounds=rounds,
    )
    data.update(kw)
    return mr.MatchData(**data)


def toy(winners):
    return match([rnd(i + 1, w) for i, w in enumerate(winners)])


def prs(m):
    return mr.build_player_rounds(m)[0]


def kill(i, killer, victim, t):
    return (i, killer, victim, t)


def after(m):
    return mr.after_round_events(prs(m), m)


def entering(m):
    return mr.entering_states(prs(m), m)


# ---------------------------------------------------------------- previous round won

def test_previous_round_won():
    m = toy("AAABABAB")
    st = entering(m)["previous_round_won"]
    # team 1 wins round 4? rounds: 1A 2A 3A 4B 5A 6B 7A 8B -> team 1 won round 3, lost 4
    assert st[(1, 4)] is True and st[(6, 4)] is False
    assert st[(1, 5)] is False and st[(6, 5)] is True
    for mp in T1 + T2:
        assert (mp, 1) not in st
        for n in range(2, 9):
            assert (mp, n) in st
    # exactly one of outcome/comparison
    assert {st[(1, n)] for n in range(2, 9)} == {True, False}


def test_previous_round_won_team1_wins_round_4():
    m = toy("BBBAAA")
    st = entering(m)["previous_round_won"]
    assert st[(1, 5)] is True and st[(6, 5)] is False
    assert st[(1, 4)] is False and st[(6, 4)] is True


# ---------------------------------------------------------------- clutch, ace, pistol

def clutch_kills(final):
    base = [kill(1, 1, 8, 1.0), kill(2, 1, 9, 2.0), kill(3, 1, 10, 3.0),
            kill(4, 6, 2, 4.0), kill(5, 7, 3, 5.0), kill(6, 6, 4, 6.0), kill(7, 7, 5, 7.0)]
    return base + final


def test_clutch_won():
    m = match([rnd(1, "A", kills=clutch_kills([kill(8, 1, 6, 8.0), kill(9, 1, 7, 9.0)]))])
    ev = after(m)["clutch_won"]
    assert ev == {(1, 1)}


def test_clutch_lost_is_none():
    m = match([rnd(1, "B", kills=clutch_kills([kill(8, 6, 1, 8.0), kill(9, 7, 4, 9.0)]))])
    assert after(m)["clutch_won"] == set()


def test_last_alive_against_nobody_is_not_a_clutch():
    kills = [kill(i + 1, 1, 6 + i, float(i + 1)) for i in range(5)]
    kills += [kill(6 + i, None, 2 + i, float(10 + i)) for i in range(4)]
    m = match([rnd(1, "A", kills=kills)])
    assert after(m)["clutch_won"] == set()


def test_team_ace():
    m = match([rnd(1, "A", kills=[kill(i + 1, 1, 6 + i, float(i + 1)) for i in range(5)])])
    assert after(m)["team_ace"] == {(mp, 1) for mp in T1}


def test_four_and_one_is_no_ace():
    kills = [kill(i + 1, 1, 6 + i, float(i + 1)) for i in range(4)] + [kill(5, 2, 10, 5.0)]
    m = match([rnd(1, "A", kills=kills)])
    assert after(m)["team_ace"] == set()


def test_pistol_won_and_lost():
    winners = "A" + "A" * 11 + "B" + "A" * 3
    m = toy(winners)
    ev = after(m)
    assert {(mp, 1) for mp in T1} == {e for e in ev["pistol_won"] if e[0] in T1 and e[1] == 1}
    assert {(mp, 13) for mp in T1} == {e for e in ev["pistol_lost"] if e[0] in T1 and e[1] == 13}
    assert {(mp, 1) for mp in T2} <= ev["pistol_lost"]
    assert {(mp, 13) for mp in T2} <= ev["pistol_won"]
    assert {n for _, n in ev["pistol_won"] | ev["pistol_lost"]} == {1, 13}


# ---------------------------------------------------------------- streaks, comeback

def test_streaks():
    m = toy("AAAAB")
    st = entering(m)
    assert st["win_streak"][(1, 4)] is True
    assert st["loss_streak"][(6, 4)] is True
    assert st["win_streak"][(6, 4)] is False
    assert st["loss_streak"][(1, 4)] is False
    assert st["win_streak"][(1, 3)] is False
    assert st["loss_streak"][(6, 3)] is False


def test_comeback():
    m = toy("BBBBAAAA")
    st = entering(m)["comeback"]
    assert st[(1, 8)] is True and st[(6, 8)] is False
    m2 = toy("BBBAABB")
    st2 = entering(m2)["comeback"]
    assert not any(st2[(1, n)] for n in range(1, 8))


# ---------------------------------------------------------------- full buy after a save

def tiered(tiers, winners=None):
    winners = winners or "A" * len(tiers)
    rounds = []
    for i, loadout in enumerate(tiers):
        r = rnd(i + 1, winners[i])
        r.stats = stats_for(loadout)
        rounds.append(r)
    return match(rounds)


def test_full_buy_after_save():
    m = tiered([ECO, FULL, FORCE, FULL, FULL])
    st = entering(m)["full_buy_after_save"]
    assert st[(1, 2)] is True
    assert st[(1, 4)] is False  # after FORCE
    assert st[(1, 5)] is False
    assert set(n for (mp, n) in st if mp == 1) == {2, 4, 5}  # comparison holds only FULL_BUY rounds


def test_full_buy_after_save_and_eco():
    m = tiered([SAVE, FULL, ECO, FULL])
    st = entering(m)["full_buy_after_save"]
    assert st[(1, 2)] is True and st[(1, 4)] is True


def revive_round(r):
    """Make round r one the replay engine rejects (enemy 6 dies twice)."""
    r.kill_events = [kill(1, 2, 6, 10.0), kill(2, 3, 6, 20.0)]
    return r


def test_full_buy_after_save_across_a_rejected_round():
    m = tiered([FORCE, FORCE, ECO, FULL, FULL])
    revive_round(m.rounds[2])
    assert not any(r.round_number == 3 for r in prs(m))
    st = entering(m)["full_buy_after_save"]
    assert st[(1, 4)] is True  # the save in the rejected round 3 is known from its stats
    assert st[(1, 5)] is False


def test_full_buy_after_save_unknown_when_previous_stats_missing():
    m = tiered([FORCE, FORCE, ECO, FULL, FULL])
    del m.rounds[2].stats[1]
    st = entering(m)["full_buy_after_save"]
    assert (1, 4) not in st  # previous economy unknown: neither outcome nor comparison
    assert st[(1, 5)] is False
    assert st[(2, 4)] is True  # other players are unaffected


def test_full_buy_after_save_unknown_when_previous_round_is_absent():
    m = tiered([FORCE, FORCE, ECO, FULL, FULL])
    del m.rounds[2]
    assert (1, 4) not in entering(m)["full_buy_after_save"]


def test_kills_lead_carried_through_a_rejected_round():
    m = kd_match([(1, 0), (1, 0), (1, 0), (0, 0), (0, 0)])
    revive_round(m.rounds[2])
    st = entering(m)
    assert st["kills_ahead"][(1, 4)] is True  # +3 over rounds 1-3, round 3 included
    assert st["kills_ahead"][(1, 5)] is True


def test_kills_lead_unknown_after_a_missing_stats_row():
    m = kd_match([(1, 0), (1, 0), (1, 0), (0, 0), (0, 0)])
    del m.rounds[2].stats[1]
    st = entering(m)
    assert (1, 4) not in st["kills_ahead"] and (1, 4) not in st["kills_behind"]
    assert (1, 5) not in st["kills_ahead"]
    assert (1, 2) in st["kills_ahead"]  # before the gap the lead is known


def test_pistol_event_survives_a_rejected_pistol_round():
    m = toy("AAAAAA")
    revive_round(m.rounds[0])
    assert not any(r.round_number == 1 for r in prs(m))
    ev = after(m)
    assert {(mp, 1) for mp in T1} <= ev["pistol_won"]


# ---------------------------------------------------------------- placebo

def test_placebo_for_full_buy_after_save():
    m = tiered([FORCE] * 6 + [ECO, FULL, FULL])
    pl = mr.entering_placebo(prs(m), m)
    assert pl["full_buy_after_save"][(1, 7)] is True  # the round before the outcome round 8
    assert pl["full_buy_after_save"][(1, 9)] is False  # same comparison set
    assert (1, 8) not in pl["full_buy_after_save"]
    assert set(pl) == {"full_buy_after_save"}


def test_clean_placebo_for_full_buy_after_save_leaves_out_outcome_rounds():
    """D12: a placebo round that is itself an outcome round (a forward window = the outcome rounds here) is left
    out. The round before an outcome round is a save or eco, never a full buy, so on real data the two agree."""
    m = tiered([FORCE] * 6 + [ECO, FULL, FULL])
    declared = mr.entering_placebo(prs(m), m)["full_buy_after_save"]
    clean = mr.entering_placebo(prs(m), m, clean=True)["full_buy_after_save"]
    assert clean == declared
    outcomes = {k for k, v in mr.entering_states(prs(m), m)["full_buy_after_save"].items() if v}
    assert not (set(k for k, v in clean.items() if v) & outcomes)


def test_no_placebo_labels():
    for name in ("win_streak", "loss_streak", "comeback", "previous_round_won", "kills_ahead",
                 "kills_behind", "first_half"):
        assert name in mr.NO_PLACEBO
        assert mr.NO_PLACEBO[name] == "no placebo: defined by the prior rounds"
    for name in ("session", "time_of_day", "agent", "map", "squad"):
        assert mr.NO_PLACEBO[name] == "no placebo: match-level"
    assert "full_buy_after_save" not in mr.NO_PLACEBO


# ---------------------------------------------------------------- kills ahead / behind

def kd_match(per_round):
    rounds = []
    for i, (k, d) in enumerate(per_round):
        r = rnd(i + 1, "A")
        r.stats[1] = (k, d, 0, FORCE, 0)
        rounds.append(r)
    return match(rounds)


def test_kills_ahead_exact():
    m = kd_match([(2, 0), (1, 0), (5, 0), (0, 0)])
    st = entering(m)
    assert st["kills_ahead"][(1, 3)] is True
    assert st["kills_ahead"][(1, 2)] is False  # +2 is comparison
    assert (1, 1) in st["kills_ahead"] and st["kills_ahead"][(1, 1)] is False


def test_current_round_never_counts():
    m = kd_match([(0, 0), (0, 0), (9, 0)])
    assert entering(m)["kills_ahead"][(1, 3)] is False


def test_kills_behind():
    m = kd_match([(0, 2), (0, 1), (0, 0), (0, 0)])
    st = entering(m)
    assert st["kills_behind"][(1, 3)] is True
    assert st["kills_behind"][(1, 2)] is False
    assert (1, 3) not in st["kills_ahead"]  # -3 is outside -2..+2: neither outcome nor comparison


def test_middle_band_is_comparison_for_both():
    m = kd_match([(1, 0), (1, 0), (0, 0)])
    st = entering(m)
    assert st["kills_ahead"][(1, 3)] is False and st["kills_behind"][(1, 3)] is False


# ---------------------------------------------------------------- match-level conditions

def at(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def one(played_at, mid=1, **kw):
    r = [rnd(i + 1, "A") for i in range(2)]
    return match(r, match_id=mid, played_at=played_at, **kw)


def test_time_of_day():
    cases = {"2026-11-02T03:00:00Z": "18-24", "2026-11-02T07:30:00Z": "18-24",
             "2026-11-02T08:30:00Z": "00-06", "2026-11-02T14:00:00Z": "06-12",
             "2026-11-02T21:00:00Z": "12-18"}
    for i, (iso, want) in enumerate(cases.items()):
        mc = mr.match_conditions([one(at(iso), mid=i + 1)], 101)
        assert mc["time_of_day"][i + 1] == want, iso


def test_sessions_same_squad():
    base = at("2026-11-02T20:00:00Z")
    ms = [one(base + timedelta(minutes=30 * i), mid=i + 1) for i in range(3)]
    assert mr.match_conditions(ms, 101)["session"] == {1: 1, 2: 2, 3: 3}


def test_sessions_solo_player():
    base = at("2026-11-02T20:00:00Z")
    ms = []
    for i in range(3):
        pid = {mp: 5000 + 10 * i + mp for mp in T1 + T2}
        pid[1] = 101
        ms.append(one(base + timedelta(minutes=30 * i), mid=i + 1, player_id=pid, is_friend={}))
    assert mr.match_conditions(ms, 101)["session"] == {1: 1, 2: 2, 3: 3}


def test_session_restarts_after_long_gap():
    base = at("2026-11-02T10:00:00Z")
    ms = [one(base, mid=1), one(base + timedelta(minutes=30), mid=2),
          one(base + timedelta(minutes=30, hours=7), mid=3)]
    assert mr.match_conditions(ms, 101)["session"] == {1: 1, 2: 2, 3: 1}


def test_fourth_match_is_capped():
    base = at("2026-11-02T10:00:00Z")
    ms = [one(base + timedelta(minutes=20 * i), mid=i + 1) for i in range(6)]
    s = mr.match_conditions(ms, 101)["session"]
    assert [s[i] for i in range(1, 7)] == [1, 2, 3, 4, 4, 4]


def test_first_half_result():
    def with_winners(w):
        return match([rnd(i + 1, c) for i, c in enumerate(w)])
    won = with_winners("A" * 7 + "B" * 5 + "AB")
    drew = with_winners("A" * 6 + "B" * 6 + "AB")
    lost = with_winners("A" * 5 + "B" * 7 + "AB")
    for m, want in ((won, "won"), (drew, "drew"), (lost, "lost")):
        assert mr.match_conditions([m], 101)["first_half"][m.match_id] == want
    # team 2 sees the mirror
    assert mr.match_conditions([won], 106)["first_half"][won.match_id] == "lost"


def test_agent_and_map():
    m = one(at("2026-11-02T20:00:00Z"))
    mc = mr.match_conditions([m], 101)
    assert mc["agent"][1] == "Jett" and mc["map"][1] == "Toymap"


def test_squad_and_small_squads():
    def friends(n):
        return [one(at("2026-11-02T20:00:00Z") + timedelta(days=i), mid=i + 1,
                    is_friend={101: True, 102: True}) for i in range(n)]
    big = mr.match_conditions(friends(20), 101)["squad"]
    assert set(big.values()) == {(101, 102)}
    small = mr.match_conditions(friends(19), 101)["squad"]
    assert set(small.values()) == {"other"}


def test_null_played_at_has_no_session_or_time_level():
    m = one(None)
    mc = mr.match_conditions([m], 101)
    assert m.match_id not in mc["session"]
    assert m.match_id not in mc["time_of_day"]
    assert mc["agent"][m.match_id] == "Jett"
    assert mc["map"][m.match_id] == "Toymap"
    assert m.match_id in mc["first_half"]


def test_local_tz_is_display_tz():
    from app.templates import DISPLAY_TZ
    assert mr.LOCAL_TZ == DISPLAY_TZ
