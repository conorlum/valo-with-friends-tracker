"""Offline contracts for the spacing research's label page and agreement (W6)."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import spacing_label as sl

LABELS = {"u1": {0: "Ann", 1: "Bob", 2: "player 1", 3: "player 2"}}


def death(i, cls, victim=0, uuid="u1"):
    return {
        "uuid": uuid, "round": i + 1, "t": 20.0 + i, "link": f"/replays/{uuid}?round={i + 1}&t={20 + i}",
        "map": "Ascent", "side": "attack", "phase": "pre_plant", "victim": victim, "killer": 5,
        "killer_agent": "Jett", "weapon": "Vandal", "na": None, "traded": cls == "traded",
        "traded_after_s": 2.0 if cls == "traded" else None, "nearest_slot": 1, "nearest_path_m": 12.5,
        "reach_best_s": 2.0, "classes": {3.0: cls, 5.0: "traded"},
        "killer_name": "Secret Stranger",
    }


def move(i, kind, uuid="u1", slot=0):
    a, b = kind.split(">")
    return {"uuid": uuid, "round": 1, "link": f"/replays/{uuid}?round=1&t={10 + i}", "map": "Ascent",
            "side": "attack", "slot": slot, "dwell": 5.0, "from": a, "to": b, "via": "x", "depart_t": 10.0 + i,
            "arrive_t": 14.0 + i}


def deaths_100():
    rows = [death(i, "untradeable") for i in range(3)]
    classes = ["traded", "tradeable_not_traded", "na"]
    for i in range(3, 100):
        rows.append(death(i, classes[i % 3], victim=0 if i % 2 else 2))
    return rows


def test_sample_deaths_ten_per_class_friends_first():
    items = sl.sample(deaths_100(), [], labels=LABELS)
    ds = [x for x in items if x["kind"] == "death"]
    by = {}
    for x in ds:
        by.setdefault(x["computed"], []).append(x)
    assert {c: len(v) for c, v in by.items()} == {
        "untradeable": 3, "traded": 10, "tradeable_not_traded": 10, "na": 10}
    assert len(ds) == 33
    for v in by.values():
        friends = [x["labels"]["victim"] in ("Ann", "Bob") for x in v]
        assert friends == sorted(friends, reverse=True)
        # enough friends exist in each of the big classes, so all ten are friends
    for c in ("traded", "tradeable_not_traded", "na"):
        assert all(x["labels"]["victim"] == "Ann" for x in by[c])


def test_sample_friends_first_then_others_when_few_friends():
    rows = [death(i, "traded", victim=0 if i < 4 else 2) for i in range(30)]
    ds = sl.sample(rows, [], labels=LABELS)
    names = [x["labels"]["victim"] for x in ds]
    assert names[:4] == ["Ann"] * 4 and len(ds) == 10 and names[4:] == ["player 1"] * 6


def test_sample_same_seed_same_items():
    a = sl.sample(deaths_100(), [move(i, "a>b") for i in range(30)], seed=0, labels=LABELS)
    b = sl.sample(deaths_100(), [move(i, "a>b") for i in range(30)], seed=0, labels=LABELS)
    assert a == b
    assert len({x["key"] for x in a}) == len(a)


def test_death_keys_do_not_depend_on_list_order():
    base = [dict(death(i, "traded"), i=i) for i in range(5)]
    extra = dict(death(50, "traded", uuid="u9"), i=7)
    keys = {x["key"] for x in sl.sample(base, [], labels=LABELS)}
    shuffled = [extra] + base[::-1]
    more = sl.sample(shuffled, [], labels=LABELS)
    assert keys <= {x["key"] for x in more}
    assert "death:u1:1:0" in keys
    nokind = dict(death(3, "traded"))
    assert sl.sample([nokind], [], labels=LABELS)[0]["key"] == "death:u1:4:t23.0"


def test_sample_moves_spread_over_kinds():
    moves = [move(i, k) for k in ("a>b", "b>c", "c>a") for i in range(30)]
    items = sl.sample([], moves, labels=LABELS)
    ms = [x for x in items if x["kind"] == "move"]
    assert len(ms) == 20
    counts = sorted((sum(x["computed"] == k for x in ms) for k in ("a>b", "b>c", "c>a")), reverse=True)
    assert counts == [7, 7, 6]


def test_sample_moves_only_dwell_five():
    moves = [move(i, "a>b") for i in range(3)] + [dict(move(9, "a>b"), dwell=2.0)]
    ms = sl.sample([], moves, labels=LABELS)
    assert len(ms) == 3


def test_build_page_refuses_outside_temp():
    items = sl.sample(deaths_100(), [], labels=LABELS)
    with pytest.raises(ValueError):
        sl.build_page(items, Path(__file__).resolve().parent / "label_out")


def test_build_page_writes_items_without_private_names(tmp_path):
    items = sl.sample(deaths_100(), [move(i, "a>b") for i in range(5)], labels=LABELS)
    page = sl.build_page(items, tmp_path)
    assert page.name == "label.html" and page.parent == tmp_path.resolve()
    html = page.read_text(encoding="utf-8")
    saved = json.loads((tmp_path / "label_items.json").read_text(encoding="utf-8"))
    assert [x["key"] for x in saved] == [x["key"] for x in items]
    for x in items:
        assert x["key"] in html
    assert all(x["link"].startswith("https://") and "/replays/u1?round=" in x["link"] for x in saved)
    for text in (html, json.dumps(saved)):
        assert "Secret Stranger" not in text
    assert "the enemy Jett" in html


def test_agreement_overall_and_by_class():
    items = [{"key": f"k{i}", "computed": c} for i, c in enumerate(["traded", "traded", "na", "untradeable"])]
    labels = [
        {"key": "k0", "agree": True, "class": "traded", "note": ""},
        {"key": "k1", "agree": True, "class": "traded", "note": ""},
        {"key": "k2", "agree": True, "class": "na", "note": ""},
        {"key": "k3", "agree": False, "class": "tradeable_not_traded", "note": "mate was there"},
    ]
    out = sl.agreement(items, labels)
    assert out["overall"] == 0.75
    assert out["by_class"]["traded"]["agree"] == 1.0
    assert out["by_class"]["untradeable"]["agree"] == 0.0
    (d,) = out["disagreements"]
    assert d["key"] == "k3" and d["computed"] == "untradeable" and d["chosen"] == "tradeable_not_traded"
    assert d["note"] == "mate was there"


def test_agreement_counts_labels_that_match_no_item():
    items = [{"key": "k0", "computed": "traded"}]
    labels = [{"key": "k0", "agree": True, "class": "traded", "note": ""},
              {"key": "gone", "agree": False, "class": "na", "note": ""},
              {"key": "gone2", "agree": True, "class": "na", "note": ""}]
    out = sl.agreement(items, labels)
    assert out["unmatched"] == 2 and out["n"] == 1 and out["overall"] == 1.0
    assert sl.agreement(items, labels[:1])["unmatched"] == 0


def test_an_unlabelled_slot_reads_player_question_mark():
    assert sl._label(LABELS, "u1", 99) == "player ?"
    assert sl._label(LABELS, "u1", None) == "player ?"
    assert sl._label({}, "u9", 3) == "player ?"
    item = sl.sample([death(0, "traded", victim=99)], [], labels=LABELS)[0]
    assert item["labels"]["victim"] == "player ?"


def test_template_has_export_button_and_one_placeholder():
    text = (Path(__file__).resolve().parents[2] / "scripts" / "spacing_label.template.html").read_text(
        encoding="utf-8")
    assert "Export" in text and "<button" in text and "labels.json" in text
    assert text.count(sl.PLACEHOLDER) == 1
    assert "http://" not in text.replace("http://www.w3.org", "") and "cdn" not in text.lower()
