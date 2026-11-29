"""Per-take measures and outcome (rules R8-R12 of the execute-timing build): pure, plain lists and dicts.

Times are replay seconds. `outcome` converts to the stored win model's clock with `clock_offset`, as the clutch
research does.
"""
from __future__ import annotations

import functools
import json
from pathlib import Path

from app.critutil import abilities
from app.services import util_model

from execute_detect import UTIL_PRE_S, _landed

# Real util.json spells the statuses `blind` and `concussed` (checked against 101 replays); no `stun` row exists, and
# nearsighted/reveal/slowed/etc. are not payoff. "stun" and "concuss" are kept as harmless older spellings.
PAYOFF_HOWS = frozenset({"blind", "stun", "concuss", "concussed"})


def _first_signal(cast: dict, key: str):
    return (cast.get("signals") or {}).get(key)


def flash_leads(take, util, defenders=()) -> list[dict]:
    """R8: one row per take flash (kind "blind"); lead = take start - pop (else landing, `pop_known` False)."""
    defenders = set(defenders)
    out = []
    for cast in util:
        if cast.get("kind") != "blind":
            continue
        pop = _first_signal(cast, "pop")
        when = _landed(cast) if pop is None else pop
        blinded = any(e.get("how") == "blind" and e.get("target") in defenders for e in cast.get("effects") or ())
        out.append({"lead": round(take["start"] - when, 3), "pop_known": pop is not None, "blinded": blinded})
    return out


@functools.lru_cache(maxsize=None)
def _entries_by_key() -> dict:
    """abilities.json entries by "<agent>/<ability>", the `ability_id` a stored cast carries (as util_values keys them)."""
    return {f"{e['agent']}/{e['ability']}": e for e in abilities.load()}


def _smoke_end(cast, on):
    """When a smoke stops (replay seconds), or None when it cannot be told. A smoke lasts a fixed time (owner's
    ruling), so start + the table's `duration_s` gives its end; Viper (rule "on_spans") is the one who ends hers by
    hand, so hers is the last `signals.on` end (none stored: it was never up, None); Astra's Nebula can be pulled
    back, so it is also cut at `signals.seen_end` when that is sooner. start = `signals.landed`, else the cast's t."""
    # the public site's casts carry `agent` and `ability`; a stored one may carry `ability_id` (as brief.py does)
    entry = _entries_by_key().get(cast.get("ability_id") or f"{cast.get('agent')}/{cast.get('ability')}")
    if entry is None:
        return None
    if entry.get("rule") == "on_spans":
        if not on:
            return None
        return float("inf") if any(b is None for _, b in on) else max(b for _, b in on)   # open span: up to the end
    duration = entry.get("duration_s")
    if duration is None:
        return None
    end = _landed(cast) + duration
    seen = _first_signal(cast, "seen_end")
    if entry.get("agent") == "Astra" and entry.get("ability") == "Nebula" and seen is not None:
        end = min(end, seen)
    return end


def smoke_timing(take, util) -> list[dict]:
    """R9: per take smoke, lead = take start - first `signals.on` start (else landing); faded = the smoke's end is
    before the take's end, or None when its end cannot be told (rule in `_smoke_end`: fixed duration from the table,
    Viper's last on-end, Astra's Nebula cut at seen_end; no table entry or duration: None)."""
    out = []
    for cast in util:
        if cast.get("kind") != "smoke":
            continue
        on = sorted(_first_signal(cast, "on") or (), key=lambda r: r[0])
        when = on[0][0] if on else _landed(cast)
        end = _smoke_end(cast, on)
        out.append({"lead": round(take["start"] - when, 3), "faded": None if end is None else end < take["end"]})
    return out


def spread(take) -> dict:
    """R10: first-to-second and first-to-third entrant gaps (None when there is no such entrant)."""
    ts = sorted(e["t"] for e in take["entrants"])
    return {"first_to_second": round(ts[1] - ts[0], 3) if len(ts) >= 2 else None,
            "first_to_third": round(ts[2] - ts[0], 3) if len(ts) >= 3 else None}


def payoff(take, util, kills, defenders) -> int:
    """R11: kills by a non-defender in [start - UTIL_PRE_S, end] on a defender under a take cast's blind, stun or
    concuss effect (t0 <= t < t1) at the kill."""
    defenders = set(defenders)
    lo, hi = take["start"] - UTIL_PRE_S, take["end"]
    effects = [e for c in util for e in c.get("effects") or () if e.get("how") in PAYOFF_HOWS]
    n = 0
    for k in kills:
        if not (lo <= k["t"] <= hi) or k["victim"] not in defenders or k.get("killer") is None or k["killer"] in defenders:
            continue
        if any(e.get("target") == k["victim"] and e["t0"] <= k["t"] < e["t1"] for e in effects):
            n += 1
    return n


def outcome(take, plant_site, winner_side, kills, alive_at, model, clock_offset, t_plant, attackers=None) -> dict:
    """R12. `attackers` (slots) defaults to the take's entrants; kills/deaths are the attackers' in [start, end]."""
    start, end = take["start"], take["end"]
    mine = set(attackers) if attackers is not None else {e["slot"] for e in take["entrants"]}
    window = [k for k in kills if start <= k["t"] <= end]
    a, d = alive_at(start)

    def p(t):
        if model is None:
            return None
        ca, cd = alive_at(t)
        planted = t_plant is not None and t_plant <= t
        return util_model.p_side(model, "attack", ca, cd, planted, t + clock_offset,
                                 t_plant + clock_offset if planted else None)

    p_start, p_take, p_end = p(start - UTIL_PRE_S), p(start), p(end)
    return {"planted": plant_site == take["site"], "won": winner_side == "attack",
            "kills": sum(k["killer"] in mine and k["victim"] not in mine for k in window),
            "deaths": sum(k["victim"] in mine for k in window),
            "state": f"{a}v{d}", "a": a, "d": d, "p_start": p_start, "p_take": p_take, "p_end": p_end,
            "dp": None if model is None else p_end - p_start}


def load_model(path) -> dict | None:
    """The exported win model, or None (printing why) when missing or of another version."""
    path = Path(path)
    if not path.exists():
        print(f"no win model at {path}: win-chance measures are empty")
        return None
    model = json.loads(path.read_text(encoding="utf-8"))
    if model.get("version") != util_model.VERSION:
        print(f"win model version {model.get('version')} is not {util_model.VERSION}: win-chance measures are empty")
        return None
    return model
