"""W-d: the viewer's JavaScript decodes blobs exactly like the Python reader, and the standalone
page renders every round with no identities. The JS checks need Node; they skip without it."""

import json
import math
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader
from PIL import Image

HERE = Path(__file__).resolve().parent
WEBAPP = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(WEBAPP / "scripts"))

import render_replay_standalone as standalone  # noqa: E402
from replay_synthetic import DEFAULT_KILLS, MATCH_UUID, SyntheticMatch  # noqa: E402

from app.replays import format as fmt  # noqa: E402
from app.replays.condense import condense_export_dir  # noqa: E402

REPLAY_JS = WEBAPP / "app" / "static" / "js" / "replay.js"
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_area_cells_and_labels_use_row_major_cell_centres():
    from app.coach.areas_draft import encode_cells

    cells = [1, 1, 0, 2, 0, 2, 0, 0, 0]
    payload = {"map": "Split", "approximate": False,
               "names": [{"id": 1, "name": "Lower", "parent": "Site", "super": "A"},
                         {"id": 2, "name": "Upper", "parent": "Site", "super": "A"}],
               "cells": encode_cells(cells), "bands": {"1": [[0, 20, 1], [21, 40, 2]]}}
    got = run_node("""
      const R = require(process.argv[1]);
      let input = ''; process.stdin.on('data', d => input += d).on('end', () => {
        const p = JSON.parse(input), cells = R.decodeAreaCells(p.cells, 3);
        process.stdout.write(JSON.stringify({cells: Array.from(cells), labels: R.areaLabelPoints(cells, p.names, 3)}));
      });""", payload)
    assert got["cells"] == cells
    assert got["labels"] == [
        {"id": 1, "name": "Lower", "u": pytest.approx(10000 / 3), "v": pytest.approx(10000 / 6)},
        {"id": 2, "name": "Upper", "u": pytest.approx(5000), "v": pytest.approx(5000)},
    ]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_segment_heights_and_band_choice_follow_current_recorded_height():
    segment = {"t0": 2, "u": [100, 10, -5], "v": [200, -10, 5], "yaw": [350, 20, -30],
               "z": [30, -20, 10]}
    expected = [dict(zip(("t", "u", "v", "yaw", "z"), row)) for row in fmt.decode_segment_z(segment, 2)]
    got = run_node("""
      const R = require(process.argv[1]);
      let input = ''; process.stdin.on('data', d => input += d).on('end', () => {
        const segment = JSON.parse(input), samples = R.decodeSegment(segment, 2);
        delete segment.z;
        const bands = {'1': [[0, 20, 1], [21, 40, 2]]};
        process.stdout.write(JSON.stringify({samples, old: R.decodeSegment(segment, 2),
          z: [2, 2.25, 2.5, 1, 4].map(t => R.zAt(samples, t)),
          missing: R.zAt(R.decodeSegment(segment, 2), 2),
          names: [R.zAt(samples, 2), R.zAt(samples, 2.5), null, 50].map(z => R.bandName(bands, 1, z))}));
      });""", segment)
    assert got["samples"] == expected
    assert got["old"] == [{k: v for k, v in row.items() if k != "z"} for row in expected]
    assert got["z"] == [30, 20, 10, None, None]
    assert got["missing"] is None
    assert got["names"] == [2, 1, None, None]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_areas_start_off_and_load_once_when_enabled():
    got = run_node("""
      const R = require(process.argv[1]);
      global.Image = function () {};
      global.requestAnimationFrame = () => {};
      const proto = R.ReplayViewer.prototype;
      for (const key of ['loadBulletMask', 'bindControls', 'bindHeatmap']) proto[key] = () => {};
      const canvas = {getContext: () => ({})};
      const root = {querySelector: () => canvas, classList: {contains: () => false}};
      let calls = 0, draws = 0;
      const v = new R.ReplayViewer(root, {rounds: [], loadAreas: () => {
        calls++; return Promise.resolve({map: 'Split', approximate: false, names: [], cells: [[0, 16384]], bands: {}});
      }});
      v.draw = () => {draws++;};
      (async () => {
        await v.refreshAreas();
        const off = {enabled: v.layers.areas, calls};
        v.layers.areas = true;
        await Promise.all([v.refreshAreas(), v.refreshAreas()]);
        v.layers.areas = false; await v.refreshAreas();
        v.layers.areas = true; await v.refreshAreas();
        process.stdout.write(JSON.stringify({off, calls, draws, ready: !!v.areas, layers: R.LAYERS}));
      })().catch(e => {console.error(e); process.exitCode = 1;});
    """, None)
    assert got["off"] == {"enabled": False, "calls": 0}
    assert got["calls"] == 1 and got["draws"] >= 1 and got["ready"]
    assert "areas" in got["layers"]


@pytest.mark.parametrize("demo", [False, True])
@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("map_name", ["Split", "Haven"])
def test_replay_page_offers_areas_only_outside_demo(demo, linked, map_name):
    env = Environment(loader=FileSystemLoader(str(WEBAPP / "app" / "templates")))
    page = env.get_template("replays/replay.html").render(
        replay={"map_name": map_name, "asset": map_name}, replay_data={"match": {"layout": {"state": "ok"}}},
        linked=linked, control=None, gaps=False,
        demo_mode=demo, start_round=1, start_t=None, static_version=lambda: "test")
    assert page.count('data-replay-layer="areas"') == (0 if demo else 1)
    # areas belong to the replay's layout, like its map image (the layout's asset key)
    assert ('loadAreas: function () { return json("/replays/areas/" + match.asset + ".json"); }' in page) is (not demo)
    assert 'data-replay-layer="areas" checked' not in page


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_area_drawing_changes_floors_hatches_unknown_and_fades_guesses():
    got = run_node("""
      const R = require(process.argv[1]);
      let fills = [], hatchLines = 0, labels = [];
      const ctx = {save() {}, restore() {}, setTransform() {}, drawImage() {},
        fillRect(x, y, w, h) { fills.push([x, y, this.fillStyle, this.globalAlpha]); },
        beginPath() {}, moveTo() {}, lineTo() {hatchLines++;}, stroke() {},
        strokeText() {}, fillText(text) {labels.push(text);} };
      global.document = {createElement: () => ({getContext: () => ctx})};
      const v = Object.create(R.ReplayViewer.prototype);
      Object.assign(v, {layers: {areas: true}, options: {loadAreas() {}}, highlight: 0,
        view: {k: 1}, canvas: {width: 512}, t: 0,
        current: {tracks: {'0': [[{t: 0, z: 30}, {t: 1, z: 10}], [{t: 3, z: 30}]]}},
        areas: {approximate: false, cells: R.decodeAreaCells([[1, 2], [0, 16382]], 128),
          names: [{id: 1, name: 'Lower'}, {id: 2, name: 'Upper'}],
          bands: {'1': [[0, 20, 1], [21, 40, 2]]}}});
      const frame = () => { fills = []; hatchLines = 0; labels = []; v.drawAreas(ctx, 512);
        return {fills, hatchLines, labels}; };
      const upper = frame(); v.t = 1; const lower = frame();
      v.t = 2; const gap = frame(); v.t = 0; v.highlight = null; v.areasPaint = null; const none = frame();
      v.areas.approximate = true; const guess = frame();
      process.stdout.write(JSON.stringify({upper, lower, gap, none, guess}));
    """, None)
    assert got["upper"]["labels"] == ["Lower", "Upper"]
    assert got["lower"]["labels"] == ["Lower"]
    assert got["upper"]["fills"][1][2] != got["lower"]["fills"][1][2]
    assert all(row[3] == 0.35 for row in got["upper"]["fills"])
    assert got["upper"]["hatchLines"] == got["lower"]["hatchLines"] == 0
    assert got["gap"]["hatchLines"] == got["none"]["hatchLines"] == 1
    assert got["none"]["labels"] == ["Lower"]
    assert "approximate" in got["guess"]["labels"]
    assert got["guess"]["fills"]
    assert all(row[3] == 0.15 for row in got["guess"]["fills"])


@pytest.fixture(scope="module")
def condensed(tmp_path_factory):
    kills = {k: list(v) for k, v in DEFAULT_KILLS.items()}
    kills[1].append((25.0, 5, 5))  # an uncertain life, so the flags reach the JS too
    match = SyntheticMatch(shape="swiftplay", kills=kills)
    root = tmp_path_factory.mktemp("viewer")
    return condense_export_dir(match.write(root / "export"), source_sha256=match.source_sha256,
                               vrf_path=match.write_vrf(root / f"{MATCH_UUID}.vrf"))


def run_node(script: str, payload) -> dict:
    completed = subprocess.run([NODE, "-e", script, str(REPLAY_JS)], input=json.dumps(payload), capture_output=True,
                               text=True, encoding="utf-8", timeout=60, check=False)
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


PALETTE_DOM = """
  const R = require(process.argv[1]);
  global.Image = function () {};
  global.requestAnimationFrame = () => {};
  const element = () => ({value: '', hidden: true, handlers: {},
    addEventListener(name, fn) {this.handlers[name] = fn;}, appendChild() {}});
  global.document = {createElement: element};
  global.getComputedStyle = () => ({getPropertyValue: () => ''});
  for (const key of ['loadBulletMask', 'bindHeatmap', 'refreshAreas', 'bindGaps'])
    R.ReplayViewer.prototype[key] = () => {};
  function viewer() {
    const nodes = {};
    for (const name of ['play', 'speed', 'scrub', 'prev', 'next', 'control-palette', 'control-palette-wrap',
                        'control-borders', 'control-borders-wrap'])
      nodes['[data-replay-' + name + ']'] = element();
    nodes['[data-replay-canvas]'] = Object.assign(element(), {getContext: () => ({})});
    const vars = {}, root = {style: {setProperty(k, v) {vars[k] = v;}},
      classList: {contains: () => false}, querySelector: s => nodes[s] || null,
      querySelectorAll: () => [], addEventListener() {}};
    const v = new R.ReplayViewer(root, {rounds: [], control: {}, loadControl: () => {}});
    let draws = 0; v.draw = () => {draws++;};
    return {v, nodes, vars, draws: () => draws};
  }
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_control_palette_picker_persists_invalidates_and_updates_swatches():
    got = run_node(PALETTE_DOM + """
      const store = {'replay.controlPalette': 'unknown'};
      global.localStorage = {getItem: k => store[k] ?? null, setItem: (k, v) => {store[k] = v;}};
      const one = viewer(), select = one.nodes['[data-replay-control-palette]'];
      const initial = {palette: select.value, colors: one.v.controlColors(), vars: {...one.vars}};
      one.v.controlPaint = 'cached';
      select.value = 'blue-orange'; select.handlers.change();
      const changed = {palette: one.v.controlPalette, paint: one.v.controlPaint,
        colors: one.v.controlColors(), vars: {...one.vars}, draws: one.draws()};
      const two = viewer();
      const restored = {palette: two.nodes['[data-replay-control-palette]'].value, colors: two.v.controlColors()};
      one.v.layers.control = true; one.v.refreshControl();
      const shown = !one.nodes['[data-replay-control-palette-wrap]'].hidden;
      one.v.layers.control = false; one.v.refreshControl();
      process.stdout.write(JSON.stringify({initial, changed, restored, store, shown,
        hidden: one.nodes['[data-replay-control-palette-wrap]'].hidden}));
    """, None)
    assert got["initial"] == {"palette": "green-red", "colors": {"a": [92, 207, 143], "b": [217, 83, 79]},
                               "vars": {"--replay-ctl-1": "#5ccf8f", "--replay-ctl-2": "#d9534f"}}
    assert got["changed"] == {"palette": "blue-orange", "paint": None,
                               "colors": {"a": [57, 135, 229], "b": [217, 89, 38]}, "draws": 1,
                               "vars": {"--replay-ctl-1": "#3987e5", "--replay-ctl-2": "#d95926"}}
    assert got["restored"] == {"palette": "blue-orange", "colors": got["changed"]["colors"]}
    assert got["store"]["replay.controlPalette"] == "blue-orange"
    assert got["shown"] and got["hidden"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_control_palette_storage_errors_fall_back_without_interrupting_viewer():
    got = run_node(PALETTE_DOM + """
      global.localStorage = {getItem() {throw Error('blocked');}, setItem() {throw Error('blocked');}};
      const one = viewer(), select = one.nodes['[data-replay-control-palette]'];
      const initial = select.value;
      select.value = 'blue-orange'; select.handlers.change();
      const two = viewer();
      process.stdout.write(JSON.stringify({initial, restored: two.v.controlColors(), draws: one.draws()}));
    """, None)
    assert got == {"initial": "green-red", "restored": {"a": [92, 207, 143], "b": [217, 83, 79]}, "draws": 1}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("palette,first,second", [
    ("green-red", [92, 207, 143], [217, 83, 79]),
    ("blue-orange", [57, 135, 229], [217, 89, 38]),
    ("purple-yellow", [155, 107, 255], [242, 194, 48]),
    ("teal-coral", [31, 184, 201], [255, 122, 89]),
])
def test_control_palette_maps_linked_teams_independently_of_side(palette, first, second):
    got = run_node(PALETTE_DOM + """
      let input = ''; process.stdin.on('data', d => input += d).on('end', () => {
        const palette = JSON.parse(input);
        global.localStorage = {getItem: k => k === 'replay.controlPalette' ? palette : null};
        const {v} = viewer();
        const unlinked = v.controlColors();
        v.linked = {players: {0: {side: 'A', team: 'team-2'}, 5: {side: 'B', team: 'team-1'}}};
        process.stdout.write(JSON.stringify({unlinked, linked: v.controlColors()}));
      });
    """, palette)
    assert got == {"unlinked": {"a": first, "b": second}, "linked": {"a": second, "b": first}}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_borders_toggle_defaults_on_persists_and_reaches_both_layers():
    got = run_node(PALETTE_DOM + """
      const store = {};
      global.localStorage = {getItem: k => store[k] ?? null, setItem: (k, v) => {store[k] = v;}};
      const one = viewer(), C = require(require('path').join(require('path').dirname(process.argv[1]), 'replay_control.js'));
      const calls = [];
      C.paintStates = (...args) => calls.push(['states', args[5]]);
      C.paintUnknown = (...args) => calls.push(['unknown', args[7]]);
      const parsed = {times: [0], walk: [0], unknown_a: true, unknown_b: true};
      const paint = v => {
        v.controlCache = {ready: () => ({parsed, cursor: {states: () => [1], unknown: () => [1]}})};
        v.layers.control = true;
        v.controlCanvas = () => ({ctx: {createImageData: () => ({data: []}), putImageData() {}}});
        v.drawControl({save() {}, restore() {}, drawImage() {}}, 512, []);
      };
      const box = one.nodes['[data-replay-control-borders]'], wrap = one.nodes['[data-replay-control-borders-wrap]'];
      const initial = {checked: box.checked, hidden: wrap.hidden};
      paint(one.v);
      box.checked = false; box.handlers.change();
      const after = {paint: one.v.controlPaint, draws: one.draws(), stored: store['replay.controlBorders']};
      paint(one.v);
      const two = viewer();
      const restored = two.nodes['[data-replay-control-borders]'].checked;
      one.v.layers.control = true; one.v.refreshControl();
      const shown = !wrap.hidden;
      process.stdout.write(JSON.stringify({initial, after, restored, shown, calls}));
    """, None)
    assert got["initial"] == {"checked": True, "hidden": True}
    assert got["after"] == {"paint": None, "draws": 1, "stored": "off"}
    assert got["restored"] is False and got["shown"] is True
    assert got["calls"] == [["states", True], ["unknown", True], ["states", False], ["unknown", False]]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_arena_decoding_room_frame_and_asset_urls():
    room = {"centre": [-5000, 0], "size_m": [18, 28],
            "starts": {"iso": [-5000, 100], "target": [-5000, -110]}, "outline": None}
    got = run_node(r"""
      const R = require(process.argv[1]), fs = require('fs');
      const v = Object.create(R.ReplayViewer.prototype);
      v.options = {assetUrl: u => u === '/icon.png' ? 'data:image/png;base64,AA==' : u};
      const box = {x: 10, y: 20, w: 180, h: 280};
      const wide = {x: 10, y: 20, w: 280, h: 180};
      const table = JSON.parse(fs.readFileSync(process.argv[1].replace(/js[\\/]replay.js$/, 'data/abilities.json')));
      console.log(JSON.stringify({room: R.ARENA_ROOM, decoded: R.decodeArena({hz:2, arena:{'1':[
        {t0:10,x:[-5000,2,-1],y:[100,-20,5],yaw:[350,20,-5]}]}}), old: R.decodeArena({}),
        iso:R.arenaPoint(-5000,100,box,R.ARENA_ROOM), target:R.arenaPoint(-5000,-110,box,R.ARENA_ROOM),
        wideIso:R.arenaPoint(-5000,100,wide,R.ARENA_ROOM),
        wideTarget:R.arenaPoint(-5000,-110,wide,R.ARENA_ROOM),
        outside:R.arenaPoint(-99999,99999,box,R.ARENA_ROOM),
        asset:v.assetSrc('/icon.png'), fallback:v.assetSrc('/other.png'),
        kit:R.abilitySlots(table,'Cypher').find(k=>k.key==='E')}));
    """, {})
    assert got["room"] == room
    assert json.loads((WEBAPP / "app/static/data/arena.json").read_text()) == room
    assert got["old"] is None
    assert got["decoded"] == {"1": [[{"t": 10, "x": -5000, "y": 100, "yaw": 350},
                                     {"t": 10.5, "x": -4998, "y": 80, "yaw": 10},
                                     {"t": 11, "x": -4999, "y": 85, "yaw": 5}]]}
    assert got["iso"]["y"] < got["target"]["y"]
    assert got["wideIso"]["x"] < got["wideTarget"]["x"]
    assert 10 <= got["outside"]["x"] <= 190 and 20 <= got["outside"]["y"] <= 300
    assert got["asset"].startswith("data:image/png;") and got["fallback"] == "/other.png"
    assert got["kit"]["name"] == "Spycam"


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("map_name", ["Lotus", "Ascent"])
def test_arena_inset_real_minimaps_default_to_bottom_left_with_visible_gap(map_name):
    n, size = 256, 768
    with Image.open(WEBAPP / "app/static/img/maps" / f"{map_name}.png") as image:
        alpha = list(image.convert("RGBA").resize((n, n), Image.BILINEAR).getchannel("A").getdata())
    opaque = [(i % n, i // n) for i, value in enumerate(alpha) if value > 16]
    x0, x1 = min(x for x, _ in opaque), max(x for x, _ in opaque)
    y0, y1 = min(y for _, y in opaque), max(y for _, y in opaque)
    side = max(x1 - x0, y1 - y0) + 2 * 0.04 * n
    unit = size / n
    view = {"size": size, "k": min(3, n / side),
            "ox": max(0, (x0 + x1 - side) / 2) * unit,
            "oy": max(0, (y0 + y1 - side) / 2) * unit}
    box = run_node(r"""
      const R = require(process.argv[1]);
      let input = ''; process.stdin.on('data', d => input += d).on('end', () => {
        const p = JSON.parse(input);
        console.log(JSON.stringify(R.placeInset(p.alpha, 256, p.view, 18/28)));
      });
    """, {"alpha": alpha, "view": view})
    assert not box["over_map"]
    assert box["x"] == pytest.approx(0)
    assert box["y"] + box["h"] == pytest.approx(size)
    assert min(box["w"], box["h"]) >= 0.15 * size
    left = (box["x"] / view["k"] + view["ox"]) / unit
    top = (box["y"] / view["k"] + view["oy"]) / unit
    right = left + box["w"] / view["k"] / unit
    bottom = top + box["h"] / view["k"] / unit
    assert not any(math.floor(left - 8) <= x < math.ceil(right + 8)
                   and math.floor(top - 8) <= y < math.ceil(bottom + 8) for x, y in opaque)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("distance, at_left", [(5, False), (9, True)])
def test_arena_inset_default_margin_is_eight_cells(distance, at_left):
    got = run_node(r"""
      const R = require(process.argv[1]), n = 256;
      let input = ''; process.stdin.on('data', d => input += d).on('end', () => {
        const distance = JSON.parse(input), alpha = new Uint8Array(n*n);
        alpha[(n-1)*n + Math.ceil(n*0.15) + distance] = 255;
        const view = {k:1, ox:0, oy:0, size:n};
        // Hold the minimum fixed to isolate the default clearance margin.
        console.log(JSON.stringify({box:R.placeInset(alpha,n,view,18/28,{minSize:0.15}),
          narrow:R.placeInset(alpha,n,view,18/28,{minSize:0.15,margin:2})}));
      });
    """, distance)
    assert not got["box"]["over_map"]
    assert (got["box"]["x"] == 0) is at_left
    assert got["narrow"]["x"] == 0


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_arena_inset_prefers_corners_then_empty_space_with_pixel_margin():
    got = run_node(r"""
      const R = require(process.argv[1]), n=256;
      const cases = [
        (x,y)=>x>=125 || y<125,
        (x,y)=>x<131 || y<125,
        (x,y)=>x>=125 || y>=125,
        ()=>true];
      const results=cases.map(blocked=>{
        const alpha=Uint8Array.from({length:n*n},(_,i)=>blocked(i%n,Math.floor(i/n))?255:0);
        const b=R.placeInset(alpha,n,{k:1,ox:0,oy:0,size:256},18/28);
        let clear=true;
        if(!b.over_map) for(let y=0;y<n;y++) for(let x=0;x<n;x++)
          if(alpha[y*n+x]>16 && x+1>b.x-8 && x<b.x+b.w+8 && y+1>b.y-8 && y<b.y+b.h+8) clear=false;
        return {b,clear};
      });
      console.log(JSON.stringify(results));
    """, {})
    assert got[0]["b"]["x"] == 0 and got[0]["b"]["y"] > 125
    assert got[1]["b"]["x"] > 131 and got[1]["b"]["y"] > 125
    assert got[2]["b"]["x"] < 125 and got[2]["b"]["y"] < 125
    assert all(r["clear"] for r in got)
    assert not any(r["b"].get("over_map") for r in got[:3])
    assert got[3]["b"]["over_map"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_arena_inset_rotates_into_a_wide_gap_and_respects_zoom_and_alpha_threshold():
    got = run_node(r"""
      const R=require(process.argv[1]),n=256;
      // Only a landscape box of usable size fits this central horizontal gap.
      const alpha=Uint8Array.from({length:n*n},(_,i)=>{
        const x=i%n,y=Math.floor(i/n);return x>=20&&x<236&&y>=85&&y<155?16:255;
      });
      const wide=R.placeInset(alpha,n,{k:1,ox:0,oy:0,size:256},18/28,{minSize:0.22,margin:2});
      const zoomAlpha=Uint8Array.from({length:n*n},(_,i)=>{
        const x=i%n,y=Math.floor(i/n);return x<96&&y>=90?0:255;
      });
      const view={k:2,ox:128,oy:64,size:1024};
      const b=R.placeInset(zoomAlpha,n,view,18/28);
      let clear=true;
      for(let y=0;y<n;y++)for(let x=0;x<n;x++)if(zoomAlpha[y*n+x]>16 &&
        x+1>(b.x/view.k+view.ox)/4-8 && x<(b.x/view.k+view.ox+b.w/view.k)/4+8 &&
        y+1>(b.y/view.k+view.oy)/4-8 && y<(b.y/view.k+view.oy+b.h/view.k)/4+8)clear=false;
      console.log(JSON.stringify({wide,b,clear,fallback:R.placeInset(null,n,view,18/28)}));
    """, {})
    assert got["wide"]["w"] > got["wide"]["h"] >= 256 * 0.22
    assert not got["wide"]["over_map"]
    assert got["b"]["x"] == 0 and got["b"]["y"] + got["b"]["h"] == pytest.approx(1024)
    assert not got["b"]["over_map"] and got["clear"]
    assert got["fallback"]["over_map"]
    assert min(got["fallback"]["w"], got["fallback"]["h"]) == pytest.approx(1024 * 0.15)


def test_standalone_embeds_arena_and_original_icon_tables(condensed):
    page = standalone.render(condensed.rounds)
    payload = json.loads(page.split("window.REPLAY_DATA = ", 1)[1].split(";\n", 1)[0])
    url = "/static/img/abilities/iso/ultimate.png"
    assert payload["assets"][url].startswith("data:image/png;base64,")
    assert payload["abilityIcons"]["Iso"]["Kill Contract"] == url
    assert payload["gunIcons"] and payload["arenaRoom"]["size_m"] == [18, 28]
    assert "assetUrl: function" in page and "arenaRoom: data.arenaRoom" in page


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_embedded_arena_assets_reach_canvas_kit_guns_and_util_list():
    got = run_node(r"""
      const R=require(process.argv[1]), fs=require('fs');
      global.getComputedStyle=()=>({getPropertyValue:()=>''});
      global.Image=class {constructor(){this.complete=true;this.naturalWidth=32;}};
      const tables=JSON.parse(fs.readFileSync(process.argv[1].replace(/js[\\/]replay.js$/, 'data/abilities.json')));
      const v=Object.create(R.ReplayViewer.prototype);
      v.options={abilityIcons:tables,gunIcons:{Vandal:'/static/img/weapons/vandal.png'},
        assetUrl:url=>'data:image/png;base64,'+url.split('/').pop()};
      v.icons={};v.ui={board:{},util:{}};v.t=5;v.linked={players:{1:{team:'team-1'}}};
      const blob={players:[{slot:1,agent:'Cypher',side:'A'}],alive:{1:[[0,null,'spawn']]},
        t_end:90,kills:[],util:[]};
      v.current={blob,extras:R.extrasFromUtil([{k:'shot',t:1,by:1,gun:'Vandal'}])};
      v.current.state=R.indexRoundState(blob,[]);
      v.utilItems=()=>[{t:1,slot:1,agent:'Cypher',ability:'Spycam',label:'Spycam'}];
      v.renderBoard();v.renderUtilList();
      const badge=v.abilityIcon('Iso','Kill Contract');
      console.log(JSON.stringify({board:v.ui.board.innerHTML,util:v.ui.util.innerHTML,src:badge.src,
        gun:R.gunHtml({gun:'Vandal',held:true},v.options.gunIcons,v.assetSrc.bind(v))}));
    """, {})
    assert 'src="data:image/png;base64,ability2.png"' in got["board"]
    assert 'src="data:image/png;base64,ultimate.png"' in got["board"]
    assert "data:image/png;base64,vandal.png" in got["board"]
    assert 'src="data:image/png;base64,ability2.png"' in got["util"]
    assert got["src"] == "data:image/png;base64,ultimate.png"
    assert "data:image/png;base64,vandal.png" in got["gun"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_js_decoder_matches_the_python_decoder(condensed):
    blob = condensed.rounds[1]
    expected = {slot: [[list(s) for s in fmt.decode_segment(seg, blob["hz"])] for seg in segments]
                for slot, segments in blob["tracks"].items()}
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const blob = JSON.parse(input);
        const tracks = R.decodeRound(blob);
        const out = {};
        for (const slot of Object.keys(tracks)) out[slot] = tracks[slot].map(seg => seg.map(s => [s.t, s.u, s.v, s.yaw]));
        process.stdout.write(JSON.stringify(out));
      });"""
    got = run_node(script, blob)
    assert got.keys() == expected.keys()
    for slot in expected:
        for mine, theirs in zip(got[slot], expected[slot]):
            assert len(mine) == len(theirs)
            for a, b in zip(mine, theirs):
                assert a[0] == pytest.approx(b[0], abs=1e-6) and a[1:] == b[1:]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_js_position_alive_and_version_helpers(condensed):
    blob = condensed.rounds[1]
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const blob = JSON.parse(input);
        const tracks = R.decodeRound(blob);
        const seg = tracks["0"][0];
        const mid = (seg[10].t + seg[11].t) / 2;
        const at = R.trackAt(tracks["0"], mid);
        const after = R.trackAt(tracks["5"], 10.0 + 1.5);   // slot 5 died at 10 s: last known
        const gone = R.trackAt(tracks["5"], 10.0 + 2.5);    // ...and hidden after 2 s
        let refused = false;
        try { R.decodeRound(Object.assign({}, blob, {v: 99})); } catch (e) { refused = true; }
        process.stdout.write(JSON.stringify({
          mid_u: at.u, expect_u: (seg[10].u + seg[11].u) / 2, live: at.live,
          after_live: after && after.live, gone: gone,
          alive5: R.aliveAt(blob.alive["5"], 5, blob.t_end), dead5: R.aliveAt(blob.alive["5"], 20, blob.t_end),
          yaw: R.lerpYaw(350, 10, 0.5), refused: refused }));
      });"""
    got = run_node(script, blob)
    assert got["mid_u"] == pytest.approx(got["expect_u"]) and got["live"] is True
    assert got["after_live"] is False and got["gone"] is None
    assert got["alive5"]["flags"] == ["uncertain"] and got["dead5"] is None
    assert got["yaw"] == pytest.approx(0) and got["refused"] is True


def test_the_standalone_page_embeds_every_round_and_no_identity(condensed, tmp_path):
    page = standalone.render(condensed.rounds)
    assert page.count('class="replay-round"') == 0, "the round strip is built by the script"
    data = json.loads(page.split("window.REPLAY_DATA = ", 1)[1].split(";\n", 1)[0])
    assert sorted(data["rounds"], key=int) == ["1", "2", "3"]
    assert data["map"].startswith("data:image/png;base64,")
    assert all(uri and uri.startswith("data:image/png;base64,") for uri in data["icons"].values())
    assert MATCH_UUID not in page.lower() and "00000000-0000-4000-8000-0000000000" not in page
    assert "https://" not in page.split("<script>", 1)[1], "nothing is fetched from the network"


@pytest.mark.parametrize('name', ['Ascent', 'Sunset', 'Split', 'Summit', 'Lotus', 'Abyss', 'Haven'])
def test_feature_panel_covers_supported_maps_in_both_viewer_modes(condensed, name):
    import copy
    other = copy.deepcopy(condensed.rounds)
    for data in other.values():
        data['map'] = name
    page = standalone.render(other)
    supported = name != 'Haven'
    assert ('data-replay-panel="features"' in page) == supported
    assert ('data-replay-layer="features"' in page) == supported
    template = Environment(loader=FileSystemLoader(str(WEBAPP/'app'/'templates'))).get_template('replays/_player.html')
    page = template.render(replay={'map_name': name}, linked=True)
    for marker in ('data-replay-panel="features"', 'data-replay-layer="features"',
                   'data-replay-features-state', 'data-replay-features-events', 'data-replay-features-status'):
        assert (marker in page) == supported


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_ascent_opening_model_and_reversal_remain_visible():
    feature = {'initial': 'closed', 'closing_s': 5, 'events': [
        {'t': 8, 'state': 'opening'}, {'t': 11, 'state': 'closing'}, {'t': 20, 'state': 'closed'}]}
    script = """
      const R = require(process.argv[1]);
      let text=''; process.stdin.on('data', d=>text+=d).on('end', ()=>{
        const f=JSON.parse(text);
        process.stdout.write(JSON.stringify([10.5,11,19,20].map(t=>R.mapFeatureState(f,t))));
      });"""
    assert run_node(script, feature) == [
        {'state': 'opening', 'closure': .5, 'modeled': True, 'pending': False},
        {'state': 'closing', 'closure': None, 'modeled': True, 'pending': True},
        {'state': 'closing', 'closure': None, 'modeled': True, 'pending': True},
        {'state': 'closed', 'closure': 1, 'modeled': False, 'pending': False}]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize('start,pending', [(3.008, False), (3.009, True)])
def test_viewer_full_motion_is_done_on_the_millisecond_clock(start, pending):
    # Branch review B2, as ascent_features.state_at: 8.008 - 3.008 is 4.999999999999999 in floats.
    feature = {'initial': 'closed', 'closing_s': 5, 'events': [
        {'t': start, 'state': 'opening'}, {'t': 8.008, 'state': 'closing'}]}
    script = """
      const R = require(process.argv[1]);
      let text=''; process.stdin.on('data', d=>text+=d).on('end', ()=>{
        process.stdout.write(JSON.stringify(R.mapFeatureState(JSON.parse(text), 9)));
      });"""
    assert run_node(script, feature)['pending'] is pending


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_feature_panel_seek_rows_escape_labels_and_old_replays_explain_reparse():
    feature = {'key':'ascent_market','name':'<img src=x>', 'initial':'open', 'closing_s':5,
               'events':[{'t':1,'state':'closing'}]}
    script = """
    const R = require(process.argv[1]);
    let text=''; process.stdin.on('data',d=>text+=d).on('end',()=>{
      const viewer=Object.create(R.ReplayViewer.prototype);
      viewer.ui={featuresEvents:{},featuresState:{},featuresStatus:{}};
      viewer.current={blob:{map_features:{v:1,status:'decoded',features:[JSON.parse(text)]}}};
      viewer.layers={features:false}; viewer.t=3.5; viewer.number=1;
      viewer.controlCache={ready:()=>({status:'ok',parsed:{header:{map_features:{keys:['ascent_market']}}}})};
      viewer.renderMapFeatureEvents(); viewer.drawMapFeatures({},1,1,[]);
      const out={events:viewer.ui.featuresEvents.innerHTML,state:viewer.ui.featuresState.innerHTML,
                 status:viewer.ui.featuresStatus.textContent};
      viewer.current={blob:{}}; viewer.renderMapFeatureEvents(); viewer.drawMapFeatures({},1,1,[]);
      out.old=viewer.ui.featuresEvents.innerHTML; out.unavailable=viewer.ui.featuresStatus.textContent;
      process.stdout.write(JSON.stringify(out));
    });"""
    got = run_node(script, feature)
    assert 'data-seek-t="1"' in got['events'] and '1.000s' in got['events']
    assert '&lt;img src=x&gt;' in got['events'] and '<img' not in got['events']
    assert '50% closed (model)' in got['state'] and '<img' not in got['state']
    assert 'Control: includes <img src=x>' in got['status']  # textContent, never HTML
    assert 'parsed again' in got['old'] and 'unavailable' in got['unavailable']


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_current_feature_labels_apply_to_calculated_events_without_mutating_archive():
    script = """
      const R=require(process.argv[1]);
      const v=Object.create(R.ReplayViewer.prototype);
      const f={key:'feature-1',name:'feature-1',mode:'reducer_trace',initial:'open',
        events:[{t:1,state:'closed',moving:false,blocks_movement:true}]};
      const original=JSON.stringify(f);
      v.options={control:{feature_names:{'feature-1':'Cave <door>'}}};
      v.current={blob:{}};v.number=1;v.t=2;v.layers={features:false};
      v.ui={featuresEvents:{},featuresState:{},featuresStatus:{}};
      v.controlCache={ready:()=>({status:'ok',parsed:{header:{map_features:{keys:['feature-1'],features:[f]}}}})};
      v.renderMapFeatureEvents();v.drawMapFeatures({},1,1,[]);
      const out={events:v.ui.featuresEvents.innerHTML,state:v.ui.featuresState.innerHTML,
        status:v.ui.featuresStatus.textContent,unchanged:JSON.stringify(f)===original};
      v.options.control.feature_names['feature-1']='Renamed door';v.renderMapFeatureEvents();
      out.renamed=v.ui.featuresEvents.innerHTML;
      delete v.options.control.feature_names;out.fallback=v.mapFeatureName(f);
      process.stdout.write(JSON.stringify(out));
    """
    got=run_node(script,{})
    assert 'Cave &lt;door&gt;' in got['events'] and 'Cave &lt;door&gt;' in got['state']
    assert 'Control: includes Cave <door>' in got['status']
    assert '<door>' not in got['events'] and got['unchanged']
    assert 'Renamed door' in got['renamed'] and got['fallback']=='feature-1'


def test_the_standalone_script_writes_blobs_from_a_folder(condensed, tmp_path):
    folder = tmp_path / "blobs"
    folder.mkdir()
    for n, data in condensed.encoded_rounds().items():
        (folder / f"{n}.json.gz").write_bytes(data)
    out = tmp_path / "page.html"
    assert standalone.main(["--blobs", str(folder), "--out", str(out)]) == 0
    assert out.stat().st_size > 10_000


def test_the_page_templates_parse_and_the_partial_renders():
    env = Environment(loader=FileSystemLoader(str(WEBAPP / "app" / "templates")))
    env.get_template("replays/replay.html")  # extends base.html; parses without the site's globals
    html = env.get_template("replays/_player.html").render(replay={"map_name": "Ascent", "round_numbers": [1, 2]},
                                                         linked=False)
    for hook in ("data-replay-canvas", "data-replay-play", "data-replay-scrub", "data-replay-strip",
                 "data-replay-prev", "data-replay-next", "data-replay-speed", "data-replay-ticks"):
        assert hook in html
    assert "Not linked to a match on this site" in html and "<nav" not in html


@pytest.mark.parametrize("linked", [False, True], ids=["unlinked", "linked"])
def test_round_navigation_buttons_are_at_the_ends_of_the_controls(linked):
    import re

    env = Environment(loader=FileSystemLoader(str(WEBAPP / "app" / "templates")))
    html = env.get_template("replays/_player.html").render(
        replay={"map_name": "Ascent", "round_numbers": [1, 2]}, linked=linked,
    )
    controls = re.search(r'<div class="replay-controls">(.*?)</div>', html, re.S).group(1)
    buttons = re.findall(r'<button\b([^>]*)>(.*?)</button>', controls, re.S)
    assert "data-replay-prev" in buttons[0][0].split()
    assert buttons[0][1].strip() == "Previous round"
    assert "data-replay-next" in buttons[-1][0].split()
    assert buttons[-1][1].strip() == "Next round"
    for attrs, _ in (buttons[0], buttons[-1]):
        assert 'type="button"' in attrs and 'class="replay-button"' in attrs
    prev = re.search(r"\bdata-replay-prev(?=[\s>])", controls).start()
    next_ = re.search(r"\bdata-replay-next(?=[\s>])", controls).start()
    assert prev < controls.index("data-replay-play")
    assert next_ > controls.index("data-replay-clock")
    if linked:
        assert next_ > controls.index("data-replay-badge")
    for hook in ("data-replay-prev", "data-replay-next"):
        assert len(re.findall(rf"\b{hook}(?=[\s>])", html)) == 1

    rounds = html.split('<div class="replay-rounds"', 1)[1].split('\n      </div>', 1)[0]
    assert "data-replay-strip" in rounds
    assert "<button" not in rounds
    assert not any(arrow in rounds for arrow in ("&larr;", "&rarr;", "\u2190", "\u2192"))


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_linked_mode_helpers():
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const abilities = [
          {kind: "Zone", code: "Wraith", name: "4_Smoke", slot: 3, t0: 5, t1: 20},
          {kind: "GameObject", code: "Gumshoe", name: "4_TripWire", slot: 1, t0: 0, t1: null},
          {kind: "GameObject", code: "Gumshoe", name: "4_TripWire_SecondWire", slot: 6, t0: 0, t1: null},
          {kind: "GameObject", code: "Gumshoe", name: "4_TripWire_SecondWire", slot: 1, t0: 0.2, t1: null},
          {kind: "Projectile", code: "Wraith", name: "4_Smoke", slot: 3, t0: 4, t1: 5},
          {kind: "Bomb", code: "", name: "Spike", slot: 2, t0: 40, t1: null},
          {kind: "GameObject", code: "Newagent", name: "Q_Thing", slot: 0, t0: 1, t1: 2}
        ];
        process.stdout.write(JSON.stringify({
          styles: abilities.map(a => R.abilityStyle(a).shape),
          label: R.abilityStyle(abilities[6]).label,
          at10: R.abilitiesAt(abilities, 10, 90).length, at95: R.abilitiesAt(abilities, 95, 90).length,
          open: R.abilitiesAt(abilities, 89, 90).length,
          timePairing: typeof R.pairWires,
          signed: [R.signed(12.4), R.signed(-3.6), R.signed(0), R.signed(null)],
          tally: R.tallyAt([{t: 1, killer: 0, victim: 5}, {t: 2, killer: 5, victim: 5}, {t: 9, killer: 1, victim: 6}], 5)
        }));
      });"""
    got = run_node(script, {})
    # a projectile is drawn on its own layer since the 2026-10-05 review (item 23), never hidden outright
    assert got["styles"] == ["smoke", "wire", "hidden", "hidden", "projectile", "spike", "badge"]
    assert got["label"] == "Q Thing"
    assert got["at10"] == 4 and got["at95"] == 0 and got["open"] == 4
    assert got["timePairing"] == "undefined", "trapwire endpoints come from stored rows"
    assert got["signed"] == ["+12", "\u22124", "0", ""]
    assert got["tally"] == {"0": {"k": 1, "d": 0, "a": 0}, "5": {"k": 0, "d": 2, "a": 0}}


def test_hidden_wins_over_a_class_display():
    """The spike panel (`.replay-hud`, display: flex) stayed on screen, showing the last round's defuse,
    after a change of round set it `hidden`: an author `display` beats the browser's own [hidden] rule."""
    import re

    css = (WEBAPP / "app" / "static" / "css" / "style.css").read_text(encoding="utf-8")
    assert re.search(r"(^|\n)\[hidden\]\s*\{\s*display:\s*none\s*!important;?\s*\}", css)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_sentinel_utility_goes_down_when_its_owner_dies():
    """Placed sentinel utility dies with its owner (the engine's Q71 set): the viewer greys it from the
    owner's death on. Other utility, and a live owner's, stays up."""
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const alive = {"3": [[0, 20, "kill"]], "4": [[0, null, "round_end"]]};
        const util = (code, name, slot) => ({kind: "GameObject", code: code, name: name, slot: slot});
        const down = (a, t) => R.utilDownAt(a, alive, t, 90);
        const trip = util("Gumshoe", "4_TripWire", 3);
        process.stdout.write(JSON.stringify({
          trip: [down(trip, 10), down(trip, 20.5), down(trip, 60)],
          set: [down(util("Gumshoe", "E_PossessableCamera", 3), 30), down(util("Killjoy", "E_Turret", 3), 30),
                down(util("Killjoy", "Q_StealthAlarmbot", 3), 30), down(util("Deadeye", "E_Trap", 3), 30)],
          live_owner: down(util("Gumshoe", "4_TripWire", 4), 60),
          not_sentinel: [down(util("Wraith", "4_Smoke", 3), 30), down(util("Hunter", "E_Drone", 3), 30)],
          no_owner: down(util("Gumshoe", "4_TripWire", null), 30)
        }));
      });"""
    got = run_node(script, {})
    assert got["trip"] == [False, True, True]
    assert got["set"] == [True, True, True, True]
    assert got["live_owner"] is False
    assert got["not_sentinel"] == [False, False]
    assert got["no_owner"] is False


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_timed_ability_runs_its_timer_over_its_kinds_full_run():
    """The ring on a smoke: the share of its kind's `full` run left, 1 at its spawn, gone at its close. Two casts of
    the same kind show the same ring until one closes, so a smoke cut short tells nothing early. No ring for a row
    without `full`, one that lasts the round, or one that toggles (`on` spans), whose close says nothing ahead."""
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const smoke = {t0: 10, t1: 25, full: 15}, cut = {t0: 10, t1: 15, full: 15};
        process.stdout.write(JSON.stringify({
          smoke: [R.timeLeft(smoke, 10), R.timeLeft(smoke, 17.5), R.timeLeft(smoke, 25), R.timeLeft(smoke, 26)],
          cut: [R.timeLeft(cut, 12), R.timeLeft(smoke, 12), R.timeLeft(cut, 16)],
          early: R.timeLeft(smoke, 8),
          old: R.timeLeft({t0: 10, t1: 25}, 12),
          round: [R.timeLeft({t0: 10, t1: null, full: 15}, 20), R.timeLeft({t0: 10, full: 15}, 20)],
          toggled: R.timeLeft({t0: 10, t1: 40, full: 30, on: [[10, 20], [30, 40]]}, 15),
          instant: R.timeLeft({t0: 10, t1: 10, full: 15}, 10)
        }));
      });"""
    got = run_node(script, {})
    assert got["smoke"] == [1, 0.5, 0, None]
    assert got["cut"][0] == got["cut"][1] == pytest.approx(13 / 15) and got["cut"][2] is None
    assert got["early"] is None
    assert got["old"] is None
    assert got["round"] == [None, None]
    assert got["toggled"] is None
    assert got["instant"] is None


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_unit_runs_its_full_life_and_devices_face_and_switch_off():
    """A drone's timer runs over its full life from its spawn (an Owl Drone's 7.1 s) whatever its row's close says; a
    turret faces its last yaw sample by t (the first before any); a Killjoy device is off inside its `off` spans."""
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const drone = R.abilityStyle({kind: "Pawn", code: "Hunter", name: "E_Drone"});
        const turret = {yaw: 90, yaws: [[5, 10], [8, 200]]};
        const off = {off: [[10, 12], [20, null]]};
        process.stdout.write(JSON.stringify({
          life: drone.life, run: [R.runLeft(3, 7.1, 3), R.runLeft(3, 7.1, 6.55), R.runLeft(3, 7.1, 10.2), R.runLeft(3, 7.1, 2)],
          yaw: [R.yawAt(turret, 4), R.yawAt(turret, 6), R.yawAt(turret, 9), R.yawAt({yaw: 90}, 4), R.yawAt({}, 4)],
          off: [R.deviceOffAt(off, 9), R.deviceOffAt(off, 11), R.deviceOffAt(off, 12), R.deviceOffAt(off, 50),
                R.deviceOffAt({}, 11)]
        }));
      });"""
    got = run_node(script, {})
    assert got["life"] == 7.1
    assert got["run"][0] == 1 and got["run"][1] == pytest.approx(0.5) and got["run"][2:] == [None, None]
    assert got["yaw"] == [10, 10, 200, 90, None]
    assert got["off"] == [False, True, False, True, False]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_device_ranges_drawn_are_map_controls():
    """The turret's cone and the alarmbot's and Trademark's trigger radii are the engine's (app/control/engine.py)."""
    from app.control import engine as ce
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const style = (code, name) => R.abilityStyle({kind: "GameObject", code: code, name: name});
        process.stdout.write(JSON.stringify({cone: style("Killjoy", "E_Turret").cone,
          alarmbot: style("Killjoy", "Q_StealthAlarmbot").trip, trap: style("Deadeye", "E_Trap").trip}));
      });"""
    got = run_node(script, {})
    assert got == {"cone": ce.TURRET_HALF, "alarmbot": ce.ALARMBOT_M * 100, "trap": ce.CHAMBER_TRAP_M * 100}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_carried_ults_ring_their_owner_for_their_full_length():
    """NULL/cmd (12.75 s) and Run it Back (11 s) ring their owner from the cast while the row is open and the owner
    lives; Clove's Not Dead Yet rings her for 14.1 s from a revive within 3 s of her death, until a kill. A life that
    starts later (a Sage revive) isn't her ult."""
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const blob = {t_end: 90,
          players: [{slot: 1, agent: "KAY/O"}, {slot: 2, agent: "Phoenix"}, {slot: 3, agent: "Clove"}, {slot: 4, agent: "Clove"}],
          alive: {"1": [[0, 15, "kill"]], "2": [[0, null, "round_end"]],
                  "3": [[0, 20, "kill"], [20.6, 40, "kill"], [50, null, "round_end"]],
                  "4": [[0, 30, "kill"], [30.5, null, "round_end"]]},
          kills: [{t: 26, killer: 4, victim: 9}, {t: 31, killer: 4, victim: 8}]};
        const abilities = [
          {kind: "GameObject", code: "Grenadier", name: "X_UltPulseManager", slot: 1, t0: 10, t1: 22.75},
          {kind: "GameObject", code: "Phoenix", name: "X_ResTarget_Production", slot: 2, t0: 30, t1: 36}];
        const at = (t, slots) => R.carriedAt(abilities, blob, t).filter(c => slots.includes(c.slot))
          .map(c => [c.slot, c.ability, +c.left.toFixed(3), +c.until.toFixed(3)]);
        process.stdout.write(JSON.stringify({kayo: [at(12, [1]), at(16, [1])], phoenix: [at(33, [2]), at(37, [2])],
          clove: [at(27.65, [3, 4]), at(30.8, [4]), at(31.5, [4]), at(35, [3]), at(52, [3])], ult: R.CLOVE_ULT_S}));
      });"""
    got = run_node(script, {})
    assert got["kayo"] == [[[1, "NULL/cmd", round((22.75 - 12) / 12.75, 3), 22.75]], []]   # dead at 15: no ring
    assert got["phoenix"] == [[[2, "Run it Back", round(8 / 11, 3), 36]], []]                # back at 36: gone
    assert got["ult"] == 14.1
    # slot 3 revived 0.6 s after dying: a ring to 34.7 (14.1 s on), past which she lives on to 40 with no ring
    assert got["clove"][0] == [[3, "Not Dead Yet", round((34.7 - 27.65) / 14.1, 3), 34.7]]
    assert got["clove"][3] == []
    # slot 4 revived at 30.5 and got a kill at 31 (her kill at 26 was before): the ring ends with it
    assert got["clove"][1] == [[4, "Not Dead Yet", round((44.6 - 30.8) / 14.1, 3), 31]]
    assert got["clove"][2] == []
    assert got["clove"][4] == []        # slot 3's third life came 10 s after her death: not the ult


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_clove_is_saved_by_an_assist_and_a_reconnect_is_not_her_ult():
    """An assist during Not Dead Yet ends its ring as a kill does (the kill's `assists`); a kill at exactly the
    revive counts; a life after a reconnect (the one before ended "left") is no ult."""
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const blob = {t_end: 90, players: [{slot: 3, agent: "Clove"}, {slot: 4, agent: "Clove"}, {slot: 5, agent: "Clove"}],
          alive: {"3": [[0, 20, "kill"], [20.5, null, "round_end"]], "4": [[0, 10, "left"], [11, null, "round_end"]],
                  "5": [[0, 30, "kill"], [30.5, null, "round_end"]]},
          kills: [{t: 24, killer: 7, victim: 9, assists: [3]}, {t: 30.5, killer: 5, victim: 8}]};
        const at = t => R.carriedAt([], blob, t).map(c => [c.slot, +c.until.toFixed(3)]);
        process.stdout.write(JSON.stringify({early: at(22), late: at(25), reconnect: at(12), same: at(30.5)}));
      });"""
    got = run_node(script, {})
    assert got["early"] == [[3, 24]]          # her assist at 24 saved her
    assert got["late"] == []
    assert got["reconnect"] == []
    assert got["same"] == [[5, 30.5]]         # a kill as she comes back ends it there


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_box_abilities_lie_along_the_yaw_and_high_tide_follows_its_orb():
    """A box runs `len` along the object's yaw from `from` (Fast Lane starts 150 units behind Neon) and `width`
    across it; f0..f1 cut a share of the length. High Tide's wall takes the flight of the same owner's orb thrown
    with it, not another player's or a later one."""
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const round = c => c.map(p => p.map(x => Math.round(x * 100) / 100));
        const night = R.abilityStyle({kind: "GameObject", code: "BountyHunter", name: "X_WaveForm", agent: "Fade"});
        const lane = R.abilityStyle({kind: "GameObject", code: "Sprinter", name: "4_Tunnel", agent: "Neon"});
        const a = {u: 1000, v: 1000, yaw: 0};
        const tide = {kind: "GameObject", code: "Mage", name: "Q_WallManager", slot: 2, t0: 5.9};
        const orb = (slot, t0, u) => ({kind: "Projectile", code: "Mage", name: "Q_Wall", slot, t0, flight: [[t0, u, 0, 0]]});
        process.stdout.write(JSON.stringify({
          night: [night.shape, night.from, night.len, night.width],
          box: round(R.boxCorners(a, night, 0.5)),
          half: round(R.boxCorners({u: 0, v: 0, yaw: 90}, {len: 100, width: 20}, 1, 0.5, 1)),
          lane: [lane.shape, round(R.boxCorners(a, lane, 1))],
          noyaw: R.boxCorners({u: 0, v: 0}, night, 1),
          traces: R.traceWalls([tide, orb(3, 5.9, 1), orb(2, 9.0, 2), orb(2, 6.0, 3), orb(2, 5.7, 4)])
        }));
      });"""
    got = run_node(script, {})
    assert got["night"] == ["box", None, 4000, 2000]
    # 0.5 uv per unit: from the object to 2000 ahead along +u, 500 either side along v
    assert got["box"] == [[1000, 1500], [3000, 1500], [3000, 500], [1000, 500]]
    # yaw 90 runs along +v; the second half of a 100 long, 20 wide box
    assert got["half"] == [[-10, 50], [-10, 100], [10, 100], [10, 50]]
    assert got["lane"] == ["lanes", [[850, 1175], [5500, 1175], [5500, 825], [850, 825]]]
    assert got["noyaw"] is None
    assert got["traces"] == {"0": [[6.0, 3, 0, 0]]}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_players_panel_kit_uses_and_health():
    """The players panel: an agent's kit in C, Q, E, X order from the icon file names; each slot's recorded uses up to
    t (a row with no owner never counts); and health only as proven (full with a round-start seed's total before any
    hit, the hit's figures after one, unknown when the shield isn't proven)."""
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const icons = {Fade: {"Nightfall": "/i/fade/ultimate.png", "Seize": "/i/fade/ability1.png",
                              "Haunt": "/i/fade/ability2.png", "Prowler": "/i/fade/grenade.png", "Odd": "/i/fade/x.png"}};
        const items = [{t: 2, slot: 1, ability: "Haunt", cast: true}, {t: 9, slot: 1, ability: "Haunt", cast: true},
                       {t: 4, slot: 1, ability: "Nightfall", cast: true}, {t: 3, slot: null, ability: "Seize", cast: true}];
        const ps = {version: 1, vitals: {"1": [{t: -10, life: 0, hp: 100, sh: 50, mhp: 100, msh: 50, q: "start"},
                                               {t: 5, life: 0, hp: 60, sh: 0, mhp: 100, msh: 50}],
                                         "2": [{t: 5, life: 0, hp: 60, sh: null, mhp: 100, msh: null}]},
                    damage_taken: {"1": [5], "2": [5]}};
        const blob = {players: [{slot: 1}, {slot: 2}], alive: {"1": [[0, null, "round_end"]], "2": [[0, 8, "kill"]]},
                      t_end: 90, player_state: ps};
        const index = R.indexRoundState(blob, []);
        process.stdout.write(JSON.stringify({
          kit: R.abilitySlots(icons, "Fade").map(k => k.key + ":" + k.name),
          none: R.abilitySlots(icons, "Omen"),
          uses: [R.abilityUses(items, 5), R.abilityUses(items, 10)],
          before: R.hudVitals(index, 1, 3), after: R.hudVitals(index, 1, 6),
          unproven: R.hudVitals(index, 2, 6), dead: R.hudVitals(index, 2, 9),
          badges: [R.armorBadge(R.hudVitals(index, 1, 3)), R.armorBadge(R.hudVitals(index, 1, 6)),
                   R.armorBadge(R.hudVitals(index, 2, 6)),
                   R.armorBadge({armor: 50, shieldPct: 52})]
        }));
      });"""
    got = run_node(script, {})
    # The shield badge is the shield left, not the shield bought: it drops with damage.
    assert got["badges"] == [
        '<span class="replay-pl-armor" title="Shield left 50 of 50 bought">50/50</span>',
        '<span class="replay-pl-armor" title="Shield left 0 of 50 bought">0/50</span>',
        "",
        '<span class="replay-pl-armor" title="Shield left 26 of 50 bought">26/50</span>',
    ]
    assert got["kit"] == ["C:Prowler", "Q:Seize", "E:Haunt", "X:Nightfall"]
    assert got["none"] == []
    assert got["uses"] == [{"1": {"Haunt": 1, "Nightfall": 1}}, {"1": {"Haunt": 2, "Nightfall": 1}}]
    assert got["before"] == {"dead": False, "pct": 100, "total": 150, "armor": 50, "hpPct": 100, "shieldPct": 100,
                             "ohPct": None, "decay": None}
    assert got["after"] == {"dead": False, "pct": 40, "total": 60, "armor": 50, "hpPct": 60, "shieldPct": 0,
                            "ohPct": None, "decay": None}
    assert got["unproven"] == {"dead": False, "pct": None, "total": None, "armor": None, "hpPct": 60,
                               "shieldPct": None, "ohPct": None, "decay": None}
    assert got["dead"]["dead"] is True


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_players_panel_gun_and_light_shield():
    """The gun shown is the latest shot's, else the round's first shot's (marked not fired); light shield fills half
    the shield line."""
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const shots = [{t: 10, slot: 1, gun: "Classic"}, {t: 20, slot: 1, gun: "Vandal"}, {t: 5, slot: 2, gun: "Ghost"}];
        const ps = {version: 1, vitals: {"1": [{t: -10, life: 0, hp: 100, sh: 25, mhp: 100, msh: 25, q: "start"}]},
                    damage_taken: {"1": [50]}};
        const blob = {players: [{slot: 1}], alive: {"1": [[0, null, "round_end"]]}, t_end: 90, player_state: ps};
        const index = R.indexRoundState(blob, []);
        // No round-start seed: before the first hit, the life's first hit proves what was bought (full shield then).
        const ps2 = {version: 1, vitals: {"1": [{t: 30, life: 0, hp: 80, sh: 10, mhp: 100, msh: 50}]},
                     damage_taken: {"1": [30]}};
        const index2 = R.indexRoundState({players: [{slot: 1}], alive: {"1": [[0, null, "round_end"]]}, t_end: 90,
                                          player_state: ps2}, []);
        process.stdout.write(JSON.stringify({
          guns: [3, 10, 15, 25].map(t => R.gunAt(shots, 1, t)), none: R.gunAt(shots, 3, 50),
          emptyHolds: [3, 10, 15, 25].map(t => R.gunAt(shots, 1, t, [])),
          light: R.hudVitals(index, 1, 3).shieldPct, later: R.hudVitals(index2, 1, 10)
        }));
      });"""
    got = run_node(script, {})
    assert got["guns"] == [{"gun": "Classic", "fired": False}, {"gun": "Classic", "fired": True},
                           {"gun": "Classic", "fired": True}, {"gun": "Vandal", "fired": True}]
    assert got["none"] is None
    assert got["emptyHolds"] == got["guns"]
    assert got["light"] == 50
    assert got["later"] == {"dead": False, "pct": 100, "total": 150, "armor": 50, "hpPct": 100, "shieldPct": 100,
                            "ohPct": None, "decay": None}


def _panel_effects(*, hp=100, sh=50, damage=False, overheal=(), decay=(), t=5, alive=None, vitals=None):
    """Draw the real panel with synthetic state; no DOM or server is needed."""
    ps = {"version": 1, "vitals": {"1": [{"t": 0, "life": 0, "hp": hp, "sh": sh, "mhp": 100,
                                          "msh": 50 if sh is not None else None}]},
          "damage_taken": {"1": [1] if damage else []},
          "overheal": {"1": list(overheal)}, "decay": {"1": list(decay)}}
    if vitals is not None:
        ps["vitals"] = vitals
    return run_node("""
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const p = JSON.parse(input);
        const blob = {players: [{slot: 1, agent: "Clove"}], kills: [], t_end: 90,
                      alive: {"1": p.alive || [[0, null, "spawn", []]]}, player_state: p.ps};
        const state = R.indexRoundState(blob, []);
        const v = Object.create(R.ReplayViewer.prototype);
        Object.assign(v, {ui: {board: {}}, linked: {players: {"1": {team: "team-1"}}}, options: {}, t: p.t,
          current: {blob, state, utilList: [], extras: {shots: [], holds: []}}});
        v.slotColor = () => "#fff";
        v.renderBoard();
        const h = R.healthAt(state, 1, p.t), life = R.lifeIndexAt(state, 1, p.t);
        process.stdout.write(JSON.stringify({v: R.hudVitals(state, 1, p.t), html: v.ui.board.innerHTML,
          shown: R.healthShown(h, R.overhealAt(state, 1, p.t, life), R.decayAt(state, 1, p.t, life))}));
      });""", {"ps": ps, "t": t, "alive": alive})


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_panel_overheal_scales_with_hp_and_drain_restores_the_scale():
    points = [{"t": 2, "life": 0, "oh": 50}, {"t": 10, "life": 0, "oh": 0}]
    full = _panel_effects(overheal=points)
    assert full["v"] == {"dead": False, "pct": 100, "total": 200, "armor": 50, "hpPct": 100,
                         "shieldPct": 100, "ohPct": 100, "decay": None}
    assert full["shown"] is True
    assert 'class="replay-pl-hp-fill" title="Health" style="width:66.7%"' in full["html"]
    assert 'class="replay-pl-overheal" title="Overheal 50" style="width:33.3%"' in full["html"]
    drained = _panel_effects(overheal=points, t=11)
    assert drained["v"]["ohPct"] == 0 and drained["v"]["total"] == 150
    assert drained["shown"] is False
    assert 'class="replay-pl-hp-fill" title="Health" style="width:100.0%"' in drained["html"]
    hurt = _panel_effects(hp=60, sh=0, damage=True, overheal=points)
    assert hurt["v"]["total"] == 110
    assert 'title="Health" style="width:40.0%"' in hurt["html"]
    assert _panel_effects(t=1)["v"]["ohPct"] == 0


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("dec,unk,shown_hp", [(45, False, 55), (0, True, 100), (30, True, 70), (150, False, 1)])
def test_panel_decay_segment_unknown_tint_and_text(dec, unk, shown_hp):
    out = _panel_effects(decay=[{"t": 2, "life": 0, "dec": dec, "unk": unk}])
    amount = 100 - shown_hp
    assert out["v"]["decay"] == {"hp": amount, "pct": amount, "unk": unk}
    assert out["v"]["hpPct"] == shown_hp
    assert out["v"]["total"] == shown_hp + 50
    assert f'title="Health after decay, plus shield and overheal">{shown_hp + 50}</span>' in out["html"]
    assert out["shown"] is True
    title = (f"Decayed {amount} (wiki figures)" if amount else "")
    if unk:
        title += ("; " if title else "") + "Decayed (amount not in the wiki)"
    hp_title = "Decayed (amount not in the wiki)" if unk else "Health"
    hp_class = "replay-pl-hp-fill is-decayed" if unk else "replay-pl-hp-fill"
    assert f'class="{hp_class}" title="{hp_title}" style="width:{shown_hp:.1f}%"' in out["html"]
    assert f'class="replay-pl-decay" title="{title}" style="width:{amount:.1f}%"' in out["html"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_panel_combines_all_three_segments_without_hiding_overheal():
    out = _panel_effects(overheal=[{"t": 2, "life": 0, "oh": 50}],
                         decay=[{"t": 2, "life": 0, "dec": 45, "unk": False}])
    assert out["v"]["total"] == 155
    assert 'title="Health" style="width:36.7%"' in out["html"]
    assert 'title="Decayed 45 (wiki figures)" style="width:30.0%"' in out["html"]
    assert 'title="Overheal 50" style="width:33.3%"' in out["html"]
    assert out["html"].index('class="replay-pl-hp-fill"') < out["html"].index('class="replay-pl-decay"') < out["html"].index('class="replay-pl-overheal"')


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("hp", [60, 1])
@pytest.mark.parametrize("sh", [0, 25, None])
@pytest.mark.parametrize("oh", [0, 20])
@pytest.mark.parametrize("dec,unk", [(45, False), (150, False), (30, True), (0, True)])
def test_panel_decay_total_uses_effective_hp_with_partial_or_unknown_shield(hp, sh, oh, dec, unk):
    out = _panel_effects(hp=hp, sh=sh, damage=True,
                         overheal=[{"t": 2, "life": 0, "oh": oh}],
                         decay=[{"t": 2, "life": 0, "dec": dec, "unk": unk}])
    amount = min(dec, max(0, hp - 1))
    assert out["v"]["hpPct"] == hp - amount
    assert out["v"]["decay"] == {"hp": amount, "pct": amount, "unk": unk}
    total = None if sh is None else hp - amount + sh + oh
    assert out["v"]["total"] == total
    printed = "" if total is None else str(total)
    assert f'title="Health after decay, plus shield and overheal">{printed}</span>' in out["html"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_panel_decay_total_uses_the_interpolated_bar_amount_before_rounding():
    out = _panel_effects(decay=[{"t": 2, "life": 0, "dec": 45, "unk": False},
                                {"t": 8, "life": 0, "dec": 0, "unk": False}])
    assert out["v"]["decay"] == {"hp": 22.5, "pct": 22.5, "unk": False}
    assert out["v"]["hpPct"] == 77.5
    assert out["v"]["total"] == 128


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("oh", [0, 20])
@pytest.mark.parametrize("dec,unk", [(90, False), (150, False), (0, True), (0, False)])
def test_panel_undamaged_without_any_vitals_still_shows_decay(oh, dec, unk):
    out = _panel_effects(vitals={}, overheal=[{"t": 2, "life": 0, "oh": oh}],
                         decay=[{"t": 2, "life": 0, "dec": dec, "unk": unk}])
    amount = min(dec, 99)
    assert out["v"] == {"dead": False, "pct": 100, "total": None, "armor": None,
                         "hpPct": 100 - amount, "shieldPct": None, "ohPct": 2 * oh,
                         "decay": {"hp": amount, "pct": amount, "unk": unk} if dec or unk else None}
    scale = 100 / 150 if oh else 1
    hp_class = "replay-pl-hp-fill is-decayed" if unk else "replay-pl-hp-fill"
    hp_title = "Decayed (amount not in the wiki)" if unk else "Health"
    assert f'class="{hp_class}" title="{hp_title}" style="width:{(100 - amount) * scale:.1f}%"' in out["html"]
    if dec:
        assert f'class="replay-pl-decay" title="Decayed {amount} (wiki figures)" style="width:{amount * scale:.1f}%"' in out["html"]
    assert 'class="replay-pl-shield is-unknown"' in out["html"]
    assert 'title="Health after decay, plus shield and overheal"></span>' in out["html"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_panel_damaged_without_vitals_keeps_hp_unknown_despite_decay():
    out = _panel_effects(vitals={}, damage=True, decay=[{"t": 2, "life": 0, "dec": 90, "unk": False}])
    assert out["v"]["hpPct"] is None and out["v"]["total"] is None
    assert out["v"]["decay"] == {"hp": 90, "pct": None, "unk": False}
    assert 'class="replay-pl-bar is-unknown"' in out["html"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_panel_known_hp_and_overheal_survive_unknown_shield():
    out = _panel_effects(hp=80, sh=None, damage=True, overheal=[{"t": 2, "life": 0, "oh": 20}])
    assert out["v"]["total"] is None and out["v"]["shieldPct"] is None
    assert out["v"]["hpPct"] == 80 and out["v"]["ohPct"] == 40
    assert 'class="replay-pl-shield is-unknown"' in out["html"]
    assert 'class="replay-pl-hp-fill" title="Health" style="width:53.3%"' in out["html"]
    assert 'class="replay-pl-overheal" title="Overheal 20" style="width:13.3%"' in out["html"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_panel_effects_do_not_carry_to_a_new_life():
    out = _panel_effects(t=25, alive=[[0, 10, "spawn", []], [20, None, "revive", []]],
                         overheal=[{"t": 2, "life": 0, "oh": 50}],
                         decay=[{"t": 2, "life": 0, "dec": 30, "unk": True}])
    assert out["v"]["ohPct"] == 0 and out["v"]["decay"] is None
    assert out["shown"] is False


def test_panel_health_spans_use_flex_and_dedicated_colour_tokens():
    import re

    css = (WEBAPP / "app" / "static" / "css" / "style.css").read_text(encoding="utf-8")
    bar = re.search(r"\.replay-pl-bar\s*\{([^}]+)\}", css)[1]
    assert "display: flex" in bar and "position: relative" in bar and "overflow: hidden" in bar
    children = re.search(r"\.replay-pl-bar > span\s*\{([^}]+)\}", css)[1]
    assert "flex-shrink: 0" in children
    for kind in ("overheal", "decay"):
        assert f"--replay-{kind}:" in css
        rule = re.search(rf"\.replay-pl-{kind}\s*\{{([^}}]+)\}}", css)[1]
        assert f"var(--replay-{kind})" in rule
    tint = re.search(r"\.replay-pl-hp-fill\.is-decayed\s*\{([^}]+)\}", css)[1]
    assert "var(--replay-decay)" in tint


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_players_panel_gun_icon():
    """A gun in the icon table gets its silhouette before its name; one not in it (Chamber's) is the name alone."""
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const table = {Vandal: "/static/img/weapons/vandal.png"};
        process.stdout.write(JSON.stringify({
          vandal: R.gunHtml({gun: "Vandal", fired: true}, table),
          headhunter: R.gunHtml({gun: "Headhunter", fired: false}, table),
          none: R.gunHtml(null, table)
        }));
      });"""
    got = run_node(script, {})
    assert "--gun-icon:url('/static/img/weapons/vandal.png')" in got["vandal"]
    assert got["vandal"].endswith("></span>Vandal</span>")
    assert "replay-pl-gun-icon" not in got["headhunter"] and "is-unfired" in got["headhunter"]
    assert got["none"] == ""


def test_every_gun_the_replays_name_is_vendored_or_chamber():
    """Every gun the hearing table names has an icon in weapons.json, except Chamber's abilities (no Riot icon)."""
    root = Path(__file__).resolve().parents[2] / "app"
    guns = set(json.loads((root / "control" / "hearing.json").read_text(encoding="utf-8"))["guns"])
    icons = json.loads((root / "static" / "data" / "weapons.json").read_text(encoding="utf-8"))
    assert guns - set(icons) <= {"Headhunter", "Tour de Force", "Compact Pistol"}
    for path in icons.values():
        assert (root / path.removeprefix("/")).is_file()


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_players_panel_gun_icon_for_a_held_knife():
    """A hold row's "Knife" takes the Melee icon and reads as held."""
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        process.stdout.write(JSON.stringify(R.gunHtml({gun: "Knife", held: true}, {Melee: "/static/img/weapons/melee.png"})));
      });"""
    got = run_node(script, {})
    assert "--gun-icon:url('/static/img/weapons/melee.png')" in got
    assert 'title="Held now"' in got and "is-unfired" not in got and got.endswith(">Knife</span>")


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_held_gun_overrides_shots_and_waits_for_each_slots_first_hold():
    got = run_node("""
      const R = require(process.argv[1]);
      const shots = [{slot: 1, t: 10, gun: "Phantom"}, {slot: 2, t: 1, gun: "Ghost"}];
      const holds = [{slot: 1, t: 2, gun: "Classic"}, {slot: 1, t: 9, gun: "Vandal"},
                     {slot: 1, t: 20, gun: "Knife"}];
      process.stdout.write(JSON.stringify({
        guns: [3, 10, 21].map(t => R.gunAt(shots, 1, t, holds)),
        before: R.gunAt(shots, 1, 1, holds), otherSlot: R.gunAt(shots, 2, 10, holds),
        unsorted: R.gunAt(shots, 1, 10, holds.slice().reverse())
      }));""", {})
    assert got["guns"] == [{"gun": "Classic", "held": True}, {"gun": "Vandal", "held": True},
                           {"gun": "Knife", "held": True}]
    assert got["before"] is None
    assert got["otherSlot"] is None
    assert got["unsorted"] == got["guns"][1]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_held_gun_closes_for_abilities_and_stays_within_the_current_life():
    got = run_node("""
      const R = require(process.argv[1]);
      const holds = [{slot: 1, t: 0, gun: "Vandal", cat: "rifle", seed: true},
                     {slot: 1, t: 5, gun: null, cat: "other"},
                     {slot: 1, t: 7, gun: null, cat: "rifle"},
                     {slot: 1, t: 9, gun: "Vandal", cat: "rifle"},
                     {slot: 1, t: 20, gun: "Knife", cat: "melee"}];
      const index = R.indexRoundState({alive: {"1": [[0, 10, "kill"], [15, null, "round_end"]]},
                                      t_end: 90}, []);
      const shots = [{slot: 1, t: 16, gun: "Phantom"}];
      process.stdout.write(JSON.stringify(
        [0, 5, 8, 10, 11, 15, 19, 20].map(t => R.gunAt(shots, 1, t, holds, index))));
      """, {})
    assert got == [{"gun": "Vandal", "held": True}, None, {"gun": "?", "held": True},
                   {"gun": "Vandal", "held": True}, None, None, None, {"gun": "Knife", "held": True}]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_held_ability_names_come_from_the_held_table_never_the_slot_letter():
    tables = {"icons": json.loads((WEBAPP / "app/static/data/abilities.json").read_text(encoding="utf-8")),
              "held": json.loads((WEBAPP / "app/static/data/held_abilities.json").read_text(encoding="utf-8"))}
    got = run_node("""
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const {icons, held} = JSON.parse(input);
        const camera = {slot: 1, t: 5, gun: null, cat: "ability", code: "Gumshoe", key: "E", name: "Camera"};
        const holds = [{slot: 1, t: 0, gun: "Vandal", cat: "rifle"}, camera];
        const at = (hold, agent = "Cypher", table = held) =>
          R.gunAt([], 1, 6, [holds[0], hold], undefined, agent, icons, table);
        const row = (code, key, name) => ({...camera, code, key, name});
        process.stdout.write(JSON.stringify({
          gun: R.gunAt([], 1, 4, holds, undefined, "Cypher", icons, held), camera: at(camera),
          label: R.heldAbilityLabel(camera, "Cypher", icons, held),
          // The replay's letter is not the key: Omen's C/Smoke is Dark Cover (E), Phoenix's C/Molotov Hot Hands.
          omen: at(row("Wraith", "C", "Smoke"), "Omen"), phoenix: at(row("Phoenix", "C", "Molotov_Production"), "Phoenix"),
          raze: at(row("Clay", "C", "ClusterGrenade"), "Raze"), vyse: at(row("Nox", null, "BarbedWire"), "Vyse"),
          passive: at(row("Wushu", null, "Passive_Glide"), "Jett"),
          missing: at(row("Wraith", "C", "Unheard"), "Omen"), noTable: at(camera, "Cypher", {}),
          categories: ["spike", "flex", "defuser", "other"].map(cat => at({slot: 1, t: 5, gun: null, cat})),
          snake: at({slot: 1, t: 5, gun: null, cat: "flex", name: "Snake"}),
          kill_contract: at(row("Sequoia", "X", "ArenaTeleport"), "Iso"),
          // An ability gun named by the shots, capitals and all: Chamber's ult is "Tour De Force" in the kit.
          tour: at({...camera, code: null, key: null, name: "Tour de Force"}, "Chamber"),
          deadlock: at(row("Cable", "E", "CableJam"), "Deadlock")
        }));
      });""", tables)
    assert got["gun"] == {"gun": "Vandal", "held": True}
    assert got["camera"] == {"ability": "Spycam", "held": True}
    assert got["label"] == "Spycam"
    assert got["omen"] == {"ability": "Dark Cover", "held": True}
    assert got["phoenix"] == {"ability": "Hot Hands", "held": True}
    assert got["raze"] == {"ability": "Paint Shells", "held": True}
    assert got["vyse"] == {"ability": "Razorvine", "held": True}
    assert got["passive"] is None
    # Missing from the table: the generic label, which condense reports to Site health.
    assert got["missing"] == got["noTable"] == {"ability": "Ability", "held": True}
    # Whatever is out is named as specifically as the row allows (the owner, Lotus round 1 after the round was
    # decided): the flex by its own name, the defuser; only an unknown item shows nothing.
    assert got["categories"] == [{"ability": "Spike", "held": True}, {"ability": "Flex", "held": True},
                                 {"ability": "Defuser", "held": True}, None]
    assert got["snake"] == {"ability": "Snake flex", "held": True}
    assert got["kill_contract"] == {"ability": "Kill Contract", "held": True}
    assert got["tour"] == {"ability": "Tour De Force", "held": True}
    assert got["deadlock"] == {"ability": "Barrier Mesh", "held": True}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_players_panel_renders_current_holds_and_clears_them_on_revive_and_abilities():
    icons = json.loads((WEBAPP / "app/static/data/abilities.json").read_text(encoding="utf-8"))
    got = run_node("""
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const viewer = Object.create(R.ReplayViewer.prototype);
        const blob = {players: [{slot: 1, agent: "Cypher"}], kills: [], t_end: 90,
                      alive: {"1": [[0, 10, "kill"], [15, null, "round_end"]]}};
        viewer.ui = {board: {}};
        const tables = JSON.parse(input);
        // One made-up entry whose kit name holds markup, to check the label is escaped.
        tables.held.Gumshoe["E/<test>"] = "Wall <test>";
        viewer.options = {abilityIcons: tables.icons, heldAbilities: tables.held};
        viewer.linked = {players: {"1": {team: "team-1"}}};
        viewer.slotColor = () => "#ffffff";
        viewer.current = {blob, state: R.indexRoundState(blob, []), utilList: [],
          extras: R.extrasFromUtil([
            {k: "shot", by: 1, t: 3, gun: "Phantom"},
            {k: "hold", by: 1, t: 0, gun: "Vandal", cat: "rifle", id: "100", gen: 0, seed: true},
            {k: "hold", by: 1, t: 5, gun: null, cat: "other"},
            {k: "hold", by: 1, t: 7, gun: null, cat: "rifle", id: "101", gen: 0},
            {k: "hold", by: 1, t: 9, gun: "Vandal", cat: "rifle", id: "100", gen: 0},
            {k: "hold", by: 1, t: 20, gun: "Knife", cat: "melee", id: "102", gen: 0},
            {k: "hold", by: 1, t: 25, gun: null, cat: "ability", code: "Gumshoe", key: "E", name: "Camera"},
            {k: "hold", by: 1, t: 30, gun: null, cat: "spike"},
            {k: "hold", by: 1, t: 37, gun: null, cat: "flex", name: "Tactibear"},
            {k: "ability", by: 1, t: 21, t1: 90, kind: "GameObject", code: "Gumshoe",
             name: "E_PossessableCamera", possessed: [[27, 28], [32, 33]]},
            {k: "hold", by: 1, t: 35, gun: null, cat: "ability", code: "Gumshoe", key: "E", name: "<test>"}
          ])};
        function gun(t) {
          viewer.t = t;
          viewer.renderBoard();
          const match = viewer.ui.board.innerHTML.match(/<span class="replay-pl-gun[^>]*>[^<]*<\\/span>/);
          return match ? match[0] : null;
        }
        const held = [1, 5, 8, 11, 15, 20].map(gun);
        const util = [26, 27, 31, 32, 36, 38].map(gun);
        delete viewer.current.extras.holds;
        process.stdout.write(JSON.stringify({held, util, fallback: [1, 4].map(gun)}));
      });""", {"icons": icons,
               "held": json.loads((WEBAPP / "app/static/data/held_abilities.json").read_text(encoding="utf-8"))})
    assert got["held"] == ['<span class="replay-pl-gun" title="Held now">Vandal</span>', None,
                           '<span class="replay-pl-gun" title="Held now">?</span>', None, None,
                           '<span class="replay-pl-gun" title="Held now">Knife</span>']
    assert got["util"] == [
        '<span class="replay-pl-gun is-util">Spycam out</span>',
        '<span class="replay-pl-gun is-util" title="Using util now">Watching Spycam</span>',
        '<span class="replay-pl-gun is-util">Spike out</span>',
        '<span class="replay-pl-gun is-util" title="Using util now">Watching Spycam</span>',
        '<span class="replay-pl-gun is-util">Wall &lt;test&gt; out</span>',
        '<span class="replay-pl-gun is-util">Tactibear flex out</span>',
    ]
    assert got["fallback"] == [
        '<span class="replay-pl-gun is-unfired" title="Not fired yet: the gun of their first shot this round">Phantom</span>',
        '<span class="replay-pl-gun" title="Gun of their latest shot (the replay records no live loadout)">Phantom</span>',
    ]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_placed_util_is_off_while_its_owner_is_in_kill_contract():
    """Kill Contract's arena is off the map (z ~ -4990): a sentinel's placed util is off while its owner's live
    track is there, and back on once they are out. Other util, and other owners', are untouched."""
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const seg = (t0, t1, z) => [{t: t0, u: 0, v: 0, yaw: 0, z: z}, {t: t1, u: 0, v: 0, yaw: 0, z: z}];
        const tracks = {"3": [seg(0, 16.3, 40), seg(16.38, 22, -4990), seg(22.1, 60, 40)], "4": [seg(0, 60, 40)]};
        const util = (code, name, slot) => ({kind: "GameObject", code: code, name: name, slot: slot});
        const off = (a, t) => R.utilInArenaAt(a, tracks, t);
        const trip = util("Gumshoe", "4_TripWire", 3);
        process.stdout.write(JSON.stringify({
          trip: [off(trip, 10), off(trip, 18), off(trip, 30)],
          set: ["E_PossessableCamera", "4_TripWire_SecondWire"].map(n => off(util("Gumshoe", n, 3), 18))
            .concat([off(util("Killjoy", "E_Turret", 3), 18), off(util("Killjoy", "Q_StealthAlarmbot", 3), 18),
                     off(util("Deadeye", "E_Trap", 3), 18)]),
          other_owner: off(util("Gumshoe", "4_TripWire", 4), 18),
          not_placed: off(util("Wraith", "4_Smoke", 3), 18),
          no_z: R.inArenaAt([[{t: 0, u: 0, v: 0, yaw: 0}, {t: 9, u: 0, v: 0, yaw: 0}]], 5)
        }));
      });"""
    got = run_node(script, {})
    assert got["trip"] == [False, True, False]
    assert got["set"] == [True, True, True, True, True]
    assert got["other_owner"] is False and got["not_placed"] is False and got["no_z"] is False


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_players_panel_names_a_camera_or_drone_in_use():
    """While a player looks through their camera or flies a drone (its row's `possessed` spans; an open span runs to
    the row's t1), the panel names it in place of the gun."""
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const abilities = [
          {kind: "GameObject", code: "Gumshoe", name: "E_PossessableCamera", slot: 2, t0: 5, t1: 90,
           possessed: [[20, 24], [40, null]]},
          {kind: "GameObject", code: "Hunter", name: "E_Drone", slot: 3, t0: 10, t1: 17, possessed: [[11, 16]]},
          {kind: "GameObject", code: "Gumshoe", name: "4_TripWire", slot: 2, t0: 3, t1: 90}];
        const at = (slot, t) => R.possessingAt(abilities, slot, t);
        process.stdout.write(JSON.stringify({
          cam: [at(2, 10), at(2, 22), at(2, 30), at(2, 60), at(2, 95)], drone: [at(3, 12), at(3, 16.5)],
          other: at(4, 22)
        }));
      });"""
    got = run_node(script, {})
    watching = {"label": "Watching Spycam"}
    assert got["cam"] == [None, watching, None, watching, None]
    assert got["drone"] == [{"label": "Flying Owl Drone"}, None]
    assert got["other"] is None


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_kill_contract_duellists_show_where_they_were_taken():
    """In Kill Contract's off-map arena a duellist shows (and a duel death is marked) at the last place they stood on
    the map before the duel took them; before and after the arena, the track is used as it is."""
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const p = (t, u, z) => ({t: t, u: u, v: 100, yaw: 0, z: z});
        // Walks from u 100 to u 200 by 16.3 s, is in the arena (u 9000) from 16.38 s, back at u 300 from 22.1 s.
        const segs = [[p(0, 100, 40), p(16.3, 200, 40)], [p(16.38, 9000, -4990), p(22, 9000, -4990)],
                      [p(22.1, 300, 40), p(60, 300, 40)]];
        // The duel's loser: its track ends in the arena at its death (20 s), and is last-known there briefly.
        const loser = [[p(0, 500, 40), p(16.3, 600, 40)], [p(16.38, 9100, -4990), p(20, 9100, -4990)]];
        const at = (s, t) => { const a = R.mapPlaceAt(s, t); return a && {u: a.u, arena: !!a.arena, live: a.live}; };
        process.stdout.write(JSON.stringify({
          before: at(segs, 8.15), inside: at(segs, 18), after: at(segs, 30),
          death: at(loser, 20), lastKnown: at(loser, 20.5), none: R.mapPlaceAt([], 5)
        }));
      });"""
    got = run_node(script, {})
    assert got["before"] == {"u": 150, "arena": False, "live": True}
    assert got["inside"] == {"u": 200, "arena": True, "live": True}
    assert got["after"] == {"u": 300, "arena": False, "live": True}
    assert got["death"] == {"u": 600, "arena": True, "live": True}
    assert got["lastKnown"] == {"u": 600, "arena": True, "live": False}
    assert got["none"] is None


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_shock_bolt_is_a_burst_not_a_four_second_zone():
    """Shock Bolt's explosion object stays 4 s after the blast; the viewer shows the blast only."""
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const bolt = {kind: "GameObject", code: "Hunter", name: "4_ExplosiveBolt_Explosion", t0: 45.174, t1: 49.174};
        process.stdout.write(JSON.stringify([45.3, 45.7, 47].map(t => R.abilitiesAt([bolt], t, 90).length)));
      });"""
    assert run_node(script, {}) == [1, 1, 0]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_shear_lasts_while_its_wall_is_raised_and_uses_count_casts_only():
    """A Shear's trap row closes as its wall rises; the drawing lasts until the wall comes down (`raised`). The panel
    counts casts: not a later stage of a placed object (`part`), not a reveal's or status's own row, and one use seen
    twice within half a second once."""
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const shear = {kind: "GameObject", code: "Nox", name: "WallTrap", agent: "Vyse", t0: 0, t1: 15, raised: [15, 21],
                       line: [[0, 0], [10, 10]]};
        const set = {kind: "GameObject", code: "Nox", name: "WallTrap", agent: "Vyse", t0: 0, t1: 15, line: [[0, 0], [10, 10]]};
        const shown = (a, t) => R.abilitiesAt([a], t, 100).length;
        const cage = R.abilityStyle({kind: "Zone", code: "Gumshoe", name: "Q_Cage", agent: "Cypher"});
        const items = [
          {t: 1, slot: 2, ability: "Cyber Cage", cast: true}, {t: 10, slot: 2, ability: "Cyber Cage", cast: false},
          {t: 5, slot: 3, ability: "Arc Rose", cast: true}, {t: 5.2, slot: 3, ability: "Arc Rose", cast: true, typed: true},
          {t: 30, slot: 3, ability: "Arc Rose", cast: true},
          {t: 8, slot: 6, ability: "Sky Smoke", cast: true}, {t: 8, slot: 6, ability: "Sky Smoke", cast: true},  // dropped together
          {t: 12, slot: 4, ability: "NULL/cmd"}                       // a status's own row: not a cast
        ];
        process.stdout.write(JSON.stringify({
          shear: [shown(shear, 16), shown(shear, 20.5), shown(shear, 22), R.closeOf(shear), R.abilityAlpha(shear, 16)],
          set: [shown(set, 14), shown(set, 16.5), R.closeOf(set)],
          cagePart: cage.part, uses: R.abilityUses(items, 40)
        }));
      });"""
    got = run_node(script, {})
    assert got["shear"] == [1, 1, 0, 21, 1]
    assert got["set"] == [1, 0, 15]
    assert got["cagePart"] is True
    assert got["uses"] == {"2": {"Cyber Cage": 1}, "3": {"Arc Rose": 2}, "6": {"Sky Smoke": 2}}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_fault_line_length_from_its_charge_a_rose_pops_only_once_fired_and_harbors_objects():
    """A charged Fault Line is 8 m + 48 m x charge, solid; without a charge, the dashed 56 m reach. An Arc Rose stays
    until it closes, fired or not (flashing doesn't use it up). Cove and Storm Surge objects get their shapes."""
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const fl = c => R.abilityStyle({kind: "GameObject", code: "Breach", name: "E_SweetSpotFissure", agent: "Breach", charge: c});
        const rose = fx => ({kind: "GameObject", code: "Nox", name: "StealthingTrap_Flash_2", agent: "Vyse", t0: 0, t1: 90, fx});
        const fired = rose([20.5]), idle = rose(undefined);
        const shown = (a, t) => R.abilitiesAt([a], t, 100).length;
        const cove = R.abilityStyle({kind: "GameObject", code: "Mage", name: "E_WorldSmoke", agent: "Harbor"});
        const surge = R.abilityStyle({kind: "GameObject", code: "Mage", name: "4_SplashGrenade", agent: "Harbor"});
        const orb = R.abilityStyle({kind: "Projectile", code: "Mage", name: "E_WorldSmoke", agent: "Harbor"});
        process.stdout.write(JSON.stringify({
          half: [fl(0.5).len, fl(0.5).reach, fl(0.5).label], none: [fl(undefined).len, fl(undefined).reach],
          over: fl(1.4).len,
          rose: [shown(fired, 20), shown(fired, 21), shown(fired, 60), shown(fired, 91.5), shown(idle, 60),
                 R.abilityStyle(fired).pop, R.abilityStyle(fired).burst],
          harbor: [cove.shape, cove.r, surge.shape, surge.r, orb.shape]
        }));
      });"""
    got = run_node(script, {})
    assert got["half"] == [3200, False, "Fault Line (charged 0.50 s: 32 m)"]
    assert got["none"] == [5600, True]
    assert got["over"] == 5600
    assert got["rose"] == [1, 1, 1, 0, 1, None, 0.8]
    assert got["harbor"] == ["smoke", 460, "area", 600, "projectile"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_ability_names_icons_and_drone_paths():
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const style = R.abilityStyle({kind: "Zone", code: "Wraith", name: "4_Smoke", agent: "Omen"});
        const dart = R.abilityStyle({kind: "GameObject", code: "Gumshoe", name: "RemovableObject_GumshoeTrackingDart", agent: "Cypher"});
        const path = [[1, 0, 0], [2, 100, 0], [4, 100, 200]];
        process.stdout.write(JSON.stringify({
          style: [style.ability, style.agent, style.shape], dart: [dart.agent, dart.ability, dart.label, dart.small],
          util: [R.utilAbility("phoenix_curveball_left"), R.utilAbility("breach_flashpoint"), R.utilAbility("x")],
          path: [R.pathAt(path, 1.5), R.pathAt(path, 3), R.pathAt(path, 0.5), R.pathAt(path, 5)]
        }));
      });"""
    got = run_node(script, {})
    assert got["style"] == ["Dark Cover", "Omen", "smoke"]
    assert got["dart"] == ["Cypher", "Spycam", "Spycam dart", True]
    assert got["util"] == [{"agent": "Phoenix", "ability": "Curveball"}, {"agent": "Breach", "ability": "Flashpoint"},
                           {"agent": None, "ability": "x"}]
    assert got["path"] == [{"u": 50, "v": 0}, {"u": 100, "v": 100}, None, None]


def test_every_named_ability_has_a_vendored_icon():
    """Each ability the viewer names (ABILITY_STYLES, UTIL_ABILITIES) is in abilities.json with a file."""
    import re

    index = json.loads((WEBAPP / "app" / "static" / "data" / "abilities.json").read_text(encoding="utf-8"))
    icons = {name: url for table in index.values() for name, url in table.items()}
    source = REPLAY_JS.read_text(encoding="utf-8")
    named = set(re.findall(r'ability: "([^"]+)"', source)) | set(re.findall(r'\["[A-Za-z]+", "([^"]+)"\]', source))
    assert named, "no ability names found"
    for name in sorted(named):
        assert name in icons, f"{name} has no icon in abilities.json"
        assert (WEBAPP / "app" / icons[name].lstrip("/")).is_file(), icons[name]


# Every non-projectile ability archetype in the seven exports so far (Ascent, Abyss, Split, Summit,
# Sunset, Haven and the Swiftplay test replay), as extras.py keys it: `<code>_<name>` after
# normalize_archetype. Each must resolve to a style, not the unknown-archetype fallback.
SEEN_ARCHETYPES = """
Aggrobot_Reclaim_Orb_ExplodeyPatch Aggrobot_Reclaim_Orb_SeekerNade Aggrobot_Reclaim_Orb_SeekerNadePlantSuccessful
Aggrobot_Reclaim_Orb_Turret Aggrobot_X_Reclaim_Orb BountyHunter_E_LoSReveal_Source_Reactivate BountyHunter_X_WaveForm
Breach_4_FusionBlast Breach_E_SweetSpotFissure Breach_X_Shockwave Cashew_4_SonarPing Cashew_E_AirStrikeMortar
Cashew_E_Explosion Cashew_E_MapMissileMarker Cashew_E_MapMissileMarker_SecondRocket Cashew_Q_ShellShockGrenade
Cashew_X_Segment Cashew_X_SegmentManager Clay_Q_Explosion Deadeye_E_Teleporter_Tether Deadeye_E_Trap
Guide_4_Heal_AOE Guide_E_HawkFlash_FlashSource Gumshoe_4_TripWire Gumshoe_4_TripWire_SecondWire Gumshoe_Q_CageTrap
Gumshoe_X_InterrogateHat Hunter_4_ExplosiveBolt_Explosion Hunter_E_Drone_RevealDart Hunter_Q_SonarBolt
Hunter_Q_SonarPing Iris_E_Smoke Iris_X_SonicWave Pandemic_E_SmokeScreenManager Phoenix_Q_FlameWallManager_Production
Phoenix_X_ResTarget_Production Pine_4_UsableTeleport Pine_Q_SeizeTrap Pine_Q_Tether_SphereExpansion
BountyHunter_Q_Tether_SphereExpansion Gumshoe_RemovableObject_GumshoeTrackingDart Rift_4_BlackHole Rift_E_SmokeZone
Rift_E_SmokeZone_Fake Rift_Q_FlashBurst Rift_X_GlobalWall Rift_X_Markers Sarge_4_SmokeManager_Production
Sarge_4_Smoke_ProductionNEW Sarge_E_SpeedStim Sarge_X_OrbitalStrike_Production Sequoia_4_MovingCover Sequoia_E_Orb
Sequoia_E_Shield Sequoia_Q_FragileMissile_TrajectoryWarning Sequoia_X_LineCapture Smonk_NewSmoke Smonk_NewSmoke_PDS
Smonk_Q_DecayExplosion Stealth_DecoySpawner Terra_C_TimeSlowGrenade_Explosion Terra_E_RewindTime_RewindTarget
Terra_X_DelayedBeam_Beam Thorne_E_Wall_Fortifying Thorne_E_Wall_Segment_Fortifying Iris_Concuss Iris_ConcussPulse
Iris_Heal Vampire_4_NearsightAOE_Source Vampire_Q_Heal_HealPool_AutoActivate Vampire_Q_Heal_HealPool_High
Wraith_Q_NearsightMissile_TrajectoryWarning Wushu_4_SmokeZone Aggrobot_C_ExplodeyPatch Deadeye_E_Slow_Large
Pandemic_AcidMolotov_NewMolotov Phoenix_MolotovFire Sarge_Q_Molotov_Production Thorne_4_SlowField_Production
Aggrobot_RollyPolly Aggrobot_SeekerNade Clay_E_Boomba Guide_Q_PossessableScout Gumshoe_E_PossessableCamera
Hunter_E_Drone Pine_E_RadEater Stealth_4_Decoy_V2 Gumshoe_Q_Cage Wraith_4_Smoke
Pandemic_4_SmokeZone Pandemic_X_Circular Grenadier_E_SuppressionPulse
Paprika_4_PullBlast Paprika_E_RedirectPullArea Paprika_X_LevitateZone Paprika_X_ForceProxyManager
Paprika_X_ForceModuleProxy
""".split()


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_every_seen_archetype_has_a_style_naming_a_real_ability():
    static = WEBAPP / "app" / "static" / "data"
    agents = json.loads((static / "agents.json").read_text(encoding="utf-8"))
    icons = json.loads((static / "abilities.json").read_text(encoding="utf-8"))
    rows = []
    for key in SEEN_ARCHETYPES:
        code, _, name = key.partition("_")
        rows.append({"kind": "GameObject", "code": code, "name": name, "agent": agents[code]})
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        process.stdout.write(JSON.stringify(JSON.parse(input).map(a => R.abilityStyle(a))));
      });"""
    styles = run_node(script, rows)
    for row, style in zip(rows, styles):
        key = row["code"] + "_" + row["name"]
        assert style.get("ability"), f"{key} has no style"
        assert style["ability"] in icons[style["agent"]], f"{key}: {style['ability']!r} isn't one of {style['agent']}'s"


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_hush_projectiles_utility_ids_and_shapes():
    """Hush: each Paprika projectile resolves to a style naming a real Hush ability, her two Flashbulb utility ids
    title as Hush / Flashbulb (with an icon), and the Flow badge, Displacement area and Suspension area carry their
    label and radius. Her ult costs 8 points (7 casts in the two Hush replays; the wiki says 8)."""
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const proj = n => R.abilityStyle({kind: "Projectile", code: "Paprika", name: n, agent: "Hush"});
        const obj = n => R.abilityStyle({kind: "GameObject", code: "Paprika", name: n, agent: "Hush"});
        const pick = s => [s.shape, s.ability, s.agent];
        process.stdout.write(JSON.stringify({
          proj: ["Q_RedirectFlash", "Q_RedirectFlash_Underhand", "E_RedirectPull", "X_FullBendPop"].map(n => pick(proj(n))),
          util: [R.utilAbility("hush_flashbulb_overhand"), R.utilAbility("hush_flashbulb_underhand")],
          flow: [obj("4_PullBlast").shape, obj("4_PullBlast").label],
          pull: [obj("E_RedirectPullArea").shape, obj("E_RedirectPullArea").r, obj("E_RedirectPullArea").pop],
          zone: [obj("X_LevitateZone").shape, obj("X_LevitateZone").r],
          ult: R.ULT_COST.Hush
        }));
      });"""
    got = run_node(script, {})
    icons = json.loads((WEBAPP / "app" / "static" / "data" / "abilities.json").read_text(encoding="utf-8"))["Hush"]
    assert got["proj"] == [["projectile", "Flashbulb", "Hush"], ["projectile", "Flashbulb", "Hush"],
                           ["projectile", "Displacement", "Hush"], ["projectile", "Suspension", "Hush"]]
    assert got["util"] == [{"agent": "Hush", "ability": "Flashbulb"}] * 2
    assert "Flashbulb" in icons
    assert got["flow"] == ["badge", "Flow (anchor)"]
    assert got["pull"][0] == "area" and got["pull"][1] > 0 and got["pull"][2] > 0
    assert got["zone"] == ["area", 700]
    assert got["ult"] == 8


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_line_ends_along_across_and_full():
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const at = {u: 5000, v: 5000, yaw: 0};
        const r = x => x && x.map(p => p.map(Math.round));
        process.stdout.write(JSON.stringify({
          across: r(R.lineEnds(at, {dir: "across", len: 1000}, 0.5)),
          aim: r(R.lineEnds({...at, yaw: 90}, {dir: "along", from: -800, len: 800}, 1)),
          full: r(R.lineEnds(at, {dir: "along", full: true}, 1)),
          noYaw: R.lineEnds({u: 1, v: 1}, {dir: "along", len: 1}, 1)
        }));
      });"""
    got = run_node(script, {})
    assert got["across"] == [[5000, 4750], [5000, 5250]]     # a wall centred on the object, across its yaw
    assert got["aim"] == [[5000, 4200], [5000, 5000]]        # from the caster to where the object spawned
    assert got["full"] == [[-15000, 5000], [25000, 5000]]
    assert got["noYaw"] is None


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_brief_ability_lingers_a_second_and_fades_after_its_close():
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const pulse = {t0: 10, t1: 10.3}, long = {t0: 10, t1: 20}, open = {t0: 10, t1: null};
        const at = t => R.abilitiesAt([pulse, long, open], t, 90).length;
        const a = (x, t) => Math.round(R.abilityAlpha(x, t) * 100) / 100;
        process.stdout.write(JSON.stringify({
          shown: [at(10.2), at(10.9), at(11.1), at(20.5)],
          pulse: [a(pulse, 10.1), a(pulse, 10.3), a(pulse, 10.65), a(pulse, 11)],
          long: [a(long, 15), a(long, 20)]
        }));
      });"""
    got = run_node(script, {})
    assert got["shown"] == [3, 3, 2, 1]          # the pulse shows until 11 s; the long one until 20 s
    assert got["pulse"] == [0.4, 1, 0.5, 0]      # fades in over 0.25 s, then out from its close to 11 s
    assert got["long"] == [1, 1]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_js_reads_stored_abilities_and_shots_back_from_util():
    from app.replays.extras import rounds_extras, util_entries

    extras = {"abilities": [{"t0": 1.5, "t1": 9.0, "kind": "Zone", "code": "Wraith", "name": "4_Smoke",
                             "agent": "Omen", "slot": 6, "owner_by": "agent", "u": 10, "v": 20}],
              "shots": [{"t": 3.25, "slot": 2, "u": 1, "v": 2, "gun": "Vandal", "n": 1,
                         "gid": "100", "gen": 0}],
              "holds": [{"t": 0, "slot": 2, "gun": "Vandal", "cat": "rifle", "id": "100", "gen": 0,
                         "seed": True},
                        {"t": 4, "slot": 6, "gun": "Vandal", "cat": "rifle", "id": "100", "gen": 0,
                         "from": 2},
                        {"t": 5, "slot": 6, "gun": None, "cat": "other"}]}
    util = [{"k": "flash", "t": 1.0, "by": 0, "u": 5, "v": 5, "ability": "x", "targets": []}, *util_entries(extras)]
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const util = JSON.parse(input);
        process.stdout.write(JSON.stringify({extras: R.extrasFromUtil(util), casts: R.castUtil(util).map(u => u.k)}));
      });"""
    got = run_node(script, util)
    assert got["extras"] == rounds_extras(util) == extras
    assert got["casts"] == ["flash"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_badge_reads_the_steps_and_no_helper_shadows_another():
    script = """
      const R = require(process.argv[1]);
      const src = require("fs").readFileSync(process.argv[1], "utf8");
      const names = [...src.matchAll(/^  function (\\w+)\\(/gm)].map(m => m[1]);
      const dupes = names.filter((n, i) => names.indexOf(n) !== i);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const steps = JSON.parse(input);
        process.stdout.write(JSON.stringify({dupes: dupes, found: names.length >= 15, at: [0, 9.9, 10, 30].map(t => R.aliveCountAt(steps, t)),
          life: R.aliveAt([[0, 5, "kill"]], 2, 60) !== null}));
      });"""
    got = run_node(script, [[0.0, 5, 5], [10.0, 4, 5]])
    assert got == {"dupes": [], "found": True, "at": [[5, 5], [5, 5], [4, 5], [4, 5]], "life": True}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_stage5_helpers_spike_defuse_kills_impact_reveals_and_the_wall():
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const kills = [{t: 10, killer: 0, victim: 5, gain: 12, loss: 7, assists: [1, 0, 5]},
                       {t: 20, killer: 6, victim: 1, gain: 9, loss: 4, assists: []},
                       {t: 20.5, killer: 2, victim: 2, gain: 0, loss: 3}];
        // Planted at 30; a 3.8 s attempt (halves it), a tap, then the finishing 3.5 s.
        const spike = {kind: "Bomb", slot: 4, t0: 30, t1: 70,
                       defuses: [[50, 53.8, 6, false], [54, 54.2, 7, false], [60, 63.5, 7, true]]};
        const lone = {kind: "Bomb", slot: 4, t0: 30, t1: null, defuses: [[70, null, 6, false]]};
        const wall = {on: [[5, 12], [20, null]]};
        const reveals = [{t0: 4, t1: 6, slot: 2, target: 8}, {t0: 9, t1: null, slot: 2, target: 7}];
        const at = t => { const s = R.spikeAt([spike], t); return s && {left: s.left, halved: s.halved,
          defusing: s.defusing && [s.defusing.slot, +s.defusing.elapsed.toFixed(2), s.defusing.needed],
          defused: s.defused, exploded: s.exploded}; };
        process.stdout.write(JSON.stringify({
          tally: R.tallyAt(kills, 30), impact: R.impactAt(kills, 15), noSplit: R.impactAt([{t: 1, killer: 0, victim: 1}], 5),
          next: [0, 8.9, 9, 19, 19.5, 25].map(t => R.nextKillTime(kills, t)),
          prev: [0, 9, 9.5, 19, 19.5, 25].map(t => R.prevKillTime(kills, t)),
          spike: [29, 30, 51, 55, 61, 64].map(at),
          boom: [74, 75].map(t => R.spikeAt([lone], t)).map(s => [s.defusing && s.defusing.slot, s.exploded]),
          wall: [4, 5, 12.5, 25].map(t => R.wallUp(wall, t)),
          reveals: [5, 7, 10.5, 11.5].map(t => R.revealsAt(reveals, t).map(r => r.target))
        }));
      });"""
    got = run_node(script, {})
    assert got["tally"] == {"0": {"k": 1, "d": 0, "a": 0}, "1": {"k": 0, "d": 1, "a": 1}, "5": {"k": 0, "d": 1, "a": 0},
                            "6": {"k": 1, "d": 0, "a": 0}, "2": {"k": 0, "d": 1, "a": 0}}
    assert got["impact"] == {"0": 12, "5": -7} and got["noSplit"] is None
    assert got["next"] == [9, 9, 19, 19.5, None, None]
    # Back from a kill's lead-in goes to the kill before it; before the first kill there's nothing.
    assert got["prev"] == [None, None, 9, 9, 19, 19.5]
    assert got["spike"][0] is None
    assert got["spike"][1] == {"left": 45, "halved": False, "defusing": None, "defused": None, "exploded": False}
    assert got["spike"][2]["defusing"] == [6, 1, 7] and not got["spike"][2]["halved"]
    assert got["spike"][3]["halved"] and got["spike"][3]["defusing"] is None
    assert got["spike"][4]["defusing"] == [7, 1, 3.5], "after a half defuse the next needs 3.5 s"
    assert got["spike"][5]["defused"] == {"slot": 7, "t": 63.5} and got["spike"][5]["defusing"] is None
    assert got["boom"] == [[6, False], [None, True]], "a defuse still going at 45 s is cut off by the detonation"
    assert got["wall"] == [False, True, False, True]
    assert got["reveals"] == [[8], [], [7], []]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_pops_show_only_until_they_went_off_and_statuses_read_back():
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const saturate = {kind: "GameObject", code: "Terra", name: "C_TimeSlowGrenade_Explosion", t0: 10, t1: 20};
        const mpulse = {kind: "GameObject", code: "Iris", name: "Concuss", t0: 30, t1: 35, fx: [30, 32, 34]};
        const fault = {kind: "GameObject", code: "Breach", name: "E_SweetSpotFissure", t0: 50, t1: 56.1, fx: [50, 51.1]};
        const smoke = {kind: "Zone", code: "Wraith", name: "4_Smoke", t0: 10, t1: 25};
        const wire = {kind: "GameObject", code: "Gumshoe", name: "4_TripWire", t0: 0, t1: 90, gone: 13.5};
        const all = [saturate, mpulse, fault, smoke];
        const util = [{k: "status", t: 5, by: 2, t1: 7, target: 8, code: "Iris", name: "Concuss", status: "concussed", from: "object"}];
        const extras = R.extrasFromUtil(util);
        process.stdout.write(JSON.stringify({
          at: [10.5, 11.5, 33, 34.7, 51.5, 52, 20].map(t => R.abilitiesAt(all, t, 90).map(a => a.name)),
          wire: [13, 14, 14.2].map(t => R.abilitiesAt([wire], t, 90).length),
          until: [R.popUntil(saturate, 1), R.popUntil(mpulse, 0.8), R.popUntil(fault, 0.8)],
          statuses: extras.statuses, on: [4.9, 6, 7.1].map(t => R.statusesAt(extras.statuses, t).length),
          styles: [R.statusStyle("concussed").label, R.statusStyle("gravnet").label]
        }));
      });"""
    got = run_node(script, {})
    assert got["at"] == [["C_TimeSlowGrenade_Explosion", "4_Smoke"], ["4_Smoke"], ["Concuss"], ["Concuss"],
                         ["E_SweetSpotFissure"], [], ["4_Smoke"]]
    assert got["until"] == [11, 34.8, 51.9]
    assert got["wire"] == [1, 1, 0], "a trip that was shot shows its burst, then goes"
    assert got["statuses"] == [{"t0": 5, "slot": 2, "t1": 7, "target": 8, "code": "Iris", "name": "Concuss",
                                "status": "concussed", "from": "object"}]
    assert got["on"] == [0, 1, 0] and got["styles"] == ["CONCUSSED", "GRAVNET"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_clicking_a_round_number_plays_that_round_from_its_start():
    # The strip's buttons, built with a stub document, on a viewer whose showRound only records the call and,
    # like the real one, leaves the round paused once loaded. Any round, the current one too, plays from 0.
    script = """
      const buttons = [];
      global.document = {createElement: () => {
        const b = {attrs: {}, setAttribute(k, v) { this.attrs[k] = v; },
                   addEventListener(type, fn) { this[type] = fn; }};
        buttons.push(b);
        return b;
      }};
      const R = require(process.argv[1]);
      const v = Object.create(R.ReplayViewer.prototype);
      Object.assign(v, {options: {}, rounds: [1, 2, 3], number: 2, t: 31.0, playing: false, shown: [],
                        ui: {strip: {innerHTML: "", appendChild() {}}, prev: {}, next: {}}});
      v.showRound = function (n, t) { this.shown.push([n, t || 0]); this.number = n; this.t = t || 0;
                                      this.playing = false; return Promise.resolve({}); };
      v.updateControls = function () {};
      v.renderStrip();
      buttons[2].click();
      setTimeout(() => {
        const third = {shown: v.shown.slice(), playing: v.playing};
        v.playing = false; v.t = 12.0;
        buttons[1].click();                      // the round already showing
        setTimeout(() => process.stdout.write(JSON.stringify(
          {third: third, current: {shown: v.shown.slice(1), playing: v.playing, t: v.t}})), 0);
      }, 0);"""
    got = run_node(script, None)
    assert got["third"] == {"shown": [[3, 0]], "playing": True}
    assert got["current"] == {"shown": [[2, 0]], "playing": True, "t": 0}


# A viewer without a page: the real prototype, the render methods stubbed, rounds loaded through
# options.loadRound (each a promise the test resolves or rejects by hand).
PLAYBACK_VIEWER = """
      const R = require(process.argv[1]);
      const pending = {};
      const v = Object.create(R.ReplayViewer.prototype);
      for (const name of ["renderStrip", "renderTicks", "renderBanner", "renderFeed", "renderAnalysis",
                          "renderUtilList", "refreshControl", "renderControlTable", "refreshGaps",
                          "updateControls", "draw"]) v[name] = function () {};
      Object.assign(v, {rounds: [1, 2, 3], cache: {}, speed: 1, t: 0, playing: false, current: null, lastFrame: null,
                        options: {loadRound: n => new Promise((ok, fail) => { pending[n] = {ok, fail}; })}});
      const blob = n => ({v: 1, round: n, hz: 16, t_end: 10, tracks: {}, players: [], kills: [], util: []});
      const land = n => { pending[n].ok(blob(n)); return new Promise(r => setTimeout(r, 0)); };
      const frame = (now) => { const raf = global.requestAnimationFrame; global.requestAnimationFrame = () => {};
                               v.tick(now); global.requestAnimationFrame = raf; };
      const state = () => ({number: v.number, playing: v.playing, t: v.t});
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_finished_round_plays_the_next_one_and_the_last_one_stops():
    script = PLAYBACK_VIEWER + """
      (async () => {
        const out = {};
        const first = v.playRound(1); await land(1); await first;
        frame(1000); frame(3000);                     // 2 s played
        out.midway = state();
        frame(20000);                                 // past the end: round 2 is asked for
        out.at_end = state();
        await land(2);
        out.next = state();
        frame(30000); out.first_frame_after_load = v.t;      // the load's wait is never played
        frame(31000); out.second_frame = v.t;
        const last = v.playRound(3); await land(3); await last;
        frame(40000); frame(60000);
        await new Promise(r => setTimeout(r, 0));
        out.final = state();
        process.stdout.write(JSON.stringify(out));
      })();"""
    got = run_node(script, None)
    assert got["midway"] == {"number": 1, "playing": True, "t": 2}
    assert got["at_end"] == {"number": 1, "playing": False, "t": 10}
    assert got["next"] == {"number": 2, "playing": True, "t": 0}
    assert got["first_frame_after_load"] == 0 and got["second_frame"] == 1
    assert got["final"] == {"number": 3, "playing": False, "t": 10}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_manual_choice_or_a_pause_beats_an_automatic_load_in_flight():
    script = PLAYBACK_VIEWER + """
      (async () => {
        const out = {};
        let p = v.playRound(1); await land(1); await p;
        frame(1000); frame(20000);                    // round 1 ends: round 2 is loading
        v.step(1 + 1);                                // the user steps to round 3 meanwhile (paused, as step does)
        await land(3);
        out.stepped = state();
        await land(2);                                // the stale automatic load lands late
        out.after_stale = state();

        p = v.playRound(1); await p;                  // cached now
        frame(50000); frame(70000);                   // round 1 ends again: round 2 (cached) is on its way
        v.toggle();                                   // paused before it shows
        await new Promise(r => setTimeout(r, 0));
        out.paused_during_load = state();
        v.toggle();
        out.then_play = state();
        process.stdout.write(JSON.stringify(out));
      })();"""
    got = run_node(script, None)
    assert got["stepped"] == {"number": 3, "playing": False, "t": 0}
    assert got["after_stale"] == {"number": 3, "playing": False, "t": 0}
    assert got["paused_during_load"] == {"number": 2, "playing": False, "t": 0}
    assert got["then_play"] == {"number": 2, "playing": True, "t": 0}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_round_that_fails_to_load_leaves_the_viewer_stopped_on_the_one_shown():
    script = PLAYBACK_VIEWER + """
      (async () => {
        const p = v.playRound(1); await land(1); await p;
        frame(1000); frame(20000);
        pending[2].fail(new Error("gone"));
        await new Promise(r => setTimeout(r, 0));
        const failed = state();
        v.toggle();                                   // Play again: the same round from its start
        process.stdout.write(JSON.stringify({failed: failed, replay: state()}));
      })();"""
    got = run_node(script, None)
    assert got["failed"] == {"number": 1, "playing": False, "t": 10}
    assert got["replay"] == {"number": 1, "playing": True, "t": 0}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_space_toggles_once_from_anywhere_but_a_field():
    script = PLAYBACK_VIEWER + """
      (async () => {
        const p = v.showRound(1); await land(1); await p;
        const el = (tagName, extra) => Object.assign({tagName, getAttribute: () => null}, extra || {});
        const press = (target, more) => {
          const e = Object.assign({key: " ", code: "Space", target, prevented: 0,
                                   preventDefault() { this.prevented++; }}, more || {});
          const before = v.playing;
          const handled = v.onSpaceDown(e);
          const up = {key: " ", code: "Space", target, prevented: 0, preventDefault() { this.prevented++; }};
          v.onSpaceUp(up);
          const out = {handled, toggled: v.playing !== before, prevented: e.prevented, up_prevented: up.prevented};
          v.playing = false;
          return out;
        };
        const out = {
          body: press(el("BODY")),
          canvas: press(el("CANVAS")),
          play_button: press(el("BUTTON")),
          tab: press(el("DIV", {getAttribute: n => n === "role" ? "tab" : null})),
          layer_checkbox: press(el("INPUT", {type: "checkbox"})),
          scrub: press(el("INPUT", {type: "range"})),
          text: press(el("INPUT", {type: "text"})),
          search: press(el("INPUT", {type: "search"})),
          no_type: press(el("INPUT")),
          textarea: press(el("TEXTAREA")),
          select: press(el("SELECT")),
          editable: press(el("DIV", {isContentEditable: true})),
          held: press(el("BODY"), {repeat: true}),
          ctrl: press(el("BODY"), {ctrlKey: true}),
          other_key: (() => { const e = {key: "a", code: "KeyA", target: el("BODY"), preventDefault() {}};
                              return v.onSpaceDown(e); })(),
        };
        v.current = null;
        out.no_round = press(el("BODY")).toggled;
        process.stdout.write(JSON.stringify(out));
      })();"""
    got = run_node(script, None)
    once = {"handled": True, "toggled": True, "prevented": 1}
    for where in ("body", "canvas"):
        assert got[where] == {**once, "up_prevented": 0}, where
    for where in ("play_button", "tab", "layer_checkbox", "scrub"):
        # the control's own Space action (on keyup) is swallowed, so one press is one toggle
        assert got[where] == {**once, "up_prevented": 1}, where
    for where in ("text", "search", "no_type", "textarea", "select", "editable", "held", "ctrl"):
        assert got[where] == {"handled": False, "toggled": False, "prevented": 0, "up_prevented": 0}, where
    assert got["other_key"] is False and got["no_round"] is False


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_projectiles_their_flights_and_the_new_wall_shapes():
    script = """
      const R = require(process.argv[1]);
      const flying = {kind: "Projectile", code: "Wraith", name: "Q_NearsightMissile", slot: 2, t0: 10, t1: 11.5, u: 100, v: 100,
                      flight: [[10, 100, 100, 30], [11, 300, 100, 30], [11.5, 400, 100, 30]]};
      const still = {kind: "Projectile", code: "Phoenix", name: "E_FlareCurve_Synced_Right", slot: 1, t0: 5, t1: 7, u: 50, v: 60};
      const net = {kind: "Patch", code: "Cable", name: "4_NetToss", slot: 3, t0: 12, t1: 15, u: 0, v: 0,
                   thrown: {t0: 11.2, t1: 12, u: 1, v: 1}};
      const netThrow = {kind: "Projectile", code: "Cable", name: "4_NetToss", slot: 3, t0: 11.2, t1: 12, u: 1, v: 1,
                        flight: [[11.2, 1, 1], [12, 5, 5]]};
      const mesh = {code: "Cable", name: "E_CableJam_Root", u: 0, v: 0, on: [[3, 30]],
                    arms: [[10, 0, 10, null], [0, 10, 10, 8], [-10, 0, 10, null], [0, -10, 10, null]]};
      const sage = {code: "Thorne", name: "E_Wall_Fortifying", segments: [[1, 1, 2, 40], [2, 1, 2, 9], [3, 1, 2, 40]]};
      const shear = {code: "Nox", name: "WallTrap", line: [[0, 0], [10, 0]], raised: [20, 26]};
      process.stdout.write(JSON.stringify({
        style: [R.abilityStyle(flying), R.abilityStyle(still).label, R.abilityStyle(mesh).shape, R.abilityStyle(shear).shape,
                R.abilityStyle({code: "Phoenix", name: "Q_FlameWallManager_Production"}).shape],
        at: [R.projectileAt(flying, 9.9), R.projectileAt(flying, 10.5), R.projectileAt(still, 6), R.projectileAt(still, 7.1)],
        dedupe: [R.throwShownAsProjectile(net, [netThrow]), R.throwShownAsProjectile(net, [])],
        mesh: [R.meshArmsAt(mesh, 2).length, R.meshArmsAt(mesh, 5).length, R.meshArmsAt(mesh, 9).length],
        sage: [R.sageSegmentsAt(sage, 1).length, R.sageSegmentsAt(sage, 5).length, R.sageSegmentsAt(sage, 10).length],
        shear: [R.shearAt(shear, 10), R.shearAt(shear, 21), R.shearAt(shear, 27), R.shearAt({}, 5)],
        layers: R.LAYERS
      }));"""
    got = run_node(script, None)
    assert got["style"][0] == {"label": "Paranoia", "ability": "Paranoia", "shape": "projectile", "width": 650}
    assert got["style"][1:] == ["Curveball", "mesh", "shear", "wall"]
    assert got["at"][0] is None and got["at"][1] == {"u": 200, "v": 100, "moving": True}
    assert got["at"][2] == {"u": 50, "v": 60, "moving": False} and got["at"][3] is None, "no flight: no invented travel"
    assert got["dedupe"] == [True, False]
    assert got["mesh"] == [0, 4, 3]
    assert got["sage"] == [0, 3, 2]
    assert got["shear"] == ["set", "raised", "set", None]
    assert "projectiles" in got["layers"]


def test_the_projectile_layer_is_on_by_default_and_has_a_toggle():
    source = REPLAY_JS.read_text(encoding="utf-8")
    assert "projectiles: true" in source
    template = (WEBAPP / "app" / "templates" / "replays" / "_player.html").read_text(encoding="utf-8")
    assert 'data-replay-layer="projectiles" checked' in template


def test_the_page_listens_for_space_on_the_document_not_only_inside_the_viewer():
    source = REPLAY_JS.read_text(encoding="utf-8")
    assert 'page.addEventListener("keydown", function (e) { self.onSpaceDown(e); });' in source
    assert 'page.addEventListener("keyup", function (e) { self.onSpaceUp(e); });' in source
    assert 'if (e.key === " ") { e.preventDefault(); self.toggle(); }' not in source      # one listener, not two


# The replay player-state plan P02 step 3: one condition normalizer, the same in Python and the browser.
CONDITION_ROWS = [
    {"k": "flash", "t": 17.398, "by": 8, "ability": "skye_guiding_light", "targets": [5, 7, 6, 4],
     "hits": [[5, 18.626, 1.615], [7, 18.634, 0.05], [6, 18.634, 0.0], [4, 18.6875, None], [12, 18.7, 1.0]]},
    {"k": "flash", "t": 19.0, "by": 6, "ability": "yoru_blindside", "targets": [5], "hits": [[5, 19.5625, 2.0]]},
    {"k": "flash", "t": 3.0625, "by": 2, "ability": "breach_flashpoint", "targets": [9, 1]},
    {"k": "flash", "t": 50.1, "by": 0, "ability": "phoenix_curveball", "targets": [3]},
    {"k": "ability", "t": 50.9, "by": 0, "code": "Phoenix", "name": "Q", "thrown": {"t0": 50.1}},
    {"k": "nearsight", "t": 9.9, "by": 1, "ability": "omen_paranoia", "targets": [7], "hits": [[7, 9.928, 2.0]]},
    {"k": "nearsight", "t": 30.0, "by": 3, "ability": "omen_paranoia", "targets": [8]},
    {"k": "nearsight", "t": 31.0, "by": 3, "ability": "reyna_leer", "targets": [8], "hits": [[8, 31.3125, None]]},
    {"k": "status", "t": 12.0625, "t1": 14.5, "by": 3, "target": 1, "code": "Sarge", "name": "X", "status": "slowed",
     "from": "object"},
    {"k": "status", "t": 14.0, "t1": 15.0, "by": 4, "target": 1, "code": "Sarge", "name": "X", "status": "slowed"},
    {"k": "status", "t": 15.0, "t1": 15.5625, "by": 4, "target": 1, "status": "slowed"},
    {"k": "ability", "t": 3.6875, "by": 7, "code": "Breach", "name": "Q", "thrown": {"t0": 3.0625}},
    {"k": "status", "t": 20.0, "t1": 20.0, "by": 3, "target": 1, "status": "slowed"},
    {"k": "status", "t": 30.0, "by": 3, "target": 2, "status": "hindered"},
    {"k": "flash", "t": 97.0, "by": 8, "ability": "skye_guiding_light", "targets": [9], "hits": [[9, 97.5, 5.0]]},
    {"k": "flash", "t": 25.0, "by": 8, "ability": "skye_guiding_light", "targets": [2], "hits": [[2, 25.5, 3.0]]},
]
CONDITION_ALIVE = {**{str(s): [[0.0, None, None]] for s in range(10)}, "2": [[0.0, 26.0, "kill"], [40.0, None, None]]}


def _js_conditions(rows, alive, t_end):
    script = """
      const R = require(process.argv[1]);
      let input = ""; process.stdin.on("data", d => input += d).on("end", () => {
        const p = JSON.parse(input);
        process.stdout.write(JSON.stringify({conds: R.normalizeConditions(p.rows, p.alive, p.t_end),
                                             policy: R.CONDITION_POLICY}));
      });"""
    return run_node(script, {"rows": rows, "alive": alive, "t_end": t_end})


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_js_condition_normalizer_matches_the_python_one():
    from app.replays import status_intervals as si
    expected = json.loads(json.dumps(si.normalize_conditions(CONDITION_ROWS, CONDITION_ALIVE, 100.0)))
    got = _js_conditions(CONDITION_ROWS, CONDITION_ALIVE, 100.0)
    assert got["policy"] == si.POLICY, "one fallback policy: the browser can't drift from the engine"
    assert got["conds"] == expected
    assert {"1", "2", "3", "4", "5", "7", "8", "9"} <= set(expected), "the fixture exercises every branch"
    assert "6" not in expected and "12" not in expected


ODD_CONDITION_ROWS = [
    "not a row", None, {"k": "flash", "t": 5.0625, "by": True, "ability": ["skye_x"], "targets": 3},
    {"k": "flash", "t": 6.0625, "ability": "kayo_flash", "targets": [4]},
    {"k": "ability", "t": 6.75, "by": None, "code": "Grenadier", "name": "Q", "thrown": {"t0": 6.0625}},
    {"k": "flash", "t": 7.0625, "by": 1, "ability": "phoenix_q", "targets": [5], "hits": "garbage"},
    {"k": "nearsight", "t": 8.0625, "by": 1, "ability": 7, "targets": [6, True, 10], "hits": [[6, 8.3125, "2"]]},
    {"k": "nearsight", "t": 8.5625, "by": 1, "ability": {"x": 1}, "targets": [6]},
    {"k": "status", "t": 9.0625, "t1": "10", "target": 7, "status": "slowed"},
    {"k": "status", "t": 9.0625, "t1": None, "target": 7, "status": ""},
    {"k": "status", "t": 9.5625, "target": 7, "status": "slowed", "code": 3, "name": "X"},
]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_js_condition_normalizer_matches_on_odd_rows():
    from app.replays import status_intervals as si
    alive = {"4": [[0.0, None, None]], "6": "not lives", "7": [["x", 1.0], [0.0, None]]}
    expected = json.loads(json.dumps(si.normalize_conditions(ODD_CONDITION_ROWS, alive, "end")))
    assert _js_conditions(ODD_CONDITION_ROWS, alive, "end")["conds"] == expected
    assert {"4", "5", "6", "7"} <= set(expected), "the odd rows still reach every branch"


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_js_condition_normalizer_without_lives_or_an_end():
    from app.replays import status_intervals as si
    expected = json.loads(json.dumps(si.normalize_conditions(CONDITION_ROWS, None, None)))
    assert _js_conditions(CONDITION_ROWS, None, None)["conds"] == expected
