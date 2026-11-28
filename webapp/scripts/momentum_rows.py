"""Momentum research: plain match data, per-player-round rows, events and windows.

Pure and database-free (it imports the replay engine, which imports the models, but never connects). The
analysis it serves is pre-declared in docs/superpowers/specs/2026-11-26-momentum-research-design.md.

Conventions: team is 1 or 2; side is "attack" or "defense"; half is 1, 2, or 3 for overtime (round 25 on).
Replay exclusions are counted once per round, under the replay engine's reason; a player-round dropped for
missing stats or impact is counted once per player-round ("missing_stats", "missing_impact").
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from app.models.match import Team
from app.scoring.impact import econ_tier_name
from app.services import state_replay as sr
from app.services.sessions import SessionMatchPlayer, group_matches_into_sessions

QUICK_DOUBLE_S = 2.0
_EPS = 1e-9
OVERTIME_HALF = 3


# ------------------------------------------------------------------------------------------------ data

@dataclass
class RoundData:
    round_id: int
    round_number: int
    outcome: str | None
    planted: bool
    plant_time: float | None
    exploded: bool
    defused: bool
    defuse_time: float | None
    # (id, killer match_player or None, victim match_player, time in seconds)
    kill_events: list = field(default_factory=list)
    # match_player -> (kills, deaths, assists, loadout, remaining)
    stats: dict = field(default_factory=dict)
    # match_player -> (impact, death_impact)
    impact: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "round_id": self.round_id, "round_number": self.round_number, "outcome": self.outcome,
            "planted": self.planted, "plant_time": self.plant_time, "exploded": self.exploded,
            "defused": self.defused, "defuse_time": self.defuse_time,
            "kill_events": [list(k) for k in self.kill_events],
            "stats": {str(k): list(v) for k, v in self.stats.items()},
            "impact": {str(k): list(v) for k, v in self.impact.items()},
        }

    @classmethod
    def from_dict(cls, d: dict) -> "RoundData":
        return cls(
            round_id=d["round_id"], round_number=d["round_number"], outcome=d["outcome"],
            planted=d["planted"], plant_time=d["plant_time"], exploded=d["exploded"],
            defused=d["defused"], defuse_time=d["defuse_time"],
            kill_events=[tuple(k) for k in d["kill_events"]],
            stats={int(k): tuple(v) for k, v in d["stats"].items()},
            impact={int(k): tuple(v) for k, v in d["impact"].items()},
        )


@dataclass
class MatchData:
    match_id: int
    map_name: str | None
    played_at: datetime | None  # timezone-aware, serialised as ISO with its UTC offset
    team1_rounds_won: int
    team2_rounds_won: int
    team1_mps: list
    team2_mps: list
    player_id: dict  # match_player -> player id
    agent: dict  # match_player -> agent
    is_friend: dict  # player id -> bool
    rounds: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "match_id": self.match_id, "map_name": self.map_name,
            "played_at": self.played_at.isoformat() if self.played_at is not None else None,
            "team1_rounds_won": self.team1_rounds_won, "team2_rounds_won": self.team2_rounds_won,
            "team1_mps": list(self.team1_mps), "team2_mps": list(self.team2_mps),
            "player_id": {str(k): v for k, v in self.player_id.items()},
            "agent": {str(k): v for k, v in self.agent.items()},
            "is_friend": {str(k): bool(v) for k, v in self.is_friend.items()},
            "rounds": [r.to_dict() for r in self.rounds],
        }

    @classmethod
    def from_dict(cls, d: dict) -> "MatchData":
        played = d["played_at"]
        return cls(
            match_id=d["match_id"], map_name=d["map_name"],
            played_at=datetime.fromisoformat(played) if played else None,
            team1_rounds_won=d["team1_rounds_won"], team2_rounds_won=d["team2_rounds_won"],
            team1_mps=list(d["team1_mps"]), team2_mps=list(d["team2_mps"]),
            player_id={int(k): v for k, v in d["player_id"].items()},
            agent={int(k): v for k, v in d["agent"].items()},
            is_friend={int(k): bool(v) for k, v in d["is_friend"].items()},
            rounds=[RoundData.from_dict(r) for r in d["rounds"]],
        )


@dataclass
class PlayerRound:
    match_id: int
    round_number: int
    player_id: int
    match_player_id: int
    team: int
    side: str
    half: int
    score_for: int
    score_against: int
    loadout: int
    team_loadout: int
    enemy_loadout: int
    econ_tier: str
    kills: int
    deaths: int
    impact: float
    death_impact: float
    # (won 0/1, own_alive, enemy_alive, side, post_plant)
    duels: list = field(default_factory=list)
    is_friend: bool = False


# ------------------------------------------------------------------------------------------------ rows

def _half(round_number: int) -> int:
    if round_number <= 12:
        return 1
    if round_number <= 24:
        return 2
    return OVERTIME_HALF


def build_player_rounds(match: MatchData) -> tuple[list[PlayerRound], Counter]:
    """One PlayerRound per (match_player, round) in the rounds the replay engine accepts."""
    exclusions: Counter = Counter()
    team1 = frozenset(match.team1_mps)
    team2 = frozenset(match.team2_mps)
    team_of = {mp: 1 for mp in team1} | {mp: 2 for mp in team2}
    rows: list[PlayerRound] = []
    score = {1: 0, 2: 0}

    for rd in sorted(match.rounds, key=lambda r: r.round_number):
        before = dict(score)
        winner = sr._winner_team(rd.outcome)
        if winner == Team.TEAM_1:
            score[1] += 1
        elif winner == Team.TEAM_2:
            score[2] += 1

        diag = sr.ReplayDiagnostics()
        rinput = sr.RoundInput(
            round_id=rd.round_id, round_number=rd.round_number, outcome=rd.outcome,
            planted=rd.planted, plant_time=rd.plant_time, exploded=rd.exploded,
            defused=rd.defused, defuse_time=rd.defuse_time,
            kill_events=tuple(
                sr.KillEventInput(id=k[0], killer_match_player_id=k[1], death_match_player_id=k[2],
                                  event_time_seconds=k[3])
                for k in rd.kill_events
            ),
        )
        result = sr.replay_round(match.match_id, rinput, team1, team2, diag)
        if result.exclusion_reason is not None:
            exclusions[result.exclusion_reason] += 1
            continue

        attack_team = 1 if sr.attacking_team_for_round(rd.round_number) == Team.TEAM_1 else 2
        side_of = {1: "attack" if attack_team == 1 else "defense",
                   2: "attack" if attack_team == 2 else "defense"}

        duels_of: dict[int, list] = defaultdict(list)
        for duel in result.duels:
            post_plant = bool(
                rd.planted and rd.plant_time is not None and duel.event_time_seconds >= rd.plant_time
            )
            alive = {1: len(duel.team1_alive_before), 2: len(duel.team2_alive_before)}
            k_team = team_of[duel.killer_match_player_id]
            v_team = team_of[duel.victim_match_player_id]
            duels_of[duel.killer_match_player_id].append(
                (1, alive[k_team], alive[v_team], side_of[k_team], post_plant))
            duels_of[duel.victim_match_player_id].append(
                (0, alive[v_team], alive[k_team], side_of[v_team], post_plant))

        team_sum = {
            t: sum(rd.stats[mp][3] for mp in mps if mp in rd.stats)
            for t, mps in ((1, match.team1_mps), (2, match.team2_mps))
        }
        for mp in match.team1_mps + match.team2_mps:
            team = team_of[mp]
            if mp not in rd.stats:
                exclusions["missing_stats"] += 1
                continue
            if mp not in rd.impact:
                exclusions["missing_impact"] += 1
                continue
            kills, deaths, _assists, loadout, _remaining = rd.stats[mp]
            impact, death_impact = rd.impact[mp]
            pid = match.player_id[mp]
            rows.append(PlayerRound(
                match_id=match.match_id, round_number=rd.round_number, player_id=pid,
                match_player_id=mp, team=team, side=side_of[team], half=_half(rd.round_number),
                score_for=before[team], score_against=before[3 - team],
                loadout=loadout, team_loadout=team_sum[team], enemy_loadout=team_sum[3 - team],
                econ_tier=econ_tier_name(loadout), kills=kills, deaths=deaths,
                impact=impact, death_impact=death_impact,
                duels=list(duels_of.get(mp, [])), is_friend=bool(match.is_friend.get(pid, False)),
            ))
    return rows, exclusions


def group_by_match_player(player_rounds) -> dict:
    """{match_player_id: {round_number: PlayerRound}}"""
    out: dict[int, dict[int, PlayerRound]] = defaultdict(dict)
    for r in player_rounds:
        out[r.match_player_id][r.round_number] = r
    return dict(out)


# ------------------------------------------------------------------------------------------------ events

EVENT_NAMES = ("multikill", "multikill_3k", "multikill_quick", "first_kill")


def events(player_rounds, match: MatchData) -> dict:
    """{name: {(match_player_id, round_number)}} over the player-rounds given (accepted rounds only)."""
    team_of = {mp: 1 for mp in match.team1_mps} | {mp: 2 for mp in match.team2_mps}
    present = {(r.match_player_id, r.round_number) for r in player_rounds}
    present_rounds = {n for _, n in present}
    out = {name: set() for name in EVENT_NAMES}

    for rd in match.rounds:
        if rd.round_number not in present_rounds:
            continue
        ordered = sorted(rd.kill_events, key=lambda k: (k[3], k[0]))
        enemy_kills = [
            k for k in ordered
            if k[1] is not None and k[1] != k[2]
            and k[1] in team_of and k[2] in team_of and team_of[k[1]] != team_of[k[2]]
        ]
        times: dict[int, list] = defaultdict(list)
        for _id, killer, _victim, t in enemy_kills:
            times[killer].append(t)
        for mp, ts in times.items():
            if (mp, rd.round_number) not in present:
                continue
            quick_pair = any(b - a <= QUICK_DOUBLE_S + _EPS for a, b in zip(ts, ts[1:]))
            three = len(ts) >= 3
            if three:
                out["multikill_3k"].add((mp, rd.round_number))
            if quick_pair and not three:
                out["multikill_quick"].add((mp, rd.round_number))
            if three or quick_pair:
                out["multikill"].add((mp, rd.round_number))
        if enemy_kills:
            first = enemy_kills[0][1]
            if (first, rd.round_number) in present:
                out["first_kill"].add((first, rd.round_number))
    return out


# ------------------------------------------------------------------------------------------------ windows

class WindowResult(tuple):
    """(window rows, comparison rows), each {match_player_id: [PlayerRound]} for the player-matches kept;
    `.dropped` counts the player-matches left out ("no_window", "no_comparison")."""

    def __new__(cls, window, comparison, dropped):
        self = super().__new__(cls, (window, comparison))
        self.dropped = dropped
        return self


def windows(event_set, rounds_by_mp, K: int, placebo: bool = False) -> WindowResult:
    """Outcome and comparison rows per player-match for events at (match_player, round).

    Forward window: rounds r+1..r+K that exist (crossing halftime). Placebo: rounds r-K..r-1. Event rounds
    are never outcome rounds. Comparison rounds: neither an event round nor in any event's forward window
    (the same set for the placebo; a caller that uses placebo rows as outcomes removes them from it)."""
    events_by_mp: dict[int, set] = defaultdict(set)
    for mp, n in event_set:
        events_by_mp[mp].add(n)

    window_rows: dict[int, list] = {}
    comparison_rows: dict[int, list] = {}
    dropped: Counter = Counter()
    for mp, event_rounds in events_by_mp.items():
        rounds = rounds_by_mp.get(mp, {})
        forward = {m for r in event_rounds for m in range(r + 1, r + K + 1)}
        if placebo:
            outcome = {m for r in event_rounds for m in range(r - K, r)}
        else:
            outcome = forward
        outcome = {n for n in outcome if n in rounds and n not in event_rounds}
        comparison = {n for n in rounds if n not in event_rounds and n not in forward}
        if not outcome:
            dropped["no_window"] += 1
            continue
        if not comparison:
            dropped["no_comparison"] += 1
            continue
        window_rows[mp] = [rounds[n] for n in sorted(outcome)]
        comparison_rows[mp] = [rounds[n] for n in sorted(comparison)]
    return WindowResult(window_rows, comparison_rows, dropped)


# ------------------------------------------------------------------------------------------------ exploratory conditions

LOCAL_TZ = ZoneInfo("America/Los_Angeles")  # the site's DISPLAY_TZ (app.templates, never imported here)
PISTOL_ROUNDS = (1, 13)
STREAK_LENGTH = 3
COMEBACK_DEFICIT = 4
COMEBACK_WITHIN = 1
KILL_LEAD = 3
MIN_SQUAD_MATCHES = 20
SESSION_CAP = 4  # session match number 4 stands for "4+"

AFTER_ROUND_NAMES = ("clutch_won", "team_ace", "pistol_won", "pistol_lost")
ENTERING_NAMES = ("previous_round_won", "win_streak", "loss_streak", "comeback", "full_buy_after_save",
                  "kills_ahead", "kills_behind")
MATCH_LEVEL_NAMES = ("session", "time_of_day", "agent", "map", "first_half", "squad")

_PRIOR = "no placebo: defined by the prior rounds"
_MATCH = "no placebo: match-level"
# Conditions that have no placebo, with the reason. Only full buy after a save has one (the round before).
NO_PLACEBO = {
    "previous_round_won": _PRIOR, "win_streak": _PRIOR, "loss_streak": _PRIOR, "comeback": _PRIOR,
    "kills_ahead": _PRIOR, "kills_behind": _PRIOR, "first_half": _PRIOR,
    "session": _MATCH, "time_of_day": _MATCH, "agent": _MATCH, "map": _MATCH, "squad": _MATCH,
}


def _team_of(match: MatchData) -> dict:
    return {mp: 1 for mp in match.team1_mps} | {mp: 2 for mp in match.team2_mps}


def _round_winners(match: MatchData) -> dict:
    """{round_number: 1 | 2 | None} from every round's outcome, accepted or not."""
    out = {}
    for rd in match.rounds:
        w = sr._winner_team(rd.outcome)
        out[rd.round_number] = 1 if w == Team.TEAM_1 else 2 if w == Team.TEAM_2 else None
    return out


def after_round_events(player_rounds, match: MatchData) -> dict:
    """{name: {(match_player_id, round_number)}}: clutch won, team ace, pistol won, pistol lost.

    Only player-rounds given (accepted rounds). Clutch: the player was their team's last alive against at
    least one enemy and the team won. Team ace: one teammate killed all of the enemy team; every teammate
    gets the event."""
    team_of = _team_of(match)
    present = {(r.match_player_id, r.round_number) for r in player_rounds}
    present_rounds = {n for _, n in present}
    winners = _round_winners(match)
    out = {name: set() for name in AFTER_ROUND_NAMES}

    for rd in match.rounds:
        n = rd.round_number
        if n not in present_rounds:
            continue
        winner = winners.get(n)
        alive = {1: set(match.team1_mps), 2: set(match.team2_mps)}
        victims_of: dict[int, set] = defaultdict(set)
        clutchers: set = set()
        for _id, killer, victim, _t in sorted(rd.kill_events, key=lambda k: (k[3], k[0])):
            if victim not in team_of:
                continue
            alive[team_of[victim]].discard(victim)
            if (killer is not None and killer != victim and killer in team_of
                    and team_of[killer] != team_of[victim]):
                victims_of[killer].add(victim)
            for t in (1, 2):
                if len(alive[t]) == 1 and len(alive[3 - t]) >= 1:
                    clutchers.add(next(iter(alive[t])))
        if winner is not None:
            for mp in clutchers:
                if team_of[mp] == winner and (mp, n) in present:
                    out["clutch_won"].add((mp, n))
            for killer, victims in victims_of.items():
                enemy = set(match.team2_mps if team_of[killer] == 1 else match.team1_mps)
                if enemy and victims >= enemy:
                    for mp in (match.team1_mps if team_of[killer] == 1 else match.team2_mps):
                        if (mp, n) in present:
                            out["team_ace"].add((mp, n))
        if n in PISTOL_ROUNDS and winner is not None:
            for mp, t in team_of.items():
                if (mp, n) in present:
                    out["pistol_won" if t == winner else "pistol_lost"].add((mp, n))
    return out


def entering_states(player_rounds, match: MatchData) -> dict:
    """{name: {(match_player_id, round_number): bool}}; True = outcome round (in that state entering it),
    False = comparison round, absent = neither. K = 1 only; the state is known at the buy phase."""
    winners = _round_winners(match)
    by_mp = group_by_match_player(player_rounds)
    out = {name: {} for name in ENTERING_NAMES}

    # score before each round, from every round's outcome
    score_before: dict[int, tuple[int, int]] = {}
    s1 = s2 = 0
    for n in sorted(winners):
        score_before[n] = (s1, s2)
        if winners[n] == 1:
            s1 += 1
        elif winners[n] == 2:
            s2 += 1

    def streak_entering(team: int, n: int, want_win: bool) -> bool:
        for m in range(n - STREAK_LENGTH, n):
            w = winners.get(m)
            if w is None or (w == team) != want_win:
                return False
        return True

    for mp, rounds in by_mp.items():
        team = rounds[next(iter(rounds))].team
        kd = 0
        diff_before: dict[int, int] = {}
        for n in sorted(rounds):
            diff_before[n] = kd
            kd += rounds[n].kills - rounds[n].deaths

        for n in sorted(rounds):
            row = rounds[n]
            key = (mp, n)
            prev = winners.get(n - 1)
            if n > 1 and prev is not None:
                out["previous_round_won"][key] = prev == team
            out["win_streak"][key] = streak_entering(team, n, True)
            out["loss_streak"][key] = streak_entering(team, n, False)

            b = score_before.get(n)
            if b is not None:
                mine, theirs = (b[0], b[1]) if team == 1 else (b[1], b[0])
                was_behind = any(
                    (sb[0] - sb[1] if team == 1 else sb[1] - sb[0]) <= -COMEBACK_DEFICIT
                    for m, sb in score_before.items() if m < n
                )
                out["comeback"][key] = was_behind and abs(mine - theirs) <= COMEBACK_WITHIN

            if row.econ_tier == "FULL_BUY":
                before = rounds.get(n - 1)
                out["full_buy_after_save"][key] = bool(before and before.econ_tier in ("SAVE", "ECO"))

            lead = diff_before[n]
            out["kills_ahead"][key] = lead >= KILL_LEAD if (lead >= KILL_LEAD or -2 <= lead <= 2) else None
            out["kills_behind"][key] = lead <= -KILL_LEAD if (lead <= -KILL_LEAD or -2 <= lead <= 2) else None
    for name in out:
        out[name] = {k: v for k, v in out[name].items() if v is not None}
    return out


def entering_placebo(player_rounds, match: MatchData) -> dict:
    """Placebo for full buy after a save only: the round before each outcome round is the placebo outcome,
    against the same FULL_BUY-only comparison set. {name: {(mp, round): bool}}; the others have none
    (see NO_PLACEBO)."""
    real = entering_states(player_rounds, match)["full_buy_after_save"]
    rows = {(r.match_player_id, r.round_number) for r in player_rounds}
    out = {}
    for (mp, n), is_outcome in real.items():
        if is_outcome:
            if (mp, n - 1) in rows:
                out[(mp, n - 1)] = True
        else:
            out[(mp, n)] = False
    return {"full_buy_after_save": out}


class _SessionShim:
    def __init__(self, match: MatchData):
        self.id = match.match_id
        self.played_at = match.played_at
        self.team1_rounds_won = match.team1_rounds_won
        self.team2_rounds_won = match.team2_rounds_won


def _time_of_day(played_at: datetime) -> str:
    h = played_at.astimezone(LOCAL_TZ).hour
    if h < 6:
        return "00-06"
    if h < 12:
        return "06-12"
    if h < 18:
        return "12-18"
    return "18-24"


def match_conditions(matches, player_id: int) -> dict:
    """{name: {match_id: level}} for one player over their own matches. Session number 4 means 4+; time of
    day uses LOCAL_TZ; a null played_at gets no session or time-of-day level; squads seen in fewer than
    MIN_SQUAD_MATCHES of the player's matches are "other"."""
    out = {name: {} for name in MATCH_LEVEL_NAMES}
    mine = []  # (match, team, mp)
    for m in matches:
        team_of = _team_of(m)
        mp = next((x for x, pid in m.player_id.items() if pid == player_id and x in team_of), None)
        if mp is not None:
            mine.append((m, team_of[mp], mp))

    shims = [_SessionShim(m) for m, _, _ in mine]
    rosters = {
        m.match_id: [SessionMatchPlayer(player_id, f"team-{team}", display_name="")]
        for m, team, _ in mine
    }
    for session in group_matches_into_sessions(shims, rosters, overlap_threshold=1):
        for i, sm in enumerate(session.matches):
            out["session"][sm.id] = min(i + 1, SESSION_CAP)

    squads = {}
    for m, team, mp in mine:
        mps = m.team1_mps if team == 1 else m.team2_mps
        squads[m.match_id] = tuple(sorted(m.player_id[x] for x in mps if m.is_friend.get(m.player_id[x], False)))
    squad_counts = Counter(squads.values())

    for m, team, mp in mine:
        mid = m.match_id
        if m.played_at is not None:
            out["time_of_day"][mid] = _time_of_day(m.played_at)
        else:
            out["session"].pop(mid, None)
        out["agent"][mid] = m.agent.get(mp)
        out["map"][mid] = m.map_name
        first = [w for n, w in _round_winners(m).items() if n <= 12]
        mine_w, theirs_w = first.count(team), first.count(3 - team)
        out["first_half"][mid] = "won" if mine_w > theirs_w else "lost" if mine_w < theirs_w else "drew"
        sq = squads[mid]
        out["squad"][mid] = sq if squad_counts[sq] >= MIN_SQUAD_MATCHES else "other"
    return out
