"""`scripts/control_value.py`: argument parsing, and that `measure` skips a map whose file exists (readers patched)."""
import json
from collections import Counter

import numpy as np

from scripts import control_value as cli


def _product():
    cells = {("attack", "pre:6"): {"value": np.array([1.5, np.nan], dtype=np.float32),
                                   "label": np.array([3, 0], dtype=np.int8)}}
    meta = {"version": 1, "rounds": 12, "matches": 4, "left_out_uncovered": 1, "left_out_no_winner": 2,
            "walk": [3, 9], "areas_list": ["A", "B"], "windows": [{"key": "pre:6", "label": "30-35 s", "n_rounds": 12}],
            "areas": {"attack": {"pre:6": {"A": {"value": 4.0, "lo": 1.0, "hi": 7.0, "n_held": 5, "n_other": 7,
                                                 "label": "value", "contested_share": 0.1}},
                                 "any": {}}, "defense": {}},
            "contests": {}, "map_check": {"attack": {"loss_expected": 0.7, "loss_areas": 0.6}, "defense": {}}}
    return {"meta": meta, "cells": cells}


def _patch(monkeypatch, keys, built):
    monkeypatch.setattr(cli, "list_asset_keys", lambda db: keys)
    monkeypatch.setattr(cli, "read_map", lambda db, key, model, progress=None: (["round"], Counter({"boom": 2}), 3))
    monkeypatch.setattr(cli, "load_model", lambda db: {"key": "m"})
    monkeypatch.setattr(cli.values, "build", lambda rounds, model: built.append(1) or _product())


def test_parse_measure_and_show():
    a = cli.build_parser().parse_args(["measure", "--map", "Haven", "--out", "x"])
    assert (a.cmd, a.map, a.out) == ("measure", "Haven", "x")
    s = cli.build_parser().parse_args(["show", "Haven", "--side", "attack", "--window", "pre:6"])
    assert (s.cmd, s.map, s.side, s.window) == ("show", "Haven", "attack", "pre:6")
    assert cli.build_parser().parse_args(["status"]).cmd == "status"


def test_measure_writes_then_skips_existing(monkeypatch, tmp_path, capsys):
    built = []
    _patch(monkeypatch, ["Haven", "Ascent"], built)
    args = cli.build_parser().parse_args(["measure", "--out", str(tmp_path)])
    assert cli.cmd_measure(None, args) == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["Ascent.json", "Haven.json"]
    assert len(built) == 2
    data = json.loads((tmp_path / "Haven.json").read_text())
    assert data["cells"]["attack|pre:6"]["value"] == [1.5, None]
    assert data["meta"]["rounds"] == 12
    out = capsys.readouterr().out
    assert "Haven" in out and "attack" in out and "boom" in out
    cli.cmd_measure(None, args)
    assert len(built) == 2
    assert "skipped" in capsys.readouterr().out


def test_measure_map_filter_accepts_name_or_key(monkeypatch, tmp_path):
    built = []
    _patch(monkeypatch, ["Haven", "Ascent_9_1"], built)
    cli.cmd_measure(None, cli.build_parser().parse_args(["measure", "--map", "Ascent", "--out", str(tmp_path)]))
    assert [p.name for p in tmp_path.iterdir()] == ["Ascent_9_1.json"]
    cli.cmd_measure(None, cli.build_parser().parse_args(["measure", "--map", "Haven", "--out", str(tmp_path)]))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["Ascent_9_1.json", "Haven.json"]


def test_cells_to_json_round_trip():
    packed = cli.product_to_json(_product())
    back = cli.cells_from_json(packed["cells"])
    assert np.isnan(back[("attack", "pre:6")]["value"][1])
    assert back[("attack", "pre:6")]["label"].tolist() == [3, 0]
