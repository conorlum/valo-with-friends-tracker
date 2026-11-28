"""Simulator for the momentum statistics tests (a helper, not a test file).

`simulate_matches` builds `momentum_rows.MatchData` whose kill events are drawn from a known, state-only duel
curve plus planted shifts, so a test can check that the statistics recover (or correctly do not find) an effect.

World: a fixed pool of ten players (the friends, then strangers) in every match. The friends always play on
one team (a squad), so a duel never pits two friends against each other and a planted friend shift reaches the
friends' duels whole. Strangers are the same five people every match. Rounds end by elimination (or a defuse when
the attackers die after a plant), so `state_replay.replay_round` accepts every round.

A duel between X (team 1) and Y (team 2) is won by X with probability
    clip(p_state(X's side) + shift_X - shift_Y, 0.03, 0.97),
where shift_X adds, in probability units:
- effect_pts / stranger_effect_pts (friend / stranger) in the `window` rounds after the player's multikill
  (3+ enemy kills, or two within 2.0 s), with the post-multikill loadout bump of +1000 in the same rounds;
- placebo_pts in the two rounds before a "hot spell" pop-off round (a round with +40 points that usually
  holds a multikill), so the rounds BEFORE an event are better, which a forward window must not report;
- a per-player-match good-day draw (sd good_day_sd points); a duel with a good (or bad) day in it also has a
  short gap before it more often, so quick doubles, hence multikills, cluster in good days beyond the duel
  odds (gap tilt only: it adds no shift);
- session_effect_pts for friends in session match 1 (matches come in sessions of three: levels 1, 2, 3);
- loadout_effect points per 1000 of loadout the duelist has over the other.

`truth` holds the latent shift of every duel, per (match_player, round), in points, and the session level of
each match. `truth_effect` turns it into the expected friend effect over the same kept window duels a test
analyses: the within-player-match difference between window and comparison duels' latent shifts, weighted as the
fixed-effect estimator weights them.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import numpy as np

import momentum_rows as mr
from app.models.match import Team
from app.services import state_replay as sr

FIRST_MATCH_ID = 9_870_001
POPOFF_PTS = 40.0
BUMP = 1000
SPELL_RATE = 0.12
WINDOW = 2
QUICK_TILT = 0.0


def _sigmoid(z: float) -> float:
    return 1.0 / (1.0 + math.exp(-z))


def p_state(own: int, enemy: int, attack: bool, post_plant: bool) -> float:
    """The true state-only win probability of a duelist whose side has `own` alive against `enemy` alive."""
    s = 1.0 if attack else -1.0
    return _sigmoid(0.15 * (own - enemy) + 0.10 * s + 0.15 * s * (1.0 if post_plant else 0.0))


def simulate_matches(seed: int, n_matches: int, n_rounds: int = 20, effect_pts: float = 0.0,
                     placebo_pts: float = 0.0, good_day_sd: float = 0.0, loadout_effect: float = 0.0,
                     friend_ids=(1, 2, 3, 4, 5), stranger_effect_pts: float = 0.0,
                     first_match_id: int = FIRST_MATCH_ID, session_effect_pts: float = 0.0):
    rng = np.random.default_rng(seed)
    friend_ids = tuple(friend_ids)
    strangers = tuple(range(101, 101 + 10 - len(friend_ids)))
    pool = friend_ids + strangers
    is_friend = {pid: pid in friend_ids for pid in pool}
    truth = {"duel_shift": {}, "session": {}, "friend_ids": friend_ids, "effect_pts": effect_pts,
             "session_effect_pts": session_effect_pts}
    base_time = datetime(2026, 3, 1, 18, 0, tzinfo=timezone(timedelta(hours=-8)))
    matches = []

    for i in range(n_matches):
        match_id = first_match_id + i
        level = i % 3 + 1
        truth["session"][match_id] = level
        played_at = base_time + timedelta(days=2 * (i // 3), hours=i % 3)

        friend_team = int(rng.integers(1, 3))
        slots_friend = list(rng.permutation(friend_ids))
        slots_other = list(rng.permutation(strangers))
        # the squad fills one team (then strangers); the other team is the rest
        ordered = [int(p) for p in slots_friend + slots_other]
        team_players = {friend_team: ordered[:5], 3 - friend_team: ordered[5:10]}
        mp_of = {}
        for t in (1, 2):
            for slot, pid in enumerate(team_players[t]):
                mp_of[pid] = match_id * 100 + (t - 1) * 5 + slot + 1
        team1_mps = [mp_of[p] for p in team_players[1]]
        team2_mps = [mp_of[p] for p in team_players[2]]
        player_of = {mp: pid for pid, mp in mp_of.items()}
        team_of = {mp: 1 for mp in team1_mps} | {mp: 2 for mp in team2_mps}

        good_day = {mp: (rng.normal(0.0, good_day_sd) / 100.0 if good_day_sd else 0.0) for mp in team_of}
        window_left = {mp: 0 for mp in team_of}
        spell = {mp: None for mp in team_of}  # rounds until the pop-off: 2, 1 are "pre", 0 is the pop-off
        rounds = []
        score = {1: 0, 2: 0}

        for n in range(1, n_rounds + 1):
            attack_team = 1 if sr.attacking_team_for_round(n) == Team.TEAM_1 else 2
            # loadouts: team tier per round (pistol rounds flat), individual noise, post-multikill bump
            loadout = {}
            tier = {t: (800 if n in (1, 13) else int(rng.choice([1000, 2500, 3900], p=[.2, .2, .6])))
                    for t in (1, 2)}
            active = {mp: window_left[mp] > 0 for mp in team_of}
            for mp in team_of:
                loadout[mp] = max(0, int(tier[team_of[mp]] + rng.integers(-1000, 1001) + (BUMP if active[mp] else 0)))

            shift = {}
            for mp in team_of:
                pid = player_of[mp]
                s = good_day[mp]
                if active[mp]:
                    s += (effect_pts if is_friend[pid] else stranger_effect_pts) / 100.0
                if session_effect_pts and level == 1 and is_friend[pid]:
                    s += session_effect_pts / 100.0
                st = spell[mp]
                if st is not None:
                    if st > 0:
                        s += placebo_pts / 100.0
                    else:
                        s += POPOFF_PTS / 100.0
                shift[mp] = s

            alive = {1: list(team1_mps), 2: list(team2_mps)}
            planted_intent = bool(rng.random() < 0.6)
            plant_time = float(rng.uniform(25.0, 50.0))
            t = 0.0
            kills_of = {mp: [] for mp in team_of}
            events = []
            kill_id = 0
            latent = {mp: [] for mp in team_of}
            while alive[1] and alive[2]:
                x = alive[1][int(rng.integers(len(alive[1])))]
                y = alive[2][int(rng.integers(len(alive[2])))]
                # a gap is short (a possible quick double) more often when a good day is in the duel
                quick = min(0.9, 0.25 + QUICK_TILT * abs(good_day[x] - good_day[y]))
                if rng.random() < quick:
                    t += float(rng.uniform(0.3, 2.0))
                else:
                    t += 2.0 + float(rng.exponential(7.0))
                post = planted_intent and t >= plant_time
                p_x = p_state(len(alive[1]), len(alive[2]), attack_team == 1, post)
                lat = p_x + shift[x] - shift[y] + loadout_effect / 100.0 * (loadout[x] - loadout[y]) / 1000.0
                lat = min(max(lat, 0.03), 0.97)
                x_wins = rng.random() < lat
                kill_id += 1
                killer, victim = (x, y) if x_wins else (y, x)
                events.append((n * 1000 + kill_id, killer, victim, round(t, 6)))
                kills_of[killer].append(t)
                alive[team_of[victim]].remove(victim)
                latent[x].append(100.0 * (lat - p_x))
                latent[y].append(100.0 * ((1.0 - lat) - (1.0 - p_x)))
            winner = 1 if alive[1] else 2
            planted = planted_intent and t >= plant_time
            defender = 3 - attack_team
            exploded = defused = False
            defuse_time = None
            if planted and winner == defender:
                outcome = f"Team {'A' if winner == 1 else 'B'} Defuse Win"
                defused, defuse_time = True, t + 8.0
            else:
                outcome = f"Team {'A' if winner == 1 else 'B'} Elimination Win"
            score[winner] += 1

            stats, impact = {}, {}
            for mp in team_of:
                k = len(kills_of[mp])
                d = 1 if any(e[2] == mp for e in events) else 0
                won = 1 if team_of[mp] == winner else 0
                stats[mp] = (k, d, 0, loadout[mp], 0)
                impact[mp] = (round(1.0 * k + 0.3 * won - 0.6 * d + float(rng.normal(0, 0.25)), 4),
                              round(0.6 * d + (float(rng.normal(0, 0.05)) if d else 0.0), 4))
            for mp in team_of:
                truth["duel_shift"][(mp, n)] = latent[mp]

            rounds.append(mr.RoundData(
                round_id=match_id * 100 + n, round_number=n, outcome=outcome,
                planted=planted, plant_time=plant_time if planted else None, exploded=exploded,
                defused=defused, defuse_time=defuse_time, kill_events=events, stats=stats, impact=impact))

            # end of round: multikill windows, hot spells
            for mp in team_of:
                ts = kills_of[mp]
                quick = any(b - a <= 2.0 + 1e-9 for a, b in zip(ts, ts[1:]))
                window_left[mp] = max(window_left[mp] - 1, 0)
                if len(ts) >= 3 or quick:
                    window_left[mp] = WINDOW
                st = spell[mp]
                if st is not None:
                    spell[mp] = st - 1 if st > 0 else None
                elif placebo_pts and n <= n_rounds - 3 and rng.random() < SPELL_RATE:
                    spell[mp] = 2
                # spell[mp] counts down 2, 1 (pre rounds) then 0 (pop-off)

        matches.append(mr.MatchData(
            match_id=match_id, map_name="Toymap", played_at=played_at,
            team1_rounds_won=score[1], team2_rounds_won=score[2],
            team1_mps=team1_mps, team2_mps=team2_mps,
            player_id=player_of, agent={mp: "Jett" for mp in team_of}, is_friend=dict(is_friend),
            rounds=rounds))
    return matches, truth


def truth_effect(truth: dict, window_rows: dict, comparison_rows: dict, friends: bool = True) -> float:
    """Expected effect, in points, of the kept window duels over the kept comparison duels, from the latent
    shifts: per player-match the difference of mean latent shifts, weighted n_w*n_c/(n_w+n_c) (the
    fixed-effect weights). Friends only by default."""
    shifts = truth["duel_shift"]
    num = den = 0.0
    for mp, wrows in window_rows.items():
        crows = comparison_rows.get(mp)
        if not wrows or not crows or bool(wrows[0].is_friend) != friends:
            continue
        w = [v for r in wrows for v in shifts[(mp, r.round_number)]]
        c = [v for r in crows for v in shifts[(mp, r.round_number)]]
        if not w or not c:
            continue
        weight = len(w) * len(c) / (len(w) + len(c))
        num += weight * (float(np.mean(w)) - float(np.mean(c)))
        den += weight
    return num / den if den else float("nan")
