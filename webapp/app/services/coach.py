"""The AI coach's stored reports: write one, read them back, and the coaching page's data
(docs/superpowers/specs/2026-10-12-ai-coach-design.md). Off in demo mode, like the replay pages."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import case, func

from app.config import settings
from app.models import Match, MatchPlayer, Player
from app.models.replay import Replay
from app.models.coach import CoachFeedback, CoachNote, CoachPoint, CoachReport, CoachReportMatch
from app.services import enemy_names
from app.services.replays import watchable_external_ids

KIND_MATCH = "match"
KIND_CROSS = "cross_match"
POLARITIES = ("good", "improve")
TREND_POLARITIES = ("good", "improve", "changed")
VERDICTS = ("right", "wrong", "correction", "badly_put")      # badly_put: point-level rows from before 0025
MOMENT_VERDICTS = ("right", "wrong", "correction")
FEEDBACK_SHOWN = 30         # rows per point on the page and in "Prompt out": anyone can pick any name to post under
FeedbackMoment = tuple[str | None, str | None, str | None, int | None]


class ReportError(ValueError):
    pass


def coach_enabled() -> bool:
    return not settings.demo_mode


def _text(value, name: str, limit: int | None = None) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReportError(f"{name} must be a non-empty string")
    if limit and len(value) > limit:
        raise ReportError(f"{name} is longer than {limit} characters")
    return value.strip()


def validate_payload(payload: dict) -> None:
    _text(payload.get("playbook_version"), "playbook_version", 32)
    _text(payload.get("model"), "model", 64)
    if not isinstance(payload.get("points"), list):
        raise ReportError("points must be a list")
    for i, point in enumerate(payload["points"]):
        where = f"points[{i}]"
        if not isinstance(point, dict) or point.get("polarity") not in POLARITIES:
            raise ReportError(f"{where}.polarity must be one of {POLARITIES}")
        _text(point.get("theme"), f"{where}.theme", 32)
        _text(point.get("title"), f"{where}.title", 160)
        _text(point.get("body"), f"{where}.body")
        if not isinstance(point.get("instances"), list):
            raise ReportError(f"{where}.instances must be a list")
        for j, instance in enumerate(point["instances"]):
            if not isinstance(instance, dict) or not isinstance(instance.get("round"), int):
                raise ReportError(f"{where}.instances[{j}].round must be a whole number")
            for key in ("t", "t1"):
                if instance.get(key) is not None and not isinstance(instance[key], (int, float)):
                    raise ReportError(f"{where}.instances[{j}].{key} must be a number")


def store_report(db, match_id: int, player_id: int, payload: dict) -> CoachReport:
    validate_payload(payload)
    latest = (db.query(func.max(CoachReport.version))
              .filter(CoachReport.match_id == match_id, CoachReport.player_id == player_id,
                      CoachReport.kind == KIND_MATCH).scalar()) or 0
    report = CoachReport(match_id=match_id, player_id=player_id, kind=KIND_MATCH, version=latest + 1,
                         playbook_version=payload["playbook_version"].strip(), model=payload["model"].strip(),
                         data_gaps=payload.get("data_gaps") or {}, dropped_points=int(payload.get("dropped_points") or 0))
    db.add(report)
    db.flush()
    ordinal = {polarity: 0 for polarity in POLARITIES}
    for point in payload["points"]:
        ordinal[point["polarity"]] += 1
        db.add(CoachPoint(report_id=report.id, polarity=point["polarity"], ordinal=ordinal[point["polarity"]],
                          theme=point["theme"].strip(), title=point["title"].strip(), body=point["body"].strip(),
                          instances=point["instances"]))
    db.commit()
    return report


def _reports(db, match_id: int, player_id: int):
    return db.query(CoachReport).filter(CoachReport.match_id == match_id, CoachReport.player_id == player_id,
                                        CoachReport.kind == KIND_MATCH)


def versions(db, match_id: int, player_id: int) -> list[int]:
    return [v for (v,) in _reports(db, match_id, player_id).with_entities(CoachReport.version)
            .order_by(CoachReport.version)]


def get_report(db, match_id: int, player_id: int, version: int | None = None) -> CoachReport | None:
    query = _reports(db, match_id, player_id)
    if version is not None:
        exact = query.filter(CoachReport.version == version).one_or_none()
        if exact is not None:
            return exact
    return query.order_by(CoachReport.version.desc()).first()


def coached_players(db, match_id: int) -> list[tuple[int, str]]:
    rows = (db.query(Player.id, Player.display_name)
            .join(CoachReport, CoachReport.player_id == Player.id)
            .filter(CoachReport.match_id == match_id, CoachReport.kind == KIND_MATCH)
            .distinct().order_by(Player.display_name).all())
    return [(pid, name) for pid, name in rows]


def points(db, report_id: int) -> list[CoachPoint]:
    order = case((CoachPoint.polarity == "good", 0), else_=1)
    return db.query(CoachPoint).filter(CoachPoint.report_id == report_id).order_by(order, CoachPoint.ordinal).all()


def _usable(raw) -> bool:
    return isinstance(raw, dict) and "round" in raw


def _instance(index: int, raw: dict, feedback: list[dict]) -> dict:
    """`index` is the instance's position in the point's stored `instances`: what moment feedback is keyed on."""
    return {"index": index, "round": raw["round"], "t": raw.get("t"), "t1": raw.get("t1"),
            "caption": str(raw.get("caption") or ""), "feedback": [f for f in feedback if f["instance"] == index]}


def _match_players(db, match_id: int) -> dict:
    rows = db.query(MatchPlayer.player_id, MatchPlayer.team, MatchPlayer.agent, Player.display_name).join(
        Player, Player.id == MatchPlayer.player_id).filter(MatchPlayer.match_id == match_id).all()
    return {pid: {"player_id": pid, "team": team, "agent": agent, "name": name}
            for pid, team, agent, name in rows}


def _point(point: CoachPoint, feedback: list[dict], viewer_id: int | None = None, swaps: dict | None = None) -> dict:
    mine = {f["instance"]: f for f in feedback if viewer_id is not None and f["author_id"] == viewer_id
            and not f["handled"]}
    swaps = swaps or {}
    instances = [_instance(j, raw, feedback) for j, raw in enumerate(point.instances or []) if _usable(raw)]
    for i in instances:
        i["caption"] = enemy_names.scrub(i["caption"], swaps)
    return {"id": point.id, "theme": point.theme, "title": enemy_names.scrub(point.title, swaps),
            "body": enemy_names.scrub(point.body, swaps),
            "disputed": any(f["verdict"] == "wrong" for f in feedback),
            "instances": instances,
            "feedback": [f for f in feedback if f["instance"] is None],
            "mine": mine}       # the viewer's own open rows by moment (None: overall), to fill the form with


def _feedback_by_point(db, point_ids: list[int]) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {pid: [] for pid in point_ids}
    if not point_ids:
        return out
    rows = (db.query(CoachFeedback, Player.display_name)
            .join(Player, Player.id == CoachFeedback.author_player_id)
            .filter(CoachFeedback.point_id.in_(point_ids)).order_by(CoachFeedback.id).all())
    for row, author in rows:
        out[row.point_id].append({"author": author, "author_id": row.author_player_id, "verdict": row.verdict,
                                  "note": row.note or "", "instance": row.instance_index,
                                  "area_name": row.area_name, "area_player_id": row.area_player_id,
                                  "handled": row.handled_at is not None})
    return {pid: found[-FEEDBACK_SHOWN:] for pid, found in out.items()}      # the newest, oldest first


def page_data(db, replay, player_id: int | None, version: int | None, viewer_id: int | None = None) -> dict:
    coached = coached_players(db, replay.match_id)
    data = {"match_uuid": str(replay.match_uuid).lower(), "team_coming_soon": True, "players": [], "report": None}
    if not coached:
        return data
    chosen = player_id if player_id in {pid for pid, _ in coached} else coached[0][0]
    data["players"] = [{"player_id": pid, "name": name, "selected": pid == chosen} for pid, name in coached]
    report = get_report(db, replay.match_id, chosen, version)
    rows = points(db, report.id)
    feedback = _feedback_by_point(db, [p.id for p in rows])
    roster = _match_players(db, replay.match_id)
    team = roster.get(chosen, {}).get("team")
    swaps = enemy_names.replacements((p["name"], p["agent"]) for p in roster.values() if p["team"] != team)
    visible = enemy_names.hide_in(roster, team)
    choices = sorted(visible.values(), key=lambda p: (
        p["player_id"] != chosen, p["team"] != team, p["name"].casefold(), p["player_id"]))
    for found in feedback.values():
        for row in found:
            row["area_player_name"] = visible.get(row["area_player_id"], {}).get("name")
    shown = [(p.polarity, _point(p, feedback[p.id], viewer_id, swaps)) for p in rows]
    data["report"] = {
        "id": report.id, "version": report.version, "versions": versions(db, replay.match_id, chosen),
        "playbook_version": report.playbook_version, "model": report.model,
        "created": report.created_at.strftime("%Y-%m-%d") if report.created_at else "",
        "player_id": chosen, "player_name": dict(coached)[chosen],
        "area_players": [{"player_id": p["player_id"], "name": p["name"]} for p in choices],
        "data_gaps": report.data_gaps or {}, "dropped_points": report.dropped_points,
        "good": [p for polarity, p in shown if polarity == "good"],
        "improve": [p for polarity, p in shown if polarity == "improve"]}
    return data


def coached_external_ids(db, external_ids) -> set[str]:
    """The lower-cased external ids among these that have a report and a replay the viewer can open."""
    if not coach_enabled():
        return set()
    wanted = [e for e in external_ids if e]
    if not wanted:
        return set()
    with_report = {str(e).lower() for (e,) in
                   db.query(Match.external_id).join(CoachReport, CoachReport.match_id == Match.id)
                   .filter(Match.external_id.in_(wanted), CoachReport.kind == KIND_MATCH).distinct()}
    return with_report & watchable_external_ids(db, sorted(with_report)) if with_report else set()


def coach_feedback_share(db, external_ids) -> dict[str, tuple[int, int]]:
    """For each lower-cased external id (already known to be coached): (points with any feedback, points), over
    the latest version of each coached player's report. Any row on a point counts, a moment's or the point's,
    handled or not."""
    wanted = {str(e).lower() for e in external_ids if e}
    if not wanted:
        return {}
    latest = (db.query(CoachReport.match_id, CoachReport.player_id, func.max(CoachReport.version).label("v"))
              .join(Match, Match.id == CoachReport.match_id)
              .filter(func.lower(Match.external_id).in_(wanted), CoachReport.kind == KIND_MATCH)
              .group_by(CoachReport.match_id, CoachReport.player_id).subquery())
    answered = db.query(CoachFeedback.point_id).filter(CoachFeedback.point_id == CoachPoint.id).exists()
    rows = (db.query(Match.external_id, func.count(CoachPoint.id), func.count(case((answered, CoachPoint.id))))
            .join(CoachReport, CoachReport.match_id == Match.id)
            .join(latest, (latest.c.match_id == CoachReport.match_id) & (latest.c.player_id == CoachReport.player_id)
                  & (latest.c.v == CoachReport.version))
            .join(CoachPoint, CoachPoint.report_id == CoachReport.id)
            .filter(CoachReport.kind == KIND_MATCH)
            .group_by(Match.external_id).all())
    return {str(e).lower(): (int(done), int(total)) for e, total, done in rows}


def add_note(db, kind: str, body: str) -> CoachNote:
    note = CoachNote(kind=_text(kind, "kind", 16), body=_text(body, "body"), active=True)
    db.add(note)
    db.commit()
    return note


def active_notes(db, kind: str) -> list[str]:
    return [body for (body,) in db.query(CoachNote.body).filter(CoachNote.kind == kind, CoachNote.active.is_(True))
            .order_by(CoachNote.id)]


def set_note_active(db, note_id: int, active: bool) -> bool:
    note = db.get(CoachNote, note_id)
    if note is None:
        return False
    note.active = active
    db.commit()
    return True


NOTE_LIMIT = 2000


def _clean_note(note: str | None) -> str | None:
    note = (note or "").strip() or None
    if note and len(note) > NOTE_LIMIT:
        raise ReportError(f"a note is at most {NOTE_LIMIT} characters")
    return note


def _point_of_match(db, match_id: int, point_id: int) -> CoachPoint:
    point = (db.query(CoachPoint).join(CoachReport, CoachPoint.report_id == CoachReport.id)
             .filter(CoachPoint.id == point_id, CoachReport.match_id == match_id).one_or_none())
    if point is None:
        raise LookupError(f"point {point_id} is not in a report of match {match_id}")
    return point


def _check_moment(point: CoachPoint, instance: int | None) -> None:
    raw = point.instances or []
    if instance is not None and not (0 <= instance < len(raw) and _usable(raw[instance])):
        raise ReportError(f"point {point.id} has no moment {instance}")


def _open_row(db, point_id: int, author_player_id: int, instance: int | None) -> CoachFeedback | None:
    at = CoachFeedback.instance_index.is_(None) if instance is None else CoachFeedback.instance_index == instance
    return (db.query(CoachFeedback)
            .filter(CoachFeedback.point_id == point_id, CoachFeedback.author_player_id == author_player_id, at,
                    CoachFeedback.handled_at.is_(None)).order_by(CoachFeedback.id.desc()).first())


def _put(db, point_id: int, author_player_id: int, instance: int | None, verdict: str | None, note: str | None,
         area_name: str | None = None, area_player_id: int | None = None, *, keep_verdict: bool = False) -> CoachFeedback:
    # One open row per author per point and moment: login has no password, so a second post replaces the first
    # instead of piling up on the page and in "Prompt out" (PR 132 review, finding 7). Handled rows are history.
    row = _open_row(db, point_id, author_player_id, instance)
    if row is None:
        row = CoachFeedback(point_id=point_id, author_player_id=author_player_id, instance_index=instance)
        db.add(row)
    row.note = note
    row.area_name = area_name
    row.area_player_id = area_player_id
    if not keep_verdict:
        row.verdict = verdict
    return row


def add_feedback(db, match_id: int, point_id: int, author_player_id: int, verdict: str | None, note: str | None,
                 instance: int | None = None) -> CoachFeedback:
    """One row: about the moment `instance` of the point, or (None) the point as a whole. A verdict, a note, or
    both; a moment's verdict is one of MOMENT_VERDICTS."""
    if verdict is not None and verdict not in (VERDICTS if instance is None else MOMENT_VERDICTS):
        raise ReportError(f"verdict must be one of {VERDICTS if instance is None else MOMENT_VERDICTS}")
    note = _clean_note(note)
    if verdict is None and note is None:
        raise ReportError("feedback needs a verdict or a note")
    point = _point_of_match(db, match_id, point_id)
    _check_moment(point, instance)
    row = _put(db, point_id, author_player_id, instance, verdict, note)
    db.commit()
    return row


def save_point_feedback(db, match_id: int, point_id: int, author_player_id: int,
                        moments: dict[int, FeedbackMoment], overall: str | None) -> None:
    """Save one point's verdicts, notes and area corrections. A blank submission clears that open row.

    An overall row from before migration 0025 keeps its verdict.
    """
    _save_feedback(db, _point_of_match(db, match_id, point_id), author_player_id, moments, overall, True)


def _save_feedback(db, point: CoachPoint, author_player_id: int, moments: dict[int, FeedbackMoment],
                   overall: str | None, allow_area: bool) -> None:
    point_id = point.id
    cleaned = {}
    eligible_players = None
    for instance, (verdict, note, area_name, area_player_id) in moments.items():
        _check_moment(point, instance)
        if verdict is not None and verdict not in MOMENT_VERDICTS:
            raise ReportError(f"verdict must be one of {MOMENT_VERDICTS}")
        if not allow_area and ((area_name or "").strip() or area_player_id is not None):
            raise ReportError("area corrections don't apply to trends")
        area_name = (area_name or "").strip() or None
        if area_name is not None:
            area_name = _text(area_name, "area name", 64)
        if area_player_id is not None:
            if eligible_players is None:
                match_id = db.query(CoachReport.match_id).filter(CoachReport.id == point.report_id).scalar()
                eligible_players = {pid for (pid,) in db.query(MatchPlayer.player_id).filter_by(match_id=match_id)}
            if type(area_player_id) is not int or area_player_id not in eligible_players:
                raise ReportError("choose a player in this match for the area correction")
        cleaned[instance] = (verdict, _clean_note(note), area_name, area_player_id if area_name is not None else None)
    entries = [*cleaned.items(), (None, (None, _clean_note(overall), None, None))]
    for instance, (verdict, note, area_name, area_player_id) in entries:
        if verdict is None and note is None and area_name is None:
            row = _open_row(db, point_id, author_player_id, instance)
            if row is not None and instance is None and row.verdict is not None:
                row.note = None                         # an old overall row: its verdict is not on the form
            elif row is not None:
                db.delete(row)
        else:
            _put(db, point_id, author_player_id, instance, verdict, note, area_name, area_player_id,
                 keep_verdict=instance is None)
    db.commit()


def report_of_point(db, point_id: int) -> CoachReport | None:
    return (db.query(CoachReport).join(CoachPoint, CoachPoint.report_id == CoachReport.id)
            .filter(CoachPoint.id == point_id).one_or_none())


def report_page_data(db, report_id: int) -> tuple[str, dict] | None:
    report = db.get(CoachReport, report_id)
    if report is None or report.match_id is None:
        return None
    replay = db.query(Replay).filter(Replay.match_id == report.match_id).one_or_none()
    if replay is None:
        return None
    data = page_data(db, replay, report.player_id, report.version)
    if data["report"] is None or data["report"]["id"] != report.id:
        return None
    return data["match_uuid"], data["report"]


def match_prompt_data(db, replay) -> tuple[list[dict], list[str]]:
    """For a whole match's "Prompt out": every report with open feedback, whatever its version, by player then
    version; and the names of the coached players who have none."""
    rows = (db.query(CoachReport.player_id, CoachReport.version)
            .join(CoachPoint, CoachPoint.report_id == CoachReport.id)
            .join(CoachFeedback, CoachFeedback.point_id == CoachPoint.id)
            .filter(CoachReport.match_id == replay.match_id, CoachReport.kind == KIND_MATCH,
                    CoachFeedback.handled_at.is_(None)).distinct().all())
    coached = coached_players(db, replay.match_id)
    order = {pid: i for i, (pid, _) in enumerate(coached)}
    reports = [page_data(db, replay, pid, version)["report"]
               for pid, version in sorted(rows, key=lambda row: (order[row[0]], row[1]))]
    return reports, [name for pid, name in coached if pid not in {p for p, _ in rows}]


def mark_handled(db, report_id: int) -> int:
    ids = [pid for (pid,) in db.query(CoachPoint.id).filter(CoachPoint.report_id == report_id)]
    if not ids:
        return 0
    count = (db.query(CoachFeedback).filter(CoachFeedback.point_id.in_(ids), CoachFeedback.handled_at.is_(None))
             .update({CoachFeedback.handled_at: datetime.now(timezone.utc)}, synchronize_session=False))
    db.commit()
    return count


def open_feedback(db) -> list[dict]:
    rows = (db.query(CoachReport.id, Replay.match_uuid, Player.display_name, func.count(CoachFeedback.id),
                     CoachReport.kind)
            .join(CoachPoint, CoachPoint.report_id == CoachReport.id)
            .join(CoachFeedback, CoachFeedback.point_id == CoachPoint.id)
            .join(Player, Player.id == CoachReport.player_id)
            .outerjoin(Replay, Replay.match_id == CoachReport.match_id)
            .filter(CoachFeedback.handled_at.is_(None))
            .group_by(CoachReport.id, Replay.match_uuid, Player.display_name, CoachReport.kind)
            .order_by(CoachReport.id).all())
    return [{"report_id": rid, "match_uuid": str(uuid).lower() if uuid else None, "player": name, "open": n,
             "kind": kind}
            for rid, uuid, name, n, kind in rows]


# ---- Trends: reports across several matches (migration 0039) -------------------------------------------------------

def coached_replays(db, player_id: int, limit: int | None = None) -> list[dict]:
    """The player's matches that have a linked replay and a match report for them, newest first."""
    reported = (db.query(CoachReport.id).filter(CoachReport.match_id == Match.id, CoachReport.player_id == player_id,
                                                CoachReport.kind == KIND_MATCH).exists())
    query = (db.query(Match.id, Replay.match_uuid, Match.played_at, Match.map_name)
             .join(Replay, Replay.match_id == Match.id)
             .filter(Replay.link_status == "linked", reported)
             .order_by(case((Match.played_at.is_(None), 1), else_=0), Match.played_at.desc(), Match.id.desc()))
    if limit is not None:
        query = query.limit(limit)
    return [{"match_id": mid, "uuid": str(uuid).lower(), "played_at": played, "map": map_name}
            for mid, uuid, played, map_name in query.all()]


def _swaps_for(db, match_id: int, player_id: int) -> dict[str, str]:
    roster = _match_players(db, match_id)
    team = roster.get(player_id, {}).get("team")
    return enemy_names.replacements((p["name"], p["agent"]) for p in roster.values() if p["team"] != team)


def trend_hints(db, player_id: int, match_ids) -> dict[int, list[dict]]:
    """Each match's latest single-match report's points, for the trend brief."""
    out: dict[int, list[dict]] = {}
    for match_id in match_ids:
        report = get_report(db, match_id, player_id)
        if report is None:
            out[match_id] = []
            continue
        # Only the columns used, so this runs on a database that is not yet at migration 0039.
        order = case((CoachPoint.polarity == "good", 0), else_=1)
        rows = (db.query(CoachPoint.id, CoachPoint.polarity, CoachPoint.theme, CoachPoint.title,
                         CoachPoint.instances)
                .filter(CoachPoint.report_id == report.id).order_by(order, CoachPoint.ordinal).all())
        feedback = _feedback_by_point(db, [p.id for p in rows])
        swaps = _swaps_for(db, match_id, player_id)
        hints = []
        for p in rows:
            found = feedback[p.id]
            wrong = [f for f in found if f["verdict"] == "wrong"]
            hints.append({
                "polarity": p.polarity, "theme": p.theme, "title": enemy_names.scrub(p.title, swaps),
                "moments": [{"round": raw["round"], "t": raw.get("t")}
                            for raw in (p.instances or []) if _usable(raw)],
                "judged_wrong": bool(wrong),
                "wrong_moments": sorted({f["instance"] for f in wrong if f["instance"] is not None})})
        out[match_id] = hints
    return out


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate_trend_payload(payload: dict) -> None:
    _text(payload.get("playbook_version"), "playbook_version", 32)
    _text(payload.get("model"), "model", 64)
    matches = payload.get("matches")
    if not isinstance(matches, list) or not matches or not all(isinstance(m, str) and m for m in matches):
        raise ReportError("matches must be a non-empty list of match uuids")
    if not isinstance(payload.get("points"), list):
        raise ReportError("points must be a list")
    for i, point in enumerate(payload["points"]):
        where = f"points[{i}]"
        if not isinstance(point, dict) or point.get("polarity") not in TREND_POLARITIES:
            raise ReportError(f"{where}.polarity must be one of {TREND_POLARITIES}")
        changed = point["polarity"] == "changed"
        if changed != (point.get("direction") is not None) or (changed and point["direction"] not in ("better", "worse")):
            raise ReportError(f"{where}.direction must be 'better' or 'worse' for a changed point, and absent otherwise")
        if changed:
            _text(point.get("measure"), f"{where}.measure", 48)
            values = point.get("measure_values")
            if not isinstance(values, list) or len(values) != len(matches) or not all(_number(v) for v in values):
                raise ReportError(f"{where}.measure_values must be a list of {len(matches)} numbers")
        _text(point.get("theme"), f"{where}.theme", 32)
        _text(point.get("title"), f"{where}.title", 160)
        _text(point.get("body"), f"{where}.body")
        if not isinstance(point.get("instances"), list):
            raise ReportError(f"{where}.instances must be a list")
        for j, instance in enumerate(point["instances"]):
            if not isinstance(instance, dict) or not isinstance(instance.get("round"), int):
                raise ReportError(f"{where}.instances[{j}].round must be a whole number")
            for key in ("t", "t1"):
                if instance.get(key) is not None and not _number(instance[key]):
                    raise ReportError(f"{where}.instances[{j}].{key} must be a number")
            if not isinstance(instance.get("match_uuid"), str) or instance["match_uuid"] not in matches:
                raise ReportError(f"{where}.instances[{j}].match_uuid must be one of the covered matches")


def store_trend_report(db, player_id: int, match_ids: list[int], payload: dict) -> CoachReport:
    validate_trend_payload(payload)
    if len(match_ids) != len(payload["matches"]) or len(set(match_ids)) != len(match_ids):
        raise ReportError("match_ids must be one distinct match for each of payload matches")
    latest = (db.query(func.max(CoachReport.version))
              .filter(CoachReport.player_id == player_id, CoachReport.kind == KIND_CROSS).scalar()) or 0
    report = CoachReport(match_id=None, player_id=player_id, kind=KIND_CROSS, version=latest + 1,
                         playbook_version=payload["playbook_version"].strip(), model=payload["model"].strip(),
                         data_gaps=payload.get("data_gaps") or {}, dropped_points=int(payload.get("dropped_points") or 0))
    db.add(report)
    db.flush()
    for position, match_id in enumerate(match_ids, 1):
        db.add(CoachReportMatch(report_id=report.id, match_id=match_id, position=position))
    ordinal = {polarity: 0 for polarity in TREND_POLARITIES}
    for point in payload["points"]:
        ordinal[point["polarity"]] += 1
        changed = point["polarity"] == "changed"
        db.add(CoachPoint(report_id=report.id, polarity=point["polarity"], ordinal=ordinal[point["polarity"]],
                          theme=point["theme"].strip(), title=point["title"].strip(), body=point["body"].strip(),
                          instances=point["instances"], direction=point["direction"] if changed else None,
                          measure=point["measure"].strip() if changed else None,
                          measure_values=point["measure_values"] if changed else None))
    db.commit()
    return report


def _trends(db, player_id: int):
    return db.query(CoachReport).filter(CoachReport.player_id == player_id, CoachReport.kind == KIND_CROSS)


def trend_versions(db, player_id: int) -> list[int]:
    return [v for (v,) in _trends(db, player_id).with_entities(CoachReport.version).order_by(CoachReport.version)]


def get_trend_report(db, player_id: int, version: int | None = None) -> CoachReport | None:
    query = _trends(db, player_id)
    if version is not None:
        exact = query.filter(CoachReport.version == version).one_or_none()
        if exact is not None:
            return exact
    return query.order_by(CoachReport.version.desc()).first()


def has_trend_report(db, player_id: int) -> bool:
    return coach_enabled() and db.query(_trends(db, player_id).exists()).scalar()


def _trend_points(db, report_id: int) -> list[CoachPoint]:
    order = case((CoachPoint.polarity == "good", 0), (CoachPoint.polarity == "improve", 1), else_=2)
    return db.query(CoachPoint).filter(CoachPoint.report_id == report_id).order_by(order, CoachPoint.ordinal).all()


def _covered(db, report_id: int, player_id: int) -> list[dict]:
    rows = (db.query(CoachReportMatch.position, CoachReportMatch.match_id, Replay.match_uuid, Match.map_name,
                     Match.played_at, Match.team1_rounds_won, Match.team2_rounds_won, MatchPlayer.team)
            .join(Match, Match.id == CoachReportMatch.match_id)
            .outerjoin(Replay, Replay.match_id == Match.id)
            .outerjoin(MatchPlayer, (MatchPlayer.match_id == Match.id) & (MatchPlayer.player_id == player_id))
            .filter(CoachReportMatch.report_id == report_id).order_by(CoachReportMatch.position).all())
    out = []
    for position, match_id, uuid, map_name, played, t1, t2, team in rows:
        mine, theirs = (t1, t2) if getattr(team, "value", team) == "team-1" else (t2, t1)
        out.append({"position": position, "match_id": match_id, "uuid": str(uuid).lower() if uuid else None,
                    "map": map_name, "played_at": played.strftime("%Y-%m-%d") if played else "",
                    "_played": played, "won": None if team is None else (mine or 0) > (theirs or 0)})
    return out


def _recover_unlinked_uuids(db, covered: list[dict], points) -> None:
    """A covered match whose replay was unlinked or re-linked has no uuid (the report stores match ids, not
    uuids). The instances still carry the uuid they were written with, so a uuid no covered match claims is
    paired with a covered match that has none: by the replay's own map when its row still exists, then by
    elimination. Fills `uuid` on the covered rows it can place; the rest stay None."""
    live = {m["uuid"] for m in covered if m["uuid"]}
    orphans: list[str] = []
    for p in points:
        for raw in (p.instances or []):
            uuid = str(raw.get("match_uuid") or "").lower() if isinstance(raw, dict) else ""
            if uuid and uuid not in live and uuid not in orphans:
                orphans.append(uuid)
    open_rows = [m for m in covered if not m["uuid"]]
    if not orphans or not open_rows:
        return
    maps = {str(u).lower(): name for u, name in
            db.query(Replay.match_uuid, Replay.map_name).filter(Replay.match_uuid.in_(orphans)).all()}
    options = {}
    for u in orphans:
        same_map = {m["match_id"] for m in open_rows if maps.get(u) == m["map"]}
        options[u] = same_map or {m["match_id"] for m in open_rows}
    by_id = {m["match_id"]: m for m in open_rows}
    changed = True
    while changed:
        changed = False
        for u, ids in options.items():
            if len(ids) == 1:
                (match_id,) = ids
                by_id[match_id]["uuid"] = u
                for other in options.values():
                    other.discard(match_id)
                options[u] = set()
                changed = True
                break


def trend_page_data(db, player, version: int | None, viewer_id: int | None = None) -> dict:
    data = {"player": {"id": player.id, "name": player.display_name}, "report": None}
    report = get_trend_report(db, player.id, version)
    if report is None:
        return data
    rows = _trend_points(db, report.id)
    feedback = _feedback_by_point(db, [p.id for p in rows])
    covered = _covered(db, report.id, player.id)
    _recover_unlinked_uuids(db, covered, rows)
    by_uuid = {m["uuid"]: m for m in covered if m["uuid"]}
    swaps_of = {m["match_id"]: _swaps_for(db, m["match_id"], player.id) for m in covered}
    union: dict[str, str] = {}
    for found in swaps_of.values():
        union.update(found)
    shown: dict[str, list[dict]] = {polarity: [] for polarity in TREND_POLARITIES}
    for p in rows:
        point = _point(p, feedback[p.id], viewer_id, union)
        seen_matches = set()
        for inst in point["instances"]:
            raw = p.instances[inst["index"]]
            uuid = str(raw.get("match_uuid") or "").lower()
            seen_matches.add(uuid)
            home = by_uuid.get(uuid)
            # A match the page could not place keeps the union scrub rather than none.
            inst["caption"] = enemy_names.scrub(str(raw.get("caption") or ""),
                                                swaps_of[home["match_id"]] if home else union)
            inst["match_uuid"] = uuid
            inst["map"] = home["map"] if home else None
            inst["href"] = f"/replays/{uuid}/coach?player={player.id}&round={inst['round']}" + (
                f"&t={inst['t']}" if inst["t"] is not None else "")
        point.update({"direction": p.direction, "measure": p.measure, "measure_values": p.measure_values,
                      "seen": {"matches": len(seen_matches), "of": len(covered), "moments": len(point["instances"])}})
        shown[p.polarity].append(point)
    newest = coached_replays(db, player.id, 1)
    played = [m["_played"] for m in covered if m["_played"] is not None]
    covered_ids = {m["match_id"] for m in covered}
    out_of_date = bool(newest) and newest[0]["match_id"] not in covered_ids and (
        not played or (newest[0]["played_at"] is not None and newest[0]["played_at"] > max(played)))
    data["report"] = {
        "id": report.id, "version": report.version, "versions": trend_versions(db, player.id),
        "playbook_version": report.playbook_version, "model": report.model,
        "created": report.created_at.strftime("%Y-%m-%d") if report.created_at else "",
        "matches": [{k: m[k] for k in ("position", "uuid", "map", "played_at", "won")} for m in covered],
        "out_of_date": out_of_date, "good": shown["good"], "improve": shown["improve"], "changed": shown["changed"]}
    return data


def save_trend_feedback(db, player_id: int, point_id: int, author_player_id: int,
                        moments: dict[int, FeedbackMoment], overall: str | None) -> None:
    point = (db.query(CoachPoint).join(CoachReport, CoachPoint.report_id == CoachReport.id)
             .filter(CoachPoint.id == point_id, CoachReport.kind == KIND_CROSS, CoachReport.player_id == player_id)
             .one_or_none())
    if point is None:
        raise LookupError(f"point {point_id} is not in a trend report of player {player_id}")
    _save_feedback(db, point, author_player_id, moments, overall, False)


def trend_prompt_data(db, report_id: int) -> dict | None:
    report = db.get(CoachReport, report_id)
    if report is None or report.kind != KIND_CROSS:
        return None
    player = db.get(Player, report.player_id)
    return trend_page_data(db, player, report.version)
