"""W7: the /control-value pages and cells.json, on SQLite with a stored build seeded from a small product.

Routes are called directly with a hand-built Request, like tests/postplant/test_postplant_page.py. The page only
reads the stored build (R16): `_current` (the live corpus key) is patched to a key the test controls."""
import json
import re
import zlib

import numpy as np
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

from app.coach import areas
from app.config import settings
from app.controlvalue import values
from app.db import Base
from app.models import Player
from app.models.control_value import ControlValueBuild, ControlValueBuildCells
from app.replays import layouts
from app.routers import control_value as router
from app.services import control_value_store as store
from app.services.auth import SESSION_KEY, get_current_player
from app.templates import templates

KEY = layouts.layout_for("Ascent", "release-13.08").layout.asset_key
STORED = "key-1"
WALK = list(range(30))
CALLOUTS = {KEY: [{"name": "X", "u": 400, "v": 40, "super": "A"}, {"name": "Y", "u": 1500, "v": 40, "super": "A"},
                  {"name": "Z", "u": 2500, "v": 40, "super": "A"}]}


def _area(value, lo, hi, label, n=12, share=0.4):
    return {"value": value, "lo": lo, "hi": hi, "n_held": n, "n_other": n + 3, "label": label,
            "contested_share": share}


AREAS = {
    "X": _area(8.0, 3.0, 13.0, "value"),
    "Y": _area(0.4, -1.0, 1.5, "no_gain"),
    "Z": _area(None, None, None, "no_data", n=2),
    "W": _area(1.0, -2.0, 6.0, "unclear"),
}


def _contest(n, won, n_rounds, matches, label, value=None, lo=None, hi=None):
    return {"n": n, "won": won, "unresolved": 0, "n_rounds": n_rounds, "matches": matches, "label": label,
            "value": value, "lo": lo, "hi": hi}


CONTESTS = {
    "X": _contest(15, 12, 12, 4, "value", 5.2, 1.0, 9.0),
    "Y": _contest(3, 1, 1, 1, "no_data"),
    "Z": _contest(30, 20, 14, 5, "no_gain", 0.4, -1.0, 1.5),
    "W": _contest(30, 20, 14, 5, "unclear", 2.0, -2.0, 6.0),
}


def _meta():
    side = {"any": AREAS, "pre:0": AREAS, "post:0": AREAS}
    return {"version": 1, "rounds": 40, "matches": 7, "left_out_uncovered": 3, "left_out_no_winner": 2,
            "walk": WALK, "areas_list": sorted(AREAS),
            "windows": [{"key": "pre:0", "label": "0-5 s", "n_rounds": 30},
                        {"key": "post:0", "label": "Post-plant 0-5 s", "n_rounds": 20}],
            "areas": {"attack": side, "defense": side}, "contests": {"attack": CONTESTS, "defense": {}},
            "map_check": {"attack": {"note": "areas do not improve out-of-fold prediction"},
                          "defense": {"note": "areas improve out-of-fold prediction"}}}


def _slice():
    piece = values._empty(len(WALK))
    piece["value"][:5] = 12.0
    piece["value"][5:10] = -20.0
    piece["lo"][:10] = np.nan
    piece["hi"][:10] = 14.0
    piece["n_held"][:] = 7
    piece["label"][:5] = 3
    piece["label"][5:10] = 2
    return piece


@pytest.fixture
def env(tmp_path, monkeypatch):
    eng = create_engine("sqlite:///" + str(tmp_path / "cvp.sqlite"))
    Base.metadata.create_all(eng, tables=[t.__table__ for t in (Player, ControlValueBuild, ControlValueBuildCells)])
    store.clear_cache()
    state = {"current": STORED}
    monkeypatch.setattr(areas, "load_painted", lambda key, *a, **k: None)
    monkeypatch.setattr(areas, "_table", lambda: CALLOUTS)
    monkeypatch.setattr(store, "_current", lambda db, key: (state["current"], []))
    with sessionmaker(bind=eng)() as session:
        monkeypatch.setattr(templates, "context_processors",
                            [lambda request: {"current_player": get_current_player(request, session)}])
        session.add(ControlValueBuild(asset_key=KEY, key=STORED, version=1,
                                      meta=zlib.compress(json.dumps(_meta()).encode())))
        session.flush()
        for side in ("attack", "defense"):
            for window in ("any", "pre:0", "post:0"):
                session.add(ControlValueBuildCells(asset_key=KEY, side=side, window_key=window,
                                                   data=values.pack_slice(_slice())))
        session.commit()
        session.state = state
        yield session
    store.clear_cache()
    eng.dispose()


def _request(player=None, path="/control-value", query=b""):
    session = {SESSION_KEY: player.id} if player is not None else {}
    return Request({"type": "http", "method": "GET", "path": path, "query_string": query, "headers": [],
                    "scheme": "http", "server": ("testserver", 80), "session": session})


def _map(db, query=b"", player=None):
    return router.control_value_map(_request(player, query=query), "Ascent", db=db).body.decode()


def _body(page):
    return re.sub(r"<nav>.*?</nav>", "", page, flags=re.S)


def _row(page, area):
    found = re.search(rf'<tr data-area="{area}".*?</tr>', page, flags=re.S)
    return found.group(0) if found else None


def test_index_lists_the_seeded_map(env):
    page = router.control_value_index(_request(), db=env).body.decode()
    assert "Ascent" in page and "40" in page and "7" in page and "/control-value/Ascent" in page
    assert "no build yet" not in page


def test_index_says_no_build_yet_without_one(env):
    env.query(ControlValueBuild).delete()
    env.commit()
    assert "no build yet" in router.control_value_index(_request(), db=env).body.decode()


def test_map_page_has_both_sides_the_caveat_and_never_causes(env):
    page = _map(env)
    assert router.CAVEAT in page and "goes with" in page
    assert "causes" not in page.lower()
    assert "side=attack" in page and "side=defense" in page
    assert 'data-cells-url="/control-value/Ascent/cells.json' in page
    assert "<canvas" in page and "left out" in _body(page).lower()
    assert "areas do not improve out-of-fold prediction" in page          # the attack side's map check


def test_labels_are_the_r12_wording_and_values_are_signed(env):
    page = _map(env)
    assert "no gain for this area" in _row(page, "Y")
    assert "data doesn&#39;t support this yet" in _row(page, "Z") or "data doesn't support this yet" in _row(page, "Z")
    assert "not clear yet" in _row(page, "W")
    x = _row(page, "X")
    assert "+8.0" in x and "+3.0 to +13.0" in x and "n=12" in x
    assert "no gain" not in x and "not clear" not in x


def _contest_cell(row):
    return re.findall(r"<td[^>]*>(.*?)</td>", row, flags=re.S)[6].replace("&#39;", "'")


def test_contests_column_says_it_is_for_the_whole_round(env):
    assert "Contests (whole round)" in _map(env)


def test_contests_cell_shows_counts_then_points_with_interval_and_its_own_n(env):
    cell = _contest_cell(_row(_map(env), "X"))
    assert "won 12 of 15" in cell and "+5.2 pts" in cell and "+1.0 to +9.0" in cell and "n=12 rounds" in cell


def test_contests_cell_never_shows_a_bare_figure_without_support(env):
    cell = _contest_cell(_row(_map(env), "Y"))
    assert "won 1 of 3" in cell and "data doesn't support this yet" in cell
    assert "pts" not in cell and not re.search(r"[+-]\d", cell)


def test_contests_cell_uses_the_area_wording_for_no_gain_and_unclear(env):
    assert "no gain for this area" in _contest_cell(_row(_map(env), "Z"))
    assert "not clear yet" in _contest_cell(_row(_map(env), "W"))
    assert "pts" not in _contest_cell(_row(_map(env), "Z"))


def test_cells_json_rows_carry_the_same_contest_text(env):
    rows = {r["name"]: r for r in json.loads(router.cells_json(_request(), "Ascent", db=env).body)["rows"]}
    assert "won 12 of 15" in rows["X"]["contest"] and "n=12 rounds" in rows["X"]["contest"]
    assert "data doesn't support this yet" in rows["Y"]["contest"] and "pts" not in rows["Y"]["contest"]
    assert rows["Y"]["contest"] == _contest_cell(_row(_map(env), "Y"))


def test_unknown_map_and_window_behaviour(env):
    with pytest.raises(HTTPException) as err:
        router.control_value_map(_request(), "Nowhere", db=env)
    assert err.value.status_code == 404
    with pytest.raises(HTTPException) as err:
        router.cells_json(_request(query=b"window=pre:9"), "Ascent", db=env)
    assert err.value.status_code == 404


def test_usage_column_only_when_logged_in_with_n(env, monkeypatch):
    player = Player(display_name="Zorblax#1")
    env.add(player)
    env.commit()
    monkeypatch.setattr(store, "usage", lambda db, key, viewer: {
        "attack": {"any": {"X": {"held": 3, "n": 6}}, "pre:0": {}, "post:0": {}}, "defense": {}})
    out = _map(env)
    assert "data-usage" not in out and "Us vs what matters" not in out
    inn = _map(env, player=player)
    assert "Us vs what matters" in inn
    assert "50%" in _row(inn, "X") and "n=6" in _row(inn, "X")
    assert "Zorblax" not in _body(inn)


def test_usage_at_any_time_shows_a_non_zero_n(env, monkeypatch):
    player = Player(display_name="Zorblax#1")
    env.add(player)
    env.commit()
    monkeypatch.setattr(store, "usage", lambda db, key, viewer: {
        "attack": {"any": {"X": {"held": 2, "n": 5}}}, "defense": {}})
    assert "n=5" in _row(_map(env, player=player), "X") and "40%" in _row(_map(env, player=player), "X")


def test_cells_json_returns_the_arrays_and_walk_with_nulls(env):
    response = router.cells_json(_request(query=b"side=defense&window=pre:0"), "Ascent", db=env)
    data = json.loads(response.body)
    assert data["walk"] == WALK and data["window"] == "pre:0" and data["side"] == "defense"
    assert data["value"][0] == 12.0 and data["value"][10] is None
    assert data["lo"][0] is None and data["hi"][0] == 14.0
    assert data["label"][:2] == [3, 3] and data["n_held"][0] == 7
    assert set(data["rows"][0]) >= {"name", "value", "interval", "n", "label"}
    assert "NaN" not in response.body.decode()
    assert len(data["area"]) == len(WALK) and "X" in data["areas"]
    any_window = json.loads(router.cells_json(_request(), "Ascent", db=env).body)
    assert any_window["window"] == "any"


def test_cells_json_carries_the_sides_map_check_note(env):
    """R1 F7: the client redraws the 'Map check' line on a side change, so each side's own note comes with the cells."""
    attack = json.loads(router.cells_json(_request(query=b"side=attack"), "Ascent", db=env).body)
    defense = json.loads(router.cells_json(_request(query=b"side=defense"), "Ascent", db=env).body)
    assert attack["map_check"] == "areas do not improve out-of-fold prediction"
    assert defense["map_check"] == "areas improve out-of-fold prediction"


def test_cells_json_map_check_is_null_when_a_side_has_no_note(env):
    meta = _meta()
    meta["map_check"] = {"attack": {"note": "x"}, "defense": {}}
    env.query(ControlValueBuild).update({"meta": zlib.compress(json.dumps(meta).encode())})
    env.commit()
    store.clear_cache()
    assert json.loads(router.cells_json(_request(query=b"side=defense"), "Ascent", db=env).body)["map_check"] is None
    page = _map(env, query=b"side=defense")
    assert re.search(r"<p[^>]*data-map-check[^>]*\bhidden\b", page)       # the element stays, so the script can fill it


def test_map_page_keeps_the_map_check_element_for_the_script(env):
    page = _map(env)
    found = re.search(r"<p[^>]*data-map-check[^>]*>(.*?)</p>", page, flags=re.S)
    assert found and "areas do not improve out-of-fold prediction" in found.group(1)
    assert "hidden" not in found.group(0).split(">")[0]


def test_demo_mode_is_404_on_all_three(env, monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", True)
    monkeypatch.setitem(templates.env.globals, "demo_mode", True)
    for call in (lambda: router.control_value_index(_request(), db=env),
                 lambda: router.control_value_map(_request(), "Ascent", db=env),
                 lambda: router.cells_json(_request(), "Ascent", db=env)):
        with pytest.raises(HTTPException) as err:
            call()
        assert err.value.status_code == 404


def test_no_player_names_or_match_ids_in_the_html(env):
    page = _body(_map(env))
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", page) and "Zorblax" not in page


def test_a_stale_build_shows_the_updating_note(env):
    assert router.UPDATING_NOTE not in _map(env)
    env.state["current"] = "key-2"
    assert router.UPDATING_NOTE in _map(env)


def test_routes_nav_and_site_health_are_wired():
    from app.services import site_health

    assert site_health.PAGE_ROUTES["/control-value"] == "page"
    assert site_health.PAGE_ROUTES["/control-value/{map_name}"] == "page"
    assert site_health.PAGE_ROUTES["/control-value/{map_name}/cells.json"] == "not_page"
    from app.main import app

    paths = {r.path for r in app.routes}
    assert {"/control-value", "/control-value/{map_name}", "/control-value/{map_name}/cells.json"} <= paths
