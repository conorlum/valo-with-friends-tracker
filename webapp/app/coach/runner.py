"""One coach run: brief, model, checker, one repair, payload (docs/superpowers/specs/2026-10-12-ai-coach-design.md,
"Coach run"). The model call is passed in, so the whole flow is tested without a model."""

from __future__ import annotations

import json
import re
from pathlib import Path

from app.coach import brief as brief_module
from app.coach import checker, prompt, query
from app.services import coach as coach_service

PER_SIDE = 3
REFUSED_PAYLOAD = "payload-refused.json"    # a finished report the store's rules refuse, kept for the owner
_STORED = ("polarity", "theme", "title", "body", "instances")


class RunError(Exception):
    pass


def _need_session(session) -> None:
    if not session:
        raise RunError("the model gave no session id, so a follow-up would start a fresh conversation")


def extract_points(text: str) -> list | None:
    """The `points` list of the first JSON object in the text that has one (entries as sent, objects or not)."""
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            value, _ = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            value = None
        if isinstance(value, dict) and isinstance(value.get("points"), list):
            return list(value["points"])      # every entry keeps its place: repair indices must not shift
        start = text.find("{", start + 1)
    return None


TREND_CAPS = {"good": 3, "improve": 3, "changed": 2}
_TREND_STORED = ("polarity", "theme", "title", "body")


def extract_trends(text: str) -> list | None:
    """The `trends` list of the first JSON object in the text that has one (entries as sent)."""
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            value, _ = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            value = None
        if isinstance(value, dict) and isinstance(value.get("trends"), list):
            return list(value["trends"])
        start = text.find("{", start + 1)
    return None


def generate_trends(runs: list, run_dir: Path, book, call_model, model_name: str, brief: dict) -> dict:
    """One trend run over `runs` (MatchRun, oldest first). A trend that fails the checker after the one repair is
    dropped and counted, never published as unchecked."""
    n = len(runs)
    by_k = {run.k: run for run in runs}
    text, session = call_model(prompt.trend_prompt(book, brief, n), None)
    found = extract_trends(text)
    if found is None:
        _need_session(session)
        text, session = call_model(prompt.trend_json_only_prompt(), session)
        found = extract_trends(text)
    if found is None:
        raise RunError("the model returned no trends")

    def problems_of(candidates: list) -> list[list[str]]:
        logs = {k: checker.trusted_log(query.read_log(run.directory), run.snap, run.flags) for k, run in by_k.items()}
        out = []
        for t in candidates:
            try:
                out.append(checker.check_trend(t, by_k, logs, book.themes, n))
            except Exception as error:      # noqa: BLE001 - a trend the checker cannot read fails; the run goes on
                out.append([f"the checker could not read this trend: {type(error).__name__}"])
        return out

    trends_ = list(found)
    verdicts = problems_of(trends_)
    failed = [(i, t if isinstance(t, dict) else {}, p) for i, (t, p) in enumerate(zip(trends_, verdicts)) if p]
    dropped = []
    if failed:
        _need_session(session)
        text, session = call_model(prompt.trend_repair_prompt(failed), session)
        returned = [t for t in (extract_trends(text) or []) if isinstance(t, dict)]
        fixes = {int(t["index"]): t for t in returned if re.fullmatch(r"[0-9]+", str(t.get("index")))}
        if not fixes and len(returned) == len(failed):
            fixes = {i: t for (i, _, _), t in zip(failed, returned)}
        offered = [fixes.get(i) for i, _, _ in failed]
        again = iter(problems_of([f for f in offered if f is not None]))
        for (i, original, problems), fix in zip(failed, offered):
            fix_problems = next(again) if fix is not None else None
            if fix is not None and not fix_problems:
                trends_[i] = fix
            else:
                trends_[i] = None
                dropped.append({"title": (fix or original).get("title"), "problems": fix_problems or problems})

    kept, over_cap, count = [], [], {polarity: 0 for polarity in TREND_CAPS}
    for t in trends_:
        if t is None:
            continue
        if count[t["polarity"]] >= TREND_CAPS[t["polarity"]]:
            over_cap.append({"title": t.get("title"), "polarity": t["polarity"]})
            continue
        count[t["polarity"]] += 1
        item = {k: t[k].strip() if isinstance(t.get(k), str) else t.get(k) for k in _TREND_STORED}
        if t["polarity"] == "changed":
            item.update(direction=t.get("direction"), measure=t.get("measure"), measure_values=t.get("measure_values"))
        item["instances"] = [
            {**{k: v for k, v in inst.items() if k in ("round", "t", "t1", "caption", "evidence")},
             "match_uuid": by_k[inst["match"]].uuid} for inst in t["instances"]]
        kept.append(item)
    payload = {"kind": "cross_match", "playbook_version": book.version, "model": str(model_name)[:64],
               "matches": [run.uuid for run in runs], "data_gaps": {run.uuid: gaps for run, gaps in _gaps(runs, brief)},
               "dropped_points": len(dropped), "dropped": dropped, "over_cap": over_cap, "points": kept}
    refusal = "no trend could be stored; nothing to publish" if not kept else None
    if kept:
        try:
            coach_service.validate_trend_payload(payload)
        except coach_service.ReportError as error:
            refusal = f"the checked report cannot be stored: {error}"
    if refusal:
        refused = Path(run_dir) / REFUSED_PAYLOAD
        refused.write_text(json.dumps(payload, indent=1), encoding="utf-8")
        raise RunError(f"{refusal}; the payload is in {refused}")
    return payload


def _gaps(runs: list, brief: dict):
    """Each match's data gaps, from the trend brief's digests."""
    by_k = {d["match"]: d.get("data_gaps") for d in brief.get("matches", [])}
    return [(run, by_k.get(run.k) or []) for run in runs]


def _brief_with_flag_ids(snap, slot: int, run_dir: Path) -> tuple[dict, dict]:
    """The brief with each flag logged and given its id, and those flags by id as this process logged them:
    the checker trusts a flag entry only if it matches (checker.trusted_log)."""
    built = brief_module.build(snap, slot)
    logged = {}
    for r in built["rounds"]:
        for flag in r["flags"]:
            result = {"round": flag["round"], "t": flag["t"], "kind": flag["kind"], **flag["values"]}
            args = [flag["round"], flag["t"], flag["kind"]]
            flag["id"] = query.append(run_dir, "flag", args, result)
            logged[flag["id"]] = {"cmd": "flag", "args": args, "result": result}
    # The round's economy and the score going into it exist only in the brief, so they are logged the same way:
    # without an id a true economy figure could never be cited (PR 132 review, finding 4).
    for r in built["rounds"]:
        facts = {key: r[key] for key in ("economy", "score_before") if r.get(key)}
        if facts:
            result = {"round": r["round"], "kind": "round_facts", **facts}
            args = [r["round"], 0.0, "round_facts"]
            r["facts_id"] = query.append(run_dir, "flag", args, result)
            logged[r["facts_id"]] = {"cmd": "flag", "args": args, "result": result}
    # Critical Util's facts the same way: one id per cast, so a point about utility can cite what it measured.
    for r in built["rounds"]:
        for fact in r.get("util_facts") or ():
            result = {"round": r["round"], "kind": "util_fact", **fact}
            args = [r["round"], fact["t"], "util_fact"]
            fact["id"] = query.append(run_dir, "flag", args, result)
            logged[fact["id"]] = {"cmd": "flag", "args": args, "result": result}
    for r in built["rounds"]:
        for fight in r.get("fights") or ():
            result = {"round": r["round"], "kind": "fight_fact", **fight}
            args = [r["round"], fight["t0"], "fight_fact"]
            fight["id"] = query.append(run_dir, "flag", args, result)
            logged[fight["id"]] = {"cmd": "flag", "args": args, "result": result}
    rounds = {r["round"]: r for r in built["rounds"]}
    for entry in built["no_gun_deaths"]["deaths"]:
        entry["id"] = rounds[entry["round"]]["fights"][entry["fight"]]["id"]
    return built, logged


def generate(snap, slot: int, run_dir: Path, book, call_model, model_name: str) -> dict:
    built, flags = _brief_with_flag_ids(snap, slot, run_dir)
    text, session = call_model(prompt.run_prompt(book, built), None)
    points = extract_points(text)
    if points is None:
        _need_session(session)
        text, session = call_model(prompt.json_only_prompt(), session)
        points = extract_points(text)
    if points is None:
        raise RunError("the model returned no report")

    def check_one(p, log) -> list[str]:
        if not isinstance(p, dict):
            return ["the point is not an object"]
        try:
            return checker.check_point(p, log, snap, book.themes, slot)
        except Exception as error:      # noqa: BLE001 - a point the checker cannot read fails; the run goes on
            return [f"the checker could not read this point: {type(error).__name__}"]

    def checked(candidates: list) -> list[list[str]]:
        """Each candidate's problems, against the log as it can be reproduced now."""
        log = checker.trusted_log(query.read_log(run_dir), snap, flags)
        return [check_one(p, log) for p in candidates]

    def storable(p) -> bool:
        try:
            return not checker.shape_problems(p, snap, book.themes)
        except Exception:               # noqa: BLE001 - a point that cannot be read cannot be shown
            return False

    failed = [(i, p if isinstance(p, dict) else {}, problems)
              for i, (p, problems) in enumerate(zip(points, checked(points))) if problems]
    # The owner wants three and three even when some are weak: a side that came back short is asked for more.
    missing = {side: max(0, PER_SIDE - sum(1 for p in points if isinstance(p, dict) and p.get("polarity") == side))
               for side in checker.POLARITIES}
    unchecked: dict[int, list[str]] = {}        # points kept although their evidence did not check out
    dropped = 0
    if failed or (any(missing.values()) and session):
        _need_session(session)
        first_count = len(points)
        text, session = call_model(prompt.repair_prompt(failed, missing, first_count), session)
        returned = [p for p in (extract_points(text) or []) if isinstance(p, dict)]
        fixes = {int(p["index"]): p for p in returned if re.fullmatch(r"[0-9]+", str(p.get("index")))}
        if not fixes and failed and len(returned) == len(failed) and not any(missing.values()):
            # the fixes came back without their index: one for each failed point, so they are taken in order
            fixes = {i: p for (i, _, _), p in zip(failed, returned)}
        offered = [fixes.get(i) for i, _, _ in failed]
        added = [fixes[i] for i in sorted(fixes) if i >= first_count]
        verdicts = iter(checked([f for f in offered if f is not None] + added))
        for (i, _, problems), fix in zip(failed, offered):
            fix_problems = next(verdicts) if fix is not None else None
            if fix is not None and not fix_problems:
                points[i] = fix
            elif fix is not None and storable(fix):
                points[i], unchecked[i] = fix, fix_problems
            elif storable(points[i]):
                unchecked[i] = problems
            else:
                points[i] = None
                dropped += 1
        for fix in added:
            fix_problems = next(verdicts)
            if not fix_problems or storable(fix):
                points.append(fix)
                if fix_problems:
                    unchecked[len(points) - 1] = fix_problems
    # Up to three a side, points whose evidence checked out first, shown in the order the model gave them.
    chosen, count = set(), {side: 0 for side in checker.POLARITIES}
    order = [i for i in range(len(points)) if i not in unchecked] + sorted(unchecked)
    for i in order:
        p = points[i]
        if p is None or count[p["polarity"]] >= PER_SIDE:
            continue
        count[p["polarity"]] += 1
        chosen.add(i)
    kept = []
    for i in sorted(chosen):
        p = points[i]
        kept.append({**{k: p[k].strip() if isinstance(p.get(k), str) else p.get(k) for k in _STORED},
                     "instances": [{k: v for k, v in inst.items() if k in ("round", "t", "t1", "caption", "evidence")}
                                   for inst in p["instances"]]})
    if not kept:
        raise RunError("no point could be stored; nothing to publish")
    payload = {"playbook_version": book.version, "model": str(model_name)[:64], "data_gaps": built["data_gaps"],
               "dropped_points": dropped, "points": kept,
               "unchecked": [{"title": points[i].get("title"), "problems": unchecked[i]}
                             for i in sorted(chosen) if i in unchecked]}
    try:
        coach_service.validate_payload(payload)     # the store's own rules, here, so a finished run is never lost to them
    except coach_service.ReportError as error:
        # a report that cost a model run is kept even when the store would refuse it
        refused = Path(run_dir) / REFUSED_PAYLOAD
        refused.write_text(json.dumps(payload, indent=1), encoding="utf-8")
        raise RunError(f"the checked report cannot be stored: {error}; it is in {refused}") from None
    return payload
