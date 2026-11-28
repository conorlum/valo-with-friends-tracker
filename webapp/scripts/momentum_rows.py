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

from app.models.match import Team
from app.scoring.impact import econ_tier_name
from app.services import state_replay as sr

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
