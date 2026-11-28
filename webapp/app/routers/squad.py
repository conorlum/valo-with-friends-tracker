from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.openings import model as opening_model
from app.services import circle, openings_page
from app.services.auth import get_current_player
from app.services.recent_match_rows import build_recent_match_rows
from app.services.squad import get_squad_overview
from app.templates import templates

router = APIRouter(prefix="/squad", tags=["squad"])

RECENT_MATCH_LIMIT = 30


@router.get("")
def squad_page(request: Request, db: Session = Depends(get_db)):
    current_player = get_current_player(request, db)
    if current_player is None:
        return RedirectResponse(url="/login", status_code=303)
    overview = get_squad_overview(db, current_player.id, match_limit=RECENT_MATCH_LIMIT)
    recent_rows = build_recent_match_rows(db, current_player.id, overview.form.recent)
    return templates.TemplateResponse(
        request, "squad/detail.html", {"overview": overview, "scope": "recent", "recent_rows": recent_rows}
    )


@router.get("/openings")
def squad_openings_fragment(request: Request, db: Session = Depends(get_db)):
    """The squad's Openings section, loaded after the page (htmx). Never on the demo."""
    current_player = get_current_player(request, db)
    if current_player is None:
        return RedirectResponse(url="/login", status_code=303)
    if settings.demo_mode:
        raise HTTPException(status_code=404)
    payload = openings_page.team_payload(
        db, circle.own_account_ids(db, current_player.id), circle.circle_ids(db, current_player.id))
    return templates.TemplateResponse(request, "squad/_openings.html", {
        "cells": payload["cells"], "min_rounds": opening_model.MIN_ROUNDS, "min_matches": opening_model.MIN_MATCHES,
    })


@router.get("/career")
def squad_career_fragment(request: Request, db: Session = Depends(get_db)):
    current_player = get_current_player(request, db)
    if current_player is None:
        return RedirectResponse(url="/login", status_code=303)
    overview = get_squad_overview(db, current_player.id, match_limit=None)
    recent_rows = build_recent_match_rows(db, current_player.id, overview.form.recent)
    return templates.TemplateResponse(
        request, "squad/_squad_sections.html", {"overview": overview, "scope": "career", "recent_rows": recent_rows}
    )
