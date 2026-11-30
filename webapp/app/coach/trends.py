"""The trend brief: one digest per covered match, each figure logged in that match's own log and cited as
`m<k>-<id>` (docs: coach-trends plan, rules R2-R4). No database imports: matches arrive as snapshot data."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

from app.coach import query, runner, snapshot

WEBAPP_ROOT = Path(__file__).resolve().parents[2]
MODEL_DIR = "model"
MATCHES_DIR = "matches"
BRIEF_FILE = "brief.json"
RANKED_SHOWN = 5

# Every kind detectors.flags can emit; a test reads detectors.py so a new detector cannot go uncounted.
FLAG_KINDS = ("death_traded", "death_untraded_alone", "death_with_advantage", "first_death", "first_kill",
              "flash_hit_no_enemy", "flash_hit_teammate", "flash_led_to_kill", "stack_seen_elsewhere",
              "gun_handover", "off_range_fight")
MEASURES = ("rounds_won", "kills", "deaths", "util_casts", "fights", "fights_won", "no_gun_deaths",
            *(f"flags.{kind}" for kind in FLAG_KINDS))

# Which way is better, for the measures a changed trend may name (+1 higher is better, -1 lower is better).
# util_casts, fights, flags.death_traded, flags.stack_seen_elsewhere and flags.gun_handover have no clear sign.
MEASURE_SIGN = {"rounds_won": 1, "kills": 1, "fights_won": 1, "flags.first_kill": 1, "flags.flash_led_to_kill": 1,
                "deaths": -1, "no_gun_deaths": -1, "flags.death_untraded_alone": -1,
                "flags.death_with_advantage": -1, "flags.first_death": -1, "flags.flash_hit_no_enemy": -1,
                "flags.flash_hit_teammate": -1, "flags.off_range_fight": -1}

_CITE = re.compile(r"m([1-9][0-9]*)-(.+)", re.ASCII | re.DOTALL)


def cite(k: int, log_id: str) -> str:
    return f"m{k}-{log_id}"


def parse_cite(text) -> tuple[int, str] | None:
    found = _CITE.fullmatch(text) if isinstance(text, str) else None
    return (int(found.group(1)), found.group(2)) if found else None


@dataclass
class MatchRun:
    k: int
    uuid: str
    directory: Path
    snap: object
    slot: int
    flags: dict


def _counts(brief: dict) -> dict:
    rounds = brief["rounds"]
    raised = [f["kind"] for r in rounds for f in r["flags"]]
    fights = [f for r in rounds for f in r.get("fights") or ()]
    return {"rounds": len(rounds), "rounds_won": sum(1 for r in rounds if r["won"] is True),
            "kills": sum(len(r["kills"]) for r in rounds), "deaths": sum(len(r["deaths"]) for r in rounds),
            "flags": {kind: raised.count(kind) for kind in FLAG_KINDS},
            "util_casts": sum(1 for r in rounds for u in r.get("util_facts") or () if "ability" in u),
            "fights": len(fights), "fights_won": sum(1 for f in fights if f.get("won") is True),
            "no_gun_deaths": int(brief["no_gun_deaths"]["count"])}


def _flat(counts: dict) -> dict:
    flat = {key: value for key, value in counts.items() if key != "flags"}
    flat.update({f"flags.{kind}": n for kind, n in counts["flags"].items()})
    return flat


def _log_flag(directory: Path, flags: dict, round_n: int, kind: str, result: dict) -> str:
    args = [round_n, 0.0, kind]
    log_id = query.append(directory, "flag", args, result)
    flags[log_id] = {"cmd": "flag", "args": args, "result": result}
    return log_id


def _presented(brief: dict, k: int) -> dict:
    out = deepcopy(brief)
    for r in out["rounds"]:
        for flag in r["flags"]:
            flag["id"] = cite(k, flag["id"])
        if r.get("facts_id"):
            r["facts_id"] = cite(k, r["facts_id"])
        for item in (*(r.get("util_facts") or ()), *(r.get("fights") or ())):
            if "id" in item:
                item["id"] = cite(k, item["id"])
    for entry in out["no_gun_deaths"]["deaths"]:
        entry["id"] = cite(k, entry["id"])
    for row in out["ranked"]:
        row["id"] = cite(k, row["id"])
    return out


def prepare_match(run_dir, k: int, data: dict, player_id: int, player_name: str) -> tuple[MatchRun, dict]:
    match_dir = Path(run_dir) / MATCHES_DIR / str(k)
    snapshot.save(snapshot.hide_enemy_names(data, player_id), match_dir)
    snap = snapshot.load(match_dir)
    slot = snap.slot_of(player_name)
    brief, flags = runner._brief_with_flag_ids(snap, slot, match_dir)
    for row in brief["ranked"]:
        row["id"] = _log_flag(match_dir, flags, row["round"], "ranked_impact",
                              {"round": row["round"], "kind": "ranked_impact", "impact": row["impact"]})
    counts = _counts(brief)
    counts_id = _log_flag(match_dir, flags, 0, "match_counts", {"kind": "match_counts", "match": k, **_flat(counts)})
    shown = _presented(brief, k)
    (match_dir / BRIEF_FILE).write_text(json.dumps(shown, indent=1), encoding="utf-8")
    run = MatchRun(k=k, uuid=snap.uuid, directory=match_dir, snap=snap, slot=slot, flags=flags)
    return run, digest(shown, cite(k, counts_id), k)


def digest(brief: dict, counts_id: str, k: int) -> dict:
    rounds = brief["rounds"]
    subject = brief["subject"]
    own = sum(1 for r in rounds if r["won"] is True)
    enemy = sum(1 for r in rounds if r["won"] is False)
    return {"match": k, "uuid": brief["match"]["uuid"], "map": brief["match"]["map"], "agent": subject.get("agent"),
            "team": subject.get("team"), "won": rounds[-1]["won"] if rounds else None, "score": f"{own}-{enemy}",
            "counts_id": counts_id, "counts": _counts(brief), "ranked": brief["ranked"][:RANKED_SHOWN],
            "flags": [{"id": f["id"], "round": f["round"], "t": f["t"], "kind": f["kind"]}
                      for r in rounds for f in r["flags"]],
            "util": [{"id": u["id"], "round": r["round"], "t": u["t"], "ability": u.get("ability"),
                      "value": u.get("value")} for r in rounds for u in r.get("util_facts") or ()],
            "fights": [{"id": f["id"], "round": r["round"], "t0": f["t0"], "enemy": f.get("enemy"),
                        "won": f.get("won")} for r in rounds for f in r.get("fights") or ()],
            "data_gaps": brief["data_gaps"]}


def trend_brief(player_name: str, digests: list[dict], hints: dict, n: int) -> dict:
    side = {name: [d["counts"][name] for d in digests] for name in ("rounds", "rounds_won", "kills", "deaths",
                                                                      "util_casts", "fights", "fights_won",
                                                                      "no_gun_deaths")}
    for kind in FLAG_KINDS:
        side[f"flags.{kind}"] = [d["counts"]["flags"][kind] for d in digests]
    return {"v": 1, "n": n, "player": player_name, "matches": list(digests), "side_by_side": side, "hints": hints}


def write_trend_q(run_dir, python) -> Path:
    """Like coach_report.write_q, for a trend run: `./q <k> <command> ...`."""
    posix = lambda p: str(p).replace("\\", "/")
    path = Path(run_dir) / MODEL_DIR / "q"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n"
                    f'exec "{posix(python)}" "{posix(WEBAPP_ROOT / "scripts" / "coach_query.py")}" '
                    f'--run "{posix(Path(run_dir).resolve())}" --trend -- "$@"\n', encoding="utf-8", newline="\n")
    return path
