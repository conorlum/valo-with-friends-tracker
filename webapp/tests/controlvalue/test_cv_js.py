"""R1 F1 and F7: the page script's pure helpers (hover text, map check line), run with node."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
JS = Path(__file__).resolve().parents[2] / "app" / "static" / "js" / "control_value.js"
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

DATA = {
    "walk": [0, 1, 2, 3], "area": [0, 0, 1, -1], "areas": ["X", "Y"],
    "value": [1.0, -8.0, None, None], "lo": [0.0, -12.0, None, None], "hi": [2.0, -4.0, None, None],
    "n_held": [11, 12, 0, 0], "n_other": [13, 14, 0, 0], "label": [3, 3, 0, 0],
    "contested": [0.25, 0.0, 0.5, 0.004],
}
ROWS = {
    "X": {"name": "X", "num": 8.0, "label_key": "value", "label": "", "value": "+8.0",
          "interval": "+3.0 to +13.0", "n": "n=21 held, n=30 other"},
    "Y": {"name": "Y", "num": 0.4, "label_key": "no_gain", "label": "no gain for this area", "value": "+0.4",
          "interval": "-1.0 to +1.5", "n": "n=9 held, n=8 other"},
}


def run(expr: str):
    script = (f"const cv = require({json.dumps(str(JS))}); const data = {json.dumps(DATA)}; "
              f"const rows = {json.dumps(ROWS)}; console.log(JSON.stringify({expr}));")
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, encoding="utf-8", check=True).stdout
    return json.loads(out)


def test_cells_view_reports_the_cell_with_its_area_name():
    text = run('cv.tipText("cells", 1, data, rows)')
    assert text == "X: -8.0 pts, interval -12.0 to -4.0, n=12 held, n=14 other"
    assert run('cv.tipText("cells", 3, data, rows)') == "data doesn't support this yet"
    assert run('cv.tipText("cells", 2, data, rows)') == "Y: data doesn't support this yet"


def test_areas_view_reports_the_hovered_areas_own_figures_not_the_cells():
    text = run('cv.tipText("areas", 1, data, rows)')       # the cell says -8.0; the area X says +8.0
    assert text == "X: +8.0 pts, interval +3.0 to +13.0, n=21 held, n=30 other"
    assert "-8.0" not in text
    y = run('cv.tipText("areas", 2, data, rows)')
    assert y.startswith("Y: +0.4 pts, interval -1.0 to +1.5, n=9 held, n=8 other") and "no gain for this area" in y


def test_areas_view_with_no_value_and_outside_any_area():
    nodata = {"X": dict(ROWS["X"], label_key="no_data", label="data doesn't support this yet", value="-")}
    script = (f"const cv = require({json.dumps(str(JS))}); const data = {json.dumps(DATA)}; "
              f"console.log(JSON.stringify([cv.tipText('areas', 0, data, {json.dumps(nodata)}), "
              f"cv.tipText('areas', 3, data, {{}})]));")
    out = json.loads(subprocess.run([NODE, "-e", script], capture_output=True, text=True, encoding="utf-8",
                                    check=True).stdout)
    assert out[0] == "X: data doesn't support this yet"
    assert out[1] is None                                    # outside any area: no tip


def test_contested_view_reports_the_cells_contested_share_as_a_percentage():
    assert run('cv.tipText("contested", 0, data, rows)') == "25% of windows contested"
    assert run('cv.tipText("contested", 2, data, rows)') == "50% of windows contested"
    assert run('cv.tipText("contested", 1, data, rows)') == "0% of windows contested"


def _paint(label, value):
    colours = {"good": "G", "bad": "B", "grey": "N", "hatch": "H"}
    return run(f"cv.paint({label}, {json.dumps(value)}, {json.dumps(colours)})")


def test_an_unproven_value_of_five_points_or_more_gets_a_light_tint_weaker_than_any_proven_one():
    for label in (1, 2):                                     # no gain, not clear yet
        assert _paint(label, 5.0) == {"fill": "G", "alpha": 0.25}
        assert _paint(label, -7.5) == {"fill": "B", "alpha": 0.25}
        assert _paint(label, 4.9)["fill"] == "N" and _paint(label, -4.9)["fill"] == "N"
        assert _paint(label, None)["fill"] == "N"
    assert _paint(1, 0.0)["alpha"] < _paint(2, 0.0)["alpha"]  # no gain stays fainter than not clear
    assert _paint(3, 0.5)["alpha"] > 0.25
    assert _paint(3, 5.0)["alpha"] < _paint(3, 10.0)["alpha"] < _paint(3, 15.0)["alpha"]
    assert _paint(3, -30.0) == {"fill": "B", "alpha": _paint(3, -15.0)["alpha"]}
    assert _paint(0, None)["fill"] == "H"


def test_map_check_line_follows_the_side_and_hides_when_there_is_no_note():
    assert run('cv.mapCheckText("areas improve out-of-fold prediction")') == (
        "Map check: areas improve out-of-fold prediction. Nothing is hidden.")
    assert run("cv.mapCheckText(null)") == "" and run('cv.mapCheckText("")') == ""
    script = (f"const cv = require({json.dumps(str(JS))}); const el = {{hidden: false, textContent: 'old'}}; "
              "const seen = []; "
              "cv.applyMapCheck(el, 'a note'); seen.push([el.hidden, el.textContent]); "
              "cv.applyMapCheck(el, null); seen.push([el.hidden, el.textContent]); "
              "cv.applyMapCheck(null, 'x'); "
              "cv.applyMapCheck(el, 'again'); seen.push([el.hidden, el.textContent]); "
              "console.log(JSON.stringify(seen));")
    seen = json.loads(subprocess.run([NODE, "-e", script], capture_output=True, text=True, encoding="utf-8",
                                     check=True).stdout)
    assert seen == [[False, "Map check: a note. Nothing is hidden."], [True, ""],
                    [False, "Map check: again. Nothing is hidden."]]
