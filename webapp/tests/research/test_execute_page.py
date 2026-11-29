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
