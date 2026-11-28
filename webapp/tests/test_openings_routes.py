"""The Openings fragments on the player page and /squad: routes, demo gating and the templates.

Routes are called directly with a hand-built Request (no TestClient), like tests/test_account_groups_routes.py.
The page data (`openings_page`) has its own tests; here it is replaced by hand-built payloads.
"""
import pytest
from fastapi import HTTPException

from app.routers import players as players_router
from app.routers import squad as squad_router
from app.services import openings_page
from tests.test_account_groups import db  # noqa: F401  (a fixture)
from tests.test_account_groups_routes import _body, _demo, _group, _request, site  # noqa: F401

UUID = "11111111-2222-3333-4444-555555555555"
LINK = f"/replays/{UUID}?round=7"
MATTERS = {"win": {"diff": 0.12, "lo": 0.01, "hi": 0.2, "n_split": 20, "n_other": 30, "clear": True},
           "duel": {"diff": -0.05, "lo": -0.2, "hi": 0.1, "n_split": 20, "n_other": 30, "clear": False},
           "impact": None}


def _eligible():
    return {"asset_key": "Ascent", "side": "attack", "rounds": 80, "matches": 9, "eligible": True,
            "map": "Ascent", "layout": "Original layout",
            "openers": [{"label": "mid", "share": 0.6, "n": 48, "links": [LINK]},
                        {"label": "long", "share": 0.4, "n": 32, "links": []}],
            "b_top1": 0.61, "b_lo": 0.5, "b_hi": 0.7, "a_top1": 0.55, "b_top2": 0.8, "a_top2": 0.75,
            "b_logloss": 0.9, "a_logloss": 1.0, "b_brier": 0.5, "a_brier": 0.55, "entropy_bits": 1.23,
            "median_contact_t": 14.5, "median_util_casts": 2.0,
            "matters": {"usual": MATTERS, "called": MATTERS}}


def _ineligible():
    return {"asset_key": "Bind", "side": "defense", "rounds": 12, "matches": 2, "eligible": False,
            "map": "Bind", "layout": "Original layout", "openers": []}


def _team_eligible():
    return {"asset_key": "Ascent", "side": "attack", "rounds": 80, "matches": 9, "eligible": True,
            "map": "Ascent", "layout": "Original layout",
            "defaults": [{"label": "A main", "n": 40}, {"label": "mid", "n": 25}, {"label": "B main", "n": 10},
                         {"label": "never shown 4th", "n": 5}],
            "repeat_share": 0.5, "b_top1": 0.62, "b_lo": 0.5, "b_hi": 0.72, "a_top1": 0.5, "b_top2": 0.8,
            "a_top2": 0.7, "b_logloss": 0.9, "a_logloss": 1.0, "b_brier": 0.5, "a_brier": 0.55,
            "friends_called": 30, "friends_predicted": 50, "called_per_round": 0.6, "ahead_share": 0.45,
            "ahead": {"n": 30, "rate": 0.7, "lo": 0.5, "hi": 0.85},
            "behind": {"n": 40, "rate": 0.4, "lo": 0.25, "hi": 0.55}}


@pytest.fixture
def seen(monkeypatch):
    calls = {}

    def person(db, player_ids):
        calls["person"] = set(player_ids)
        return {"cells": [_eligible(), _ineligible()]}

    def team(db, viewer_ids, circle_ids):
        calls["team"] = (set(viewer_ids), set(circle_ids))
        return {"cells": [_team_eligible(), _ineligible()]}

    monkeypatch.setattr(openings_page, "person_payload", person)
    monkeypatch.setattr(openings_page, "team_payload", team)
    return calls


def _player_fragment(main, **kw):
    return players_router.player_openings_fragment(_request(main), "main#1", **kw)


def test_player_fragment_shows_eligible_and_floor_cells(site, seen):
    main, _, _ = _group(site)
    html = _body(_player_fragment(main, db=site))
    assert "Ascent" in html and "mid" in html and "long" in html
    assert "Called right 61%" in html
    assert "95% CI 50-70%" in html
    assert "always-usual guess 55%" in html
    assert "1.23" in html
    assert LINK in html
    assert "Not enough rounds yet (30 from 4 matches)" in html
    assert seen["person"] == {main.id}


def test_player_fragment_signs_differences_and_says_no_clear_difference(site, seen):
    main, _, _ = _group(site)
    html = _body(_player_fragment(main, db=site))
    assert "+12" in html
    assert "no clear difference" in html


def test_accounts_all_uses_every_account(site, seen):
    main, alt, sub = _group(site)
    _player_fragment(main, accounts="all", db=site)
    assert seen["person"] == {main.id, alt.id, sub.id}


def test_filter_shows_the_note_and_unfiltered_data(site, seen):
    main, _, _ = _group(site)
    html = _body(_player_fragment(main, filter="role:duelist", db=site))
    assert "The role/agent filter doesn&#39;t apply to openings yet." in html or \
        "The role/agent filter doesn't apply to openings yet." in html
    assert "Called right 61%" in html
    assert "doesn" not in _body(_player_fragment(main, db=site))


def test_demo_fragments_404_and_pages_have_no_placeholders(site, seen, monkeypatch):
    main, _, _ = _group(site)
    page = _body(players_router.player_detail(_request(main), "main#1", db=site))
    assert "openings-section" in page
    squad = _body(squad_router.squad_page(_request(main, "/squad"), db=site))
    assert "/squad/openings" in squad

    _demo(monkeypatch)
    with pytest.raises(HTTPException) as err:
        _player_fragment(main, db=site)
    assert err.value.status_code == 404
    with pytest.raises(HTTPException) as err:
        squad_router.squad_openings_fragment(_request(main, "/squad/openings"), db=site)
    assert err.value.status_code == 404
    assert "openings-section" not in _body(players_router.player_detail(_request(main), "main#1", db=site))
    assert "/squad/openings" not in _body(squad_router.squad_page(_request(main, "/squad"), db=site))


def test_demo_fragments_404_before_the_login_check(site, seen, monkeypatch):
    _demo(monkeypatch)
    with pytest.raises(HTTPException) as err:
        squad_router.squad_openings_fragment(_request(None, "/squad/openings"), db=site)
    assert err.value.status_code == 404
    main, _, _ = _group(site)
    with pytest.raises(HTTPException) as err:
        players_router.player_openings_fragment(_request(None), "main#1", db=site)
    assert err.value.status_code == 404


def test_squad_fragment_logged_out_redirects_to_login(site, seen):
    response = squad_router.squad_openings_fragment(_request(None, "/squad/openings"), db=site)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_squad_fragment_content_and_circle_ids(site, seen):
    main, alt, sub = _group(site)
    html = _body(squad_router.squad_openings_fragment(_request(main, "/squad/openings"), db=site))
    assert seen["team"][0] == {main.id, alt.id, sub.id}
    assert {main.id, alt.id, sub.id} <= seen["team"][1]
    assert "A main" in html and "40" in html and "mid" in html and "B main" in html
    assert "never shown 4th" not in html
    assert "Called right 62%" in html
    assert "Ahead on map control" not in html and "data-control" not in html
    assert "Not enough rounds yet (30 from 4 matches)" in html


def test_squad_html_names_no_one_outside_the_circle(site, seen):
    from app.models import Player

    main, _, _ = _group(site)
    site.add(Player(display_name="stranger#9"))
    site.commit()
    html = _body(squad_router.squad_openings_fragment(_request(main, "/squad/openings"), db=site))
    assert "stranger" not in html
    assert "main#1" not in html


def test_a_missing_ci_still_renders(site, seen, monkeypatch):
    main, _, _ = _group(site)
    person = _eligible()
    person["b_lo"] = person["b_hi"] = None
    team = _team_eligible()
    team["b_lo"] = team["b_hi"] = None
    monkeypatch.setattr(openings_page, "person_payload", lambda db, ids: {"cells": [person]})
    monkeypatch.setattr(openings_page, "team_payload", lambda db, v, c: {"cells": [team]})
    html = _body(_player_fragment(main, db=site))
    assert "Called right 61%" in html and "95% CI 50" not in html
    html = _body(squad_router.squad_openings_fragment(_request(main, "/squad/openings"), db=site))
    assert "Called right 62%" in html and "95% CI" not in html
    assert "Ahead on map control" not in html and "data-control" not in html


def test_example_links_use_the_replay_round_format(site, seen):
    main, _, _ = _group(site)
    html = _body(_player_fragment(main, db=site))
    assert f'href="/replays/{UUID}?round=7"' in html
