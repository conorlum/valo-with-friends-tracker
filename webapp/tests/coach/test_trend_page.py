"""The trends page (/players/<name>/coach): context, feedback, Prompt out, the rendered template, route
classification, the R12 pin and the player page link. Handlers are called directly, as test_coach_page.py does."""

from urllib.parse import quote

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.config import settings
from app.models import Player
from app.models.coach import CoachFeedback
from app.routers import coach as routes
from app.routers import players as players_router
from app.routers import replays as replays_router
from app.services import coach, site_health
from app.services.auth import SESSION_KEY
from app.templates import templates
from tests.coach.test_trend_store import build, trend_payload


def request(viewer=None, query=b""):
    session = {SESSION_KEY: viewer} if viewer is not None else {}
    return Request({"type": "http", "method": "GET", "path": "/", "headers": [], "session": session,
                    "query_string": query})


@pytest.fixture
def captured(monkeypatch):
    seen = {}
    monkeypatch.setattr(routes.templates, "TemplateResponse",
                        lambda req, name, context, **kw: seen.update(name=name, context=context) or seen)
    return seen


@pytest.fixture
def trends(db):
    ids, replays = build(db, 5)
    ids_of = [r.match_id for r in replays]
    one = coach.store_trend_report(db, ids[0], ids_of, trend_payload(replays))
    two = coach.store_trend_report(db, ids[0], ids_of, trend_payload(replays))
    name = db.get(Player, ids[0]).display_name
    return {"ids": ids, "replays": replays, "name": name, "one": one, "two": two}


def test_the_page_shows_the_latest_report_or_the_one_asked_for(db, trends, captured):
    routes.trend_page(request(), trends["name"], version=None, db=db)
    assert captured["name"] == "coach/trends.html"
    assert captured["context"]["trends"]["report"]["version"] == 2
    routes.trend_page(request(), trends["name"], version="1", db=db)
    assert captured["context"]["trends"]["report"]["version"] == 1
    routes.trend_page(request(), trends["name"], version="abc", db=db)
    assert captured["context"]["trends"]["report"]["version"] == 2
    assert captured["context"]["trends"]["can_feedback"] is False


def test_a_player_with_no_trend_report_gets_an_empty_page(db, captured):
    ids, _ = build(db, 5)
    name = db.get(Player, ids[0]).display_name
    routes.trend_page(request(), name, version=None, db=db)
    assert captured["context"]["trends"]["report"] is None
    html = templates.get_template("coach/trends.html").render(**captured["context"], request=request())
    assert "no trend report" in html.lower()


def test_demo_mode_is_a_404_on_every_trend_route(db, trends, monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", True)
    name = trends["name"]
    point_id = coach.trend_page_data(db, db.get(Player, trends["ids"][0]), None)["report"]["good"][0]["id"]
    for call in (lambda: routes.trend_page(request(), name, version=None, db=db),
                 lambda: routes.trend_prompt_out(name, report=str(trends["two"].id), db=db),
                 lambda: routes.post_trend_feedback(request(trends["ids"][1]), name, point_id,
                                                    form={"note": "x"}, db=db)):
        with pytest.raises(HTTPException) as caught:
            call()
        assert caught.value.status_code == 404


def test_feedback_logged_out_is_403_and_an_area_field_is_400(db, trends):
    name = trends["name"]
    point = coach.trend_page_data(db, db.get(Player, trends["ids"][0]), None)["report"]["good"][0]
    with pytest.raises(HTTPException) as caught:
        routes.post_trend_feedback(request(), name, point["id"], form={"note": "x"}, db=db)
    assert caught.value.status_code == 403
    with pytest.raises(HTTPException) as caught:
        routes.post_trend_feedback(request(trends["ids"][1]), name, point["id"],
                                   form={"area_0": "A Site", "area_player_0": str(trends["ids"][0])}, db=db)
    assert caught.value.status_code == 400
    assert db.query(CoachFeedback).count() == 0


def test_a_good_post_redirects_and_the_feedback_shows_on_the_next_page(db, trends, captured):
    name, viewer = trends["name"], trends["ids"][1]
    data = coach.trend_page_data(db, db.get(Player, trends["ids"][0]), 1)["report"]
    point = data["good"][0]
    response = routes.post_trend_feedback(
        request(viewer), name, point["id"],
        form={"verdict_0": "wrong", "note_0": "not so", "note": "overall words"}, db=db)
    assert response.status_code == 303
    assert response.headers["location"] == f"/players/{quote(name)}/coach?version=1"
    routes.trend_page(request(viewer), name, version="1", db=db)
    shown = captured["context"]["trends"]["report"]["good"][0]
    assert shown["disputed"] is True
    assert shown["instances"][0]["feedback"][0]["note"] == "not so"
    assert shown["feedback"][0]["note"] == "overall words"
    assert captured["context"]["trends"]["can_feedback"] is True


def test_feedback_on_another_players_point_is_404(db, trends):
    other = trends["ids"][1]
    ids = trends["ids"]
    coach.store_trend_report(db, other, [r.match_id for r in trends["replays"]], trend_payload(trends["replays"]))
    theirs = coach.trend_page_data(db, db.get(Player, other), None)["report"]["good"][0]["id"]
    with pytest.raises(HTTPException) as caught:
        routes.post_trend_feedback(request(ids[2]), trends["name"], theirs, form={"note": "x"}, db=db)
    assert caught.value.status_code == 404


def test_prompt_out_holds_every_moment_feedback_and_a_snapshot_command_per_match(db, trends):
    name, viewer = trends["name"], trends["ids"][1]
    point = coach.trend_page_data(db, db.get(Player, trends["ids"][0]), None)["report"]["good"][0]
    coach.save_trend_feedback(db, trends["ids"][0], point["id"], viewer,
                              {0: ("wrong", "he <b>never</b> did", "", None)}, "all </feedback> bad")
    text = routes.trend_prompt_out(name, report=str(trends["two"].id), db=db).body.decode()
    uuids = [str(r.match_uuid).lower() for r in trends["replays"]]
    assert f"match {uuids[0]}" in text and f"match {uuids[2]}" in text and f"match {uuids[1]}" in text
    assert "round 1 at 0:10" in text and "round 3 at 0:05" in text and "round 2 (no time)" in text
    assert '<feedback point="' in text and "he &lt;b&gt;never&lt;/b&gt; did" in text
    assert "all &lt;/feedback&gt; bad" in text
    for covered_with_moment in (uuids[0], uuids[1], uuids[2]):
        assert f"coach_snapshot.py {covered_with_moment}" in text
    for without in (uuids[3], uuids[4]):
        assert f"coach_snapshot.py {without}" not in text
    assert f"--report {trends['two'].id}" in text


def test_prompt_out_for_another_players_or_a_match_report_is_404(db, trends):
    other = coach.store_trend_report(db, trends["ids"][1], [r.match_id for r in trends["replays"]],
                                     trend_payload(trends["replays"]))
    for report in (str(other.id), "abc", "99999"):
        with pytest.raises(HTTPException) as caught:
            routes.trend_prompt_out(trends["name"], report=report, db=db)
        assert caught.value.status_code == 404
    with pytest.raises(HTTPException) as caught:
        routes.trend_prompt_out(trends["name"], report=None, db=db)
    assert caught.value.status_code == 404


def test_the_template_renders_links_computed_counts_values_and_no_area_input(db, trends):
    viewer = trends["ids"][1]
    data = coach.trend_page_data(db, db.get(Player, trends["ids"][0]), None, viewer)
    context = {"request": request(viewer), "trends": {**data, "can_feedback": True}}
    html = templates.get_template("coach/trends.html").render(**context)
    report = data["report"]
    uuids = [m["uuid"] for m in report["matches"]]
    pid = trends["ids"][0]
    assert f'href="/replays/{uuids[0]}/coach?player={pid}&amp;round=1&amp;t=10.0"' in html
    assert f'href="/replays/{uuids[2]}/coach?player={pid}&amp;round=3&amp;t=5.5"' in html
    assert f'href="/replays/{uuids[0]}/coach?player={pid}"' in html           # a covered match
    assert "seen in 2 of 5 matches, 3 moments" in html                          # the body has no count phrase
    assert "Recurring strengths" in html and "To improve" in html and "Changed" in html
    assert "Better" in html or "better" in html
    assert html.count("1</span>") >= 5 or "1 1 1 1 1" in " ".join(html.split())    # one value per match
    assert 'name="area' not in html and "Area should be" not in html
    assert 'name="verdict_0"' in html and 'name="note"' in html
    assert f'/players/{trends["name"]}/coach/prompt?report={report["id"]}' in html.replace("%23", "#")


def test_model_text_is_escaped(db, trends):
    point = coach.trend_page_data(db, db.get(Player, trends["ids"][0]), None)["report"]["good"][0]
    from app.models.coach import CoachPoint
    row = db.get(CoachPoint, point["id"])
    row.title = "<script>alert(1)</script>"
    db.commit()
    data = coach.trend_page_data(db, db.get(Player, trends["ids"][0]), None)
    html = templates.get_template("coach/trends.html").render(request=request(),
                                                              trends={**data, "can_feedback": False})
    assert "<script>alert(1)" not in html and "&lt;script&gt;" in html


def test_both_new_get_routes_are_classified():
    assert site_health.PAGE_ROUTES["/players/{display_name}/coach"] == "page"
    assert site_health.PAGE_ROUTES["/players/{display_name}/coach/prompt"] == "not_page"


def test_the_coach_page_opens_at_a_round_and_second(db, world, monkeypatch, captured):
    replay, ids = world
    stub = {"match": {"rounds": [1, 2, 3], "linked": False, "asset": None, "external_id": "x"}, "players": {}}
    monkeypatch.setattr(replays_router.replay_service, "page_context", lambda db, replay: stub)
    asked = request(query=b"round=2&t=12.5")
    context = replays_router.viewer_context(asked, db, replay)
    assert context["start_round"] == 2 and context["start_t"] == 12.5
    routes.coach_page(asked, str(replay.match_uuid), player=None, version=None, db=db)
    assert captured["context"]["start_round"] == 2 and captured["context"]["start_t"] == 12.5


def test_trend_prompt_out_feedback_blocks_carry_the_moments_match(db, trends):
    viewer = trends["ids"][1]
    point = coach.trend_page_data(db, db.get(Player, trends["ids"][0]), None)["report"]["good"][0]
    coach.save_trend_feedback(db, trends["ids"][0], point["id"], viewer,
                              {0: ("wrong", "no", "", None), 2: ("right", "yes", "", None)}, "overall")
    text = routes.trend_prompt_out(trends["name"], report=str(trends["two"].id), db=db).body.decode()
    uuids = [str(r.match_uuid).lower() for r in trends["replays"]]
    assert f'moment="1" round="1" t="10.0" match="{uuids[0]}"' in text
    assert f'moment="3" round="3" t="5.5" match="{uuids[2]}"' in text
    overall = [line for line in text.splitlines() if line.startswith("<feedback") and 'moment="' not in line]
    assert overall and all("match=" not in line for line in overall)


def test_the_single_match_prompt_out_has_no_match_attribute():
    from app.coach import prompt
    report = {"id": 1, "version": 1, "playbook_version": "1", "player_name": "A#1", "data_gaps": {},
              "good": [{"id": 5, "title": "T", "theme": "x", "body": "B", "feedback": [], "instances": [
                  {"round": 1, "t": 2.0, "caption": "c", "feedback": [
                      {"author": "z", "verdict": "wrong", "note": "n"}]}]}], "improve": []}
    assert "match=" not in prompt.prompt_out("u", report)


class _Spy:
    def __init__(self):
        self.contexts = []

    def TemplateResponse(self, request, name, context):
        self.contexts.append(context)
        return object()


def test_the_player_page_knows_whether_a_trend_report_exists(db, trends, monkeypatch):
    seen = {}

    def fake_build(db_, player, **kw):
        return {"page_player": player}, (None, False)

    monkeypatch.setattr(players_router, "_player_and_cached_views",
                        lambda db_, name, scope, accounts, flt: (db_.get(Player, trends["ids"][0]), None,
                                                                 type("V", (), {"members": []})(), None))
    monkeypatch.setattr(players_router, "_build_profile_context", fake_build)
    spy = _Spy()
    monkeypatch.setattr(players_router, "templates", spy)
    players_router.player_detail(request(), trends["name"], db=db)
    assert spy.contexts[-1]["has_coach_trends"] is True
    other = db.get(Player, trends["ids"][3])
    monkeypatch.setattr(players_router, "_player_and_cached_views",
                        lambda db_, name, scope, accounts, flt: (other, None, type("V", (), {"members": []})(), None))
    players_router.player_detail(request(), other.display_name, db=db)
    assert spy.contexts[-1]["has_coach_trends"] is False
    monkeypatch.setattr(players_router.coach_service, "has_trend_report",
                        lambda *a: (_ for _ in ()).throw(RuntimeError("no table")))
    players_router.player_detail(request(), other.display_name, db=db)
    assert spy.contexts[-1]["has_coach_trends"] is False
    assert seen == {}


@pytest.mark.parametrize("fails", [False, True])
def test_the_trend_check_runs_inside_the_profile_contexts_extra_work(db, trends, monkeypatch, fails):
    """One batch with the profile's other queries: the check happens while _build_profile_context runs its
    extra work, not afterwards on the request thread; an error there still gives False."""
    events = []
    real = coach.has_trend_report

    def spy_check(db_, player_id):
        events.append("trend check")
        if fails:
            raise RuntimeError("no table")
        return real(db_, player_id)

    def fake_build(db_, player, extra_work=None, **kw):
        events.append("build start")
        extra = extra_work()
        events.append("build end")
        return {"page_player": player}, extra

    monkeypatch.setattr(players_router, "_player_and_cached_views",
                        lambda db_, name, scope, accounts, flt: (db_.get(Player, trends["ids"][0]), None,
                                                                 type("V", (), {"members": []})(), None))
    monkeypatch.setattr(players_router, "_build_profile_context", fake_build)
    monkeypatch.setattr(players_router.coach_service, "has_trend_report", spy_check)
    spy = _Spy()
    monkeypatch.setattr(players_router, "templates", spy)
    players_router.player_detail(request(), trends["name"], db=db)
    assert events == ["build start", "trend check", "build end"]
    assert spy.contexts[-1]["has_coach_trends"] is (False if fails else True)
