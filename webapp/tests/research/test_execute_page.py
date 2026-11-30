"""The execute-timing check page (W5): card choice, privacy, scoring, page script, output folder, offline map."""
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import execute_page as page  # noqa: E402

KINDS = ["take", "dry", "split"]


def card(i, kind="take", asset="Ascent", **extra):
    c = {
        "kind": kind, "uuid": f"uuid-{i}", "round": i + 1, "asset": asset, "site": "A",
        "key": f"uuid-{i}:{i + 1}:{kind}:A",
        "t_ref": 40.0 + i, "t_end": 52.0 + i,
        "region_cells": [10 * 128 + 10, 10 * 128 + 11],
        "chokes": [{"id": 3, "label": "Main", "cells": [12 * 128 + 10]}],
        "players": [{"label": "player 1",
                     "path": [[30.0 + i + s * 0.0625, 4000 + s, 5000] for s in range(400)]}],
        "util": [{"kind": "smoke", "t": 41.0 + i, "u": 4100, "v": 5100}],
        "numbers": {"flash_leads": [1.5], "smoke_leads": [2.0], "spread": 1.2, "util_count": 4,
                    "planted": True, "won": False, "state": "5v5"},
    }
    c.update(extra)
    return c


def toy_cards():
    return [card(i, KINDS[i % 3]) for i in range(20)]


def test_per_kind_cap_seed_and_html(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    cards = toy_cards()
    one = page.build_page(cards, tmp_path / "a", per_kind=2, seed=3)
    html = one.read_text(encoding="utf-8")
    assert html.count("<article") == 6
    for kind in KINDS:
        assert html.count(f'data-kind="{kind}"') == 2
    again = page.build_page(list(reversed(cards)), tmp_path / "b", per_kind=2, seed=3)
    keys = lambda h: re.findall(r'data-key="([^"]+)"', h)
    assert keys(again.read_text(encoding="utf-8")) == keys(html)
    data = re.search(r'<script id="check-data" type="application/json">(.*?)</script>', html, re.S)[1]
    assert "</script" not in data and "<" not in data
    assert len(json.loads(data)["cards"]) == 6


def test_cap_is_eight_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    cards = [card(i, "take") for i in range(20)]
    html = page.build_page(cards, tmp_path / "o").read_text(encoding="utf-8")
    assert html.count("<article") == 8


def test_stranger_is_numbered_and_raw_names_never_carried(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    c = card(0, players=[{"label": "player 2", "name": "ToyRaw#TAG1", "path": [[30, 4000, 5000]]}],
             name="ToyRaw#TAG1", player_name="ToyRaw#TAG1", enemy_name="ToyFoe#TAG2",
             enemies=["the enemy Jett"])
    out = page.build_page([c], tmp_path / "o")
    html = out.read_text(encoding="utf-8")
    assert "player 2" in html
    assert "ToyRaw" not in html and "ToyFoe" not in html and "TAG1" not in html


def test_score_tallies_and_unknown():
    cards = [card(0, "take"), card(1, "take"), card(2, "dry")]
    answers = {cards[0]["key"]: {"right": True, "note": ""},
               cards[1]["key"]: {"right": False, "note": "split"},
               cards[2]["key"]: {"right": True, "note": ""},
               "nope:1:take:A": {"right": True, "note": ""}}
    got = page.score(cards, answers)
    assert got["take"] == {"n": 2, "right": 1, "wrong": 1}
    assert got["dry"] == {"n": 1, "right": 1, "wrong": 0}
    assert got["unknown"] == {"n": 1, "right": 1, "wrong": 0}


def test_score_ignores_unanswered_cards():
    cards = [card(0, "take"), card(1, "take")]
    got = page.score(cards, {cards[0]["key"]: {"right": True, "note": ""}})
    assert got["take"] == {"n": 1, "right": 1, "wrong": 0}


def test_output_outside_temp_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "temp"))
    (tmp_path / "temp").mkdir()
    with pytest.raises(ValueError):
        page.build_page([card(0)], tmp_path / "elsewhere")
    assert page.build_page([card(0)], tmp_path / "temp" / "ok").name == "check.html"


def test_map_image_copied_offline_and_missing_listed(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    imgs = tmp_path / "imgs"
    imgs.mkdir()
    (imgs / "Ascent.png").write_bytes(b"\x89PNG toy")
    cards = [card(0, asset="Ascent"), card(1, asset="Nowhere")]
    out = page.build_page(cards, tmp_path / "o", img_dir=imgs)
    assert (out.parent / "maps" / "Ascent.png").read_bytes() == b"\x89PNG toy"
    assert not (out.parent / "maps" / "Nowhere.png").exists()
    html = out.read_text(encoding="utf-8")
    assert "Nowhere" in html and "Missing minimap" in html


def test_viewer_link_and_time_before_start(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    cards = [card(0, t_ref=40.0), card(1, kind="fake", t_ref=3.0, t_end=None)]
    out = page.build_page(cards, tmp_path / "o")
    data = json.loads(re.search(r'id="check-data" type="application/json">(.*?)</script>',
                                out.read_text(encoding="utf-8"), re.S)[1])
    urls = {c["kind"]: c["viewer_url"] for c in data["cards"]}
    assert urls["take"] == "https://valowithfriendstracker.onrender.com/replays/uuid-0?round=1&t=32.00"
    assert urls["fake"].endswith("?round=2&t=0.00")


def test_paths_thinned_and_windowed(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    out = page.build_page([card(0)], tmp_path / "o")
    data = json.loads(re.search(r'id="check-data" type="application/json">(.*?)</script>',
                                out.read_text(encoding="utf-8"), re.S)[1])
    pts = data["cards"][0]["players"][0]["path"]
    times = [p[0] for p in pts]
    assert min(times) >= 40.0 - 8 and max(times) <= 52.0
    assert all(b - a >= 0.25 - 1e-9 for a, b in zip(times, times[1:]))
    assert len(pts) < 400


def card_data(tmp_path, monkeypatch, cards):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    out = page.build_page(cards, tmp_path / "o")
    html = out.read_text(encoding="utf-8")
    data = json.loads(re.search(r'id="check-data" type="application/json">(.*?)</script>', html, re.S)[1])
    return html, data


def test_card_shows_times_entrants_vias_gap_plant_and_a_colour_legend(tmp_path, monkeypatch):
    c = card(0, players=[{"label": "Toyfriend", "path": [[40, 1, 1]]}, {"label": "player 2", "path": [[41, 1, 1]]}],
             entrants=[{"label": "player 2", "t": 41.5, "via": "zone", "name": "ToyRaw#TAG1"},
                       {"label": "Toyfriend", "t": 43.25, "via": "Main"}],
             split_gap=1.75, t_plant=51.0, take_site="B", take_start=47.5)
    html, data = card_data(tmp_path, monkeypatch, [c])
    got = data["cards"][0]
    assert got["entrants"] == [{"label": "player 2", "t": 41.5, "via": "zone"},
                               {"label": "Toyfriend", "t": 43.25, "via": "Main"}]
    assert got["split_gap"] == 1.75 and got["t_plant"] == 51.0
    assert got["take_site"] == "B" and got["take_start"] == 47.5
    assert "ToyRaw" not in html and "TAG1" not in html
    assert "start 40 s" in html and "end 52 s" in html
    assert "enters at 41.5 s via zone" in html and "enters at 43.25 s via Main" in html
    assert "split gap 1.75 s" in html and "plant at 51 s" in html
    first, second = page.PLAYER_COLORS[0], page.PLAYER_COLORS[1]
    assert f'<span style="color:{first}">Toyfriend</span>' in html
    assert f'<span style="color:{second}">player 2</span>' in html


def test_fake_and_miss_cards_say_what_made_them(tmp_path, monkeypatch):
    fake = card(0, kind="fake", t_ref=5.0, t_end=25.0, take_site="A", take_start=20.0)
    miss = card(1, kind="miss", t_ref=70.0, t_end=73.0, t_plant=70.0)
    html, _ = card_data(tmp_path, monkeypatch, [fake, miss])
    assert "take on A site from 20 s" in html
    assert "plant at 70 s" in html


def test_card_without_extras_still_builds(tmp_path, monkeypatch):
    html, data = card_data(tmp_path, monkeypatch, [card(0)])
    assert data["cards"][0]["entrants"] == [] and data["cards"][0]["t_plant"] is None
    assert "plant at" not in html


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_page_script_persists_answers_and_notes_in_storage():
    js = Path(page.__file__).with_name("execute_page.js")
    script = f"""
const p = require({json.dumps(str(js))});
const store = {{}};
const storage = {{getItem: k => (k in store ? store[k] : null), setItem: (k, v) => {{ store[k] = v; }}}};
const state = {{}};
p.recordAnswer(state, 'k1', true, 'fine');
p.recordAnswer(state, '__proto__', false, '');
const notes = {{}};
p.recordNote(notes, 'k3', 'unanswered note');
const saved = [p.saveAnswers(storage, 'a', state), p.saveNotes(storage, 'n', notes)];
const again = p.loadAnswers(storage, 'a'), notesAgain = p.loadNotes(storage, 'n');
const broken = {{getItem: () => {{ throw new Error('denied'); }}, setItem: () => {{ throw new Error('full'); }}}};
store.bad = '[1, 2';
console.log(JSON.stringify({{saved, answers: JSON.parse(p.exportAnswers(again)), notes: notesAgain,
    broken: [p.loadAnswers(broken, 'a'), p.saveAnswers(broken, 'a', state), p.loadAnswers(null, 'a'),
             p.loadAnswers(storage, 'bad'), p.loadNotes(broken, 'n')]}}));
"""
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    got = json.loads(result.stdout)
    assert got["saved"] == [True, True]
    assert got["answers"] == {"__proto__": {"right": False, "note": ""}, "k1": {"right": True, "note": "fine"}}
    assert got["notes"] == {"k3": "unanswered note"}
    assert got["broken"] == [{}, False, {}, {}, {}]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_page_script_exports_clicked_states():
    js = Path(page.__file__).with_name("execute_page.js")
    script = f"""
const p = require({json.dumps(str(js))});
const state = {{}};
p.recordAnswer(state, 'k2', true, '');
p.recordAnswer(state, 'k1', false, 'looks like a split');
p.recordAnswer(state, 'k2', false, 'changed my mind');
p.recordAnswer(state, '__proto__', true, '');
console.log(p.exportAnswers(state));
"""
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    assert json.loads(result.stdout) == {
        "k1": {"right": False, "note": "looks like a split"},
        "k2": {"right": False, "note": "changed my mind"},
        "__proto__": {"right": True, "note": ""},
    }
