"""The coaching page: the replay viewer with a coach panel (docs/superpowers/specs/2026-10-12-ai-coach-design.md).

    GET /replays/{match_uuid}/coach?player=<player id>&version=<n>

A linked replay only; 404 in demo mode. A match with no report renders the viewer with an empty panel."""

from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.coach import prompt as coach_prompt

from app.db import get_db
from app.routers.replays import UUID_SHAPE, viewer_context
from app.services import coach as coach_service
from app.services.auth import get_current_player
from app.services import replays as replay_service
from app.services.players import get_player_or_404
from app.templates import templates

router = APIRouter(tags=["coach"])


def _whole(value) -> int | None:
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        return None
    try:
        return int(value)
    except ValueError:
        return None


def linked_replay_or_404(db: Session, match_uuid: str):
    if not coach_service.coach_enabled() or not UUID_SHAPE.match(match_uuid):
        raise HTTPException(status_code=404)
    replay = replay_service.find_replay(db, match_uuid)
    if replay is None or replay.match_id is None or replay.link_status != "linked":
        raise HTTPException(status_code=404)
    return replay


@router.get("/replays/{match_uuid}/coach")
def coach_page(request: Request, match_uuid: str, player: str | None = None, version: str | None = None,
               db: Session = Depends(get_db)):
    replay = linked_replay_or_404(db, match_uuid)
    context = viewer_context(request, db, replay)
    viewer = get_current_player(request, db)
    context["coach"] = coach_service.page_data(db, replay, _whole(player), _whole(version),
                                               viewer.id if viewer is not None else None)
    context["coach"]["can_feedback"] = viewer is not None
    return templates.TemplateResponse(request, "replays/replay.html", context)


@router.get("/replays/{match_uuid}/coach/prompt")
def prompt_out(match_uuid: str, report: str | None = None, db: Session = Depends(get_db)):
    replay = linked_replay_or_404(db, match_uuid)
    if report is None:      # no report named: the whole match, every report with open feedback
        reports, quiet = coach_service.match_prompt_data(db, replay)
        return PlainTextResponse(coach_prompt.prompt_out_match(str(replay.match_uuid).lower(), reports, quiet))
    report_id = _whole(report)
    found = coach_service.report_page_data(db, report_id) if report_id is not None else None
    if found is None or found[0] != str(replay.match_uuid).lower():
        raise HTTPException(status_code=404)
    return PlainTextResponse(coach_prompt.prompt_out(found[0], found[1]))


async def feedback_form(request: Request) -> dict[str, str]:
    """The point's form (replays/_coach_points.html): its fields are named per moment, so they are read whole."""
    return {key: value for key, value in (await request.form()).items() if isinstance(value, str)}


def parse_feedback_form(form: dict[str, str]) -> tuple[dict[int, coach_service.FeedbackMoment], str]:
    """The verdict, note and area correction for each moment, plus the overall note."""
    moments: dict[int, coach_service.FeedbackMoment] = {}
    for key in form:
        name, _, index = key.rpartition("_")
        instance = _whole(index)
        if name not in ("verdict", "note", "area", "area_player") or instance is None or instance in moments:
            continue
        raw_player = form.get(f"area_player_{index}")
        player_id = _whole(raw_player)
        if raw_player and player_id is None:
            raise coach_service.ReportError("choose a player in this match for the area correction")
        moments[instance] = (form.get(f"verdict_{index}") or None, form.get(f"note_{index}", ""),
                             form.get(f"area_{index}", ""), player_id)
    return moments, form.get("note", "")


@router.post("/replays/{match_uuid}/coach/points/{point_id}/feedback")
def post_feedback(request: Request, match_uuid: str, point_id: int, form: dict = Depends(feedback_form),
                  db: Session = Depends(get_db)):
    replay = linked_replay_or_404(db, match_uuid)
    viewer = get_current_player(request, db)
    if viewer is None:
        raise HTTPException(status_code=403, detail="Log in to give feedback")
    try:
        moments, overall = parse_feedback_form(form)
        coach_service.save_point_feedback(db, replay.match_id, point_id, viewer.id, moments, overall)
    except LookupError:
        raise HTTPException(status_code=404) from None
    except coach_service.ReportError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    report = coach_service.report_of_point(db, point_id)
    return RedirectResponse(f"/replays/{str(replay.match_uuid).lower()}/coach?player={report.player_id}"
                            f"&version={report.version}", status_code=303)


# ---- the trends page: one player across their coached matches (D8) ----

def _trend_player_or_404(db: Session, display_name: str):
    if not coach_service.coach_enabled():
        raise HTTPException(status_code=404)
    return get_player_or_404(db, display_name)


@router.get("/players/{display_name}/coach")
def trend_page(request: Request, display_name: str, version: str | None = None, db: Session = Depends(get_db)):
    player = _trend_player_or_404(db, display_name)
    viewer = get_current_player(request, db)
    data = coach_service.trend_page_data(db, player, _whole(version), viewer.id if viewer is not None else None)
    data["can_feedback"] = viewer is not None
    return templates.TemplateResponse(request, "coach/trends.html", {"trends": data})


@router.get("/players/{display_name}/coach/prompt")
def trend_prompt_out(display_name: str, report: str | None = None, db: Session = Depends(get_db)):
    player = _trend_player_or_404(db, display_name)
    report_id = _whole(report)
    data = coach_service.trend_prompt_data(db, report_id) if report_id is not None else None
    if data is None or data["player"]["id"] != player.id or data["report"] is None:
        raise HTTPException(status_code=404)
    return PlainTextResponse(coach_prompt.trend_prompt_out(player.display_name, data["report"]))


@router.post("/players/{display_name}/coach/points/{point_id}/feedback")
def post_trend_feedback(request: Request, display_name: str, point_id: int, form: dict = Depends(feedback_form),
                        db: Session = Depends(get_db)):
    player = _trend_player_or_404(db, display_name)
    viewer = get_current_player(request, db)
    if viewer is None:
        raise HTTPException(status_code=403, detail="Log in to give feedback")
    try:
        moments, overall = parse_feedback_form(form)
        coach_service.save_trend_feedback(db, player.id, point_id, viewer.id, moments, overall)
    except LookupError:
        raise HTTPException(status_code=404) from None
    except coach_service.ReportError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    report = coach_service.report_of_point(db, point_id)
    return RedirectResponse(f"/players/{quote(player.display_name)}/coach?version={report.version}", status_code=303)
