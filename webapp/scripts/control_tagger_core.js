/*
 * The map-control drawing page's model (scripts/control_tagger.py; docs/map-control-stages-4-7-impl.md,
 * S6.2). Pure functions, inlined into the page and tested in node against app/control/geometry.py
 * (tests/replays/test_control_tagger.py):
 *
 * - `compose(map, edits)`: the sight, walk, cover, wall and gate_wall masks, as geometry.masks builds them, from the
 *   Python-computed base masks the page embeds (`opaque`, the candidate `labels`), the tags and the
 *   paints. The page never reads colours from a canvas.
 * - `riskOne(wall, lines, cover)`: the kill-line test (geometry.line_blocked: numpy's linspace and
 *   round-half-to-even, 3 px trimmed at each end) against the 2% bar.
 * - `exportTags(original, maps, edits)`: the whole tags.json, every map, with untouched maps and
 *   unknown fields exactly as loaded.
 * - chokes: `selectAt`, `rename`, `setSite` (a site letter, or null/"" for none), `remove` (a tombstone), `move`, `add`, `exportAsset` (the
 *   `<Map>.chokes.json` body app/replays/choke_assets.py `save` writes) and `assetText` (its exact text).
 */
(function (global) {
  "use strict";

  var PX = 1024, P = 256, END_SKIP = 3, BAR = 0.02;

  function rotatePoint(x, y, size, k) {
    switch (((k % 4) + 4) % 4) {
      case 1: return { x: size - y, y: x };
      case 2: return { x: size - x, y: size - y };
      case 3: return { x: y, y: size - x };
      default: return { x: x, y: y };
    }
  }

  function unrotatePoint(x, y, size, k) {
    return rotatePoint(x, y, size, -k);
  }

  // A quarter-turned square keeps its bounding rect; pan and zoom are already included in it.
  function pointerToMap(rect, clientX, clientY, size, turns) {
    return unrotatePoint((clientX - rect.left) / rect.width * size,
                         (clientY - rect.top) / rect.height * size, size, turns);
  }
  var PAINTS = ["see_across_paint", "cover_paint", "cant_walk_paint", "uncertain_paint", "barrier_paint"];
  var HEIGHT_PAINTS = ["open", "ground", "top"];
  var TAG_KINDS = ["cover", "seeover", "walkable", "glyph", "seeacross", "wall"];

  function base64Bytes(text) {
    if (typeof atob !== "undefined") {
      var bin = atob(text), out = new Uint8Array(bin.length);
      for (var i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
      return out;
    }
    return new Uint8Array(Buffer.from(text, "base64"));
  }

  function bytesBase64(bytes) {
    if (typeof btoa !== "undefined") {
      var s = "";
      for (var i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
      return btoa(s);
    }
    return Buffer.from(bytes).toString("base64");
  }

  // [value, run, value, run, ...] over PX * PX pixels, row-major.
  function rleDecode(runs, ArrayType) {
    var out = new (ArrayType || Uint8Array)(PX * PX), pos = 0;
    for (var i = 0; i < runs.length; i += 2) {
      if (runs[i]) out.fill(runs[i], pos, pos + runs[i + 1]);
      pos += runs[i + 1];
    }
    return out;
  }

  // A paint string (P x P bits, little bit order, base64) <-> a Uint8Array of P * P cells.
  function unpackPaint(b64) {
    var bytes = base64Bytes(b64), out = new Uint8Array(P * P);
    for (var i = 0; i < out.length; i++) out[i] = (bytes[i >> 3] >> (i & 7)) & 1;
    return out;
  }

  function packPaint(cells) {
    var bytes = new Uint8Array(P * P / 8), any = false;
    for (var i = 0; i < cells.length; i++) if (cells[i]) { bytes[i >> 3] |= 1 << (i & 7); any = true; }
    return any ? bytesBase64(bytes) : null;
  }

  // Mutate a height-brush store. Painting replaces the other brushes at these cell indices;
  // erasing clears only the chosen brush, as the page's erase tool does for legacy paint.
  function paintHeightCells(store, kind, cells, value) {
    if (HEIGHT_PAINTS.indexOf(kind) < 0) throw new Error("Unknown height brush: " + kind);
    store[kind] = store[kind] || new Uint8Array(P * P);
    cells.forEach(function (cell) {
      store[kind][cell] = value ? 1 : 0;
      if (value) HEIGHT_PAINTS.forEach(function (other) {
        if (other !== kind && store[other]) store[other][cell] = 0;
      });
    });
  }

  // pageState = {edits: map -> editable state, height_paint?: loaded document}.
  // Keep maps outside a filtered page, and omit every empty brush and map.
  function heightPaintExport(pageState) {
    var original = (pageState.height_paint || {}).maps || {}, edits = pageState.edits || {};
    var out = { maps: {} };
    Object.keys(Object.assign({}, original, edits)).forEach(function (name) {
      var paints = edits[name] ? edits[name].heightPaints : editsFrom(null, original[name]).heightPaints;
      var entry = {};
      HEIGHT_PAINTS.forEach(function (kind) {
        var packed = paints && paints[kind] ? packPaint(paints[kind]) : null;
        if (packed) entry[kind] = packed;
      });
      // Starting-height brushes ("set:6.0") are written by hand, not on this page: carry them over,
      // minus any cell a page brush now paints (brushes stay disjoint).
      Object.keys(original[name] || {}).forEach(function (kind) {
        if (!/^set:/.test(kind)) return;
        var cells = unpackPaint(original[name][kind]);
        HEIGHT_PAINTS.forEach(function (other) {
          var painted = paints && paints[other];
          if (painted) for (var i = 0; i < cells.length; i++) if (painted[i]) cells[i] = 0;
        });
        var packed = packPaint(cells);
        if (packed) entry[kind] = packed;
      });
      if (Object.keys(entry).length) out.maps[name] = entry;
    });
    return out;
  }

  function paintAt(cells, i) {
    return cells ? cells[((i >> 10) >> 2) * P + ((i & 1023) >> 2)] : 0;
  }

  // geometry.thin_padding: enclosed runs of 1-3 pixels, 8-connected per direction,
  // kept at a 12-pixel bbox span. Exemptions remove source pixels before padding to 4.
  function thinPadding(wall, boxes) {
    var size = PX * PX, exempt = new Uint8Array(size), out = new Uint8Array(size);
    // geometry.checked_thin_wall_exempt: a list of [x0, y0, x1, y1] integers with x0 <= x1 and y0 <= y1.
    function refuse(message) { var err = new Error(message); err.name = "GeometryError"; throw err; }
    if (boxes === undefined || boxes === null) boxes = [];
    if (!Array.isArray(boxes)) refuse("thin_wall_exempt must be a list of [x0, y0, x1, y1] boxes, got " + JSON.stringify(boxes));
    boxes.forEach(function (b) {
      if (!Array.isArray(b) || b.length !== 4 || !b.every(function (v) { return typeof v === "number" && Number.isInteger(v); }))
        refuse("thin_wall_exempt box " + JSON.stringify(b) + " must be a list of four ints [x0, y0, x1, y1]");
      if (b[0] > b[2] || b[1] > b[3])
        refuse("thin_wall_exempt box " + JSON.stringify(b) + " is inverted: need x0 <= x1 and y0 <= y1");
    });
    boxes.forEach(function (b) {
      for (var y = Math.max(0, b[1]); y <= Math.min(PX - 1, b[3]); y++)
        for (var x = Math.max(0, b[0]); x <= Math.min(PX - 1, b[2]); x++) exempt[y * PX + x] = 1;
    });
    var queue = new Int32Array(size);
    for (var vertical = 0; vertical < 2; vertical++) {
      var thin = new Uint8Array(size), seen = new Uint8Array(size), step = vertical ? PX : 1;
      for (var row = 0; row < PX; row++) {
        var col = 0, origin = vertical ? row : row * PX;
        while (col < PX) {
          if (!wall[origin + col * step]) { col++; continue; }
          var start = col;
          while (col < PX && wall[origin + col * step]) col++;
          var length = col - start;
          if (start > 0 && col < PX && length <= 3)
            for (var at = start; at < col; at++) thin[origin + at * step] = length;
        }
      }
      for (var i = 0; i < size; i++) {
        if (!thin[i] || seen[i]) continue;
        var head = 0, tail = 1, minX = i & 1023, maxX = minX, minY = i >> 10, maxY = minY;
        queue[0] = i; seen[i] = 1;
        while (head < tail) {
          var p = queue[head++], px = p & 1023, py = p >> 10;
          minX = Math.min(minX, px); maxX = Math.max(maxX, px);
          minY = Math.min(minY, py); maxY = Math.max(maxY, py);
          for (var yy = Math.max(0, py - 1); yy <= Math.min(PX - 1, py + 1); yy++)
            for (var xx = Math.max(0, px - 1); xx <= Math.min(PX - 1, px + 1); xx++) {
              var q = yy * PX + xx;
              if (thin[q] && !seen[q]) { seen[q] = 1; queue[tail++] = q; }
            }
        }
        if (Math.max(maxX - minX + 1, maxY - minY + 1) < 12) continue;
        for (var j = 0; j < tail; j++) {
          p = queue[j];
          if (exempt[p]) continue;
          var missing = 4 - thin[p], before = missing >> 1, after = missing - before;
          var axis = vertical ? p >> 10 : p & 1023;
          for (var shift = -before; shift <= after; shift++)
            if (axis + shift >= 0 && axis + shift < PX) out[p + shift * step] = 1;
        }
      }
    }
    for (var k = 0; k < size; k++) if (wall[k]) out[k] = 0;
    return out;
  }

  // geometry.wall_tag_pixels: points arrive in row-major order. Strict improvements
  // preserve both farthest-pair and nearest-wall ties. All cuts and joins are integer-only.
  function wallTagPixels(points, baseWall) {
    var out = new Uint8Array(PX * PX);
    if (!points.length) return out;
    var best = -1, e1, e2;
    for (var i = 0; i < points.length; i++) {
      var ax = points[i] & 1023, ay = points[i] >> 10;
      for (var j = 0; j < points.length; j++) {
        var bx = points[j] & 1023, by = points[j] >> 10;
        var distance = (bx - ax) * (bx - ax) + (by - ay) * (by - ay);
        if (distance > best) { best = distance; e1 = [ax, ay]; e2 = [bx, by]; }
      }
    }
    var vx = e2[0] - e1[0], vy = e2[1] - e1[1];
    function grow(x, y, cut) {
      for (var yy = Math.max(0, y - 2); yy <= Math.min(PX - 1, y + 2); yy++)
        for (var xx = Math.max(0, x - 2); xx <= Math.min(PX - 1, x + 2); xx++)
          if (!cut || ((xx - e1[0]) * vx + (yy - e1[1]) * vy >= 0 &&
                       (xx - e2[0]) * vx + (yy - e2[1]) * vy <= 0)) out[yy * PX + xx] = 1;
    }
    points.forEach(function (p) { grow(p & 1023, p >> 10, true); });
    [e1, e2].forEach(function (end) {
      var ex = end[0], ey = end[1], nearest = 26, tx, ty;
      for (var y = Math.max(0, ey - 5); y <= Math.min(PX - 1, ey + 5); y++)
        for (var x = Math.max(0, ex - 5); x <= Math.min(PX - 1, ex + 5); x++) {
          if (!baseWall[y * PX + x]) continue;
          var d = (x - ex) * (x - ex) + (y - ey) * (y - ey);
          if (d < nearest) { nearest = d; tx = x; ty = y; }
        }
      if (nearest > 25) return;
      var dx = Math.abs(tx - ex), dy = -Math.abs(ty - ey);
      var sx = ex < tx ? 1 : -1, sy = ey < ty ? 1 : -1, error = dx + dy;
      while (true) {
        grow(ex, ey, false);
        if (ex === tx && ey === ty) break;
        var twice = 2 * error;
        if (twice >= dy) { error += dy; ex += sx; }
        if (twice <= dx) { error += dx; ey += sy; }
      }
    });
    return out;
  }

  // Compose in the same order as geometry.masks. The gate omits wall tags; cover
  // blocks sight and walking, but never enters either wall mask.
  function compose(map, edits) {
    var tags = edits.tags || {}, paints = edits.paints || {};
    var maxId = 0, id, wallLines = {};
    for (var c = 0; c < map.candidates.length; c++) {
      var candidate = map.candidates[c];
      maxId = Math.max(maxId, candidate.id);
      if (tags[candidate.id] === "wall") {
        if (candidate.kind !== "line") {
          var err = new Error("wall tag on candidate " + candidate.id + " requires a line, got " + candidate.kind);
          err.name = "GeometryError"; throw err;
        }
        wallLines[candidate.id] = [];
      }
    }
    var tagOf = new Uint8Array(maxId + 1);   // 0 none, 1 cover, 2 see-across, 3 other
    Object.keys(tags).forEach(function (key) {
      id = Number(key);
      if (id <= maxId) tagOf[id] = tags[key] === "cover" ? 1 : tags[key] === "seeacross" ? 2 : 3;
    });
    var sight = new Uint8Array(PX * PX), walk = new Uint8Array(PX * PX), coverOut = new Uint8Array(PX * PX);
    var baseWall = new Uint8Array(PX * PX), seeAcross = new Uint8Array(PX * PX);
    var labels = map.labels, opaque = map.opaque, outline = map.outline;
    var cover = paints.cover_paint, across = paints.see_across_paint, cantWalk = paints.cant_walk_paint;
    for (var i = 0; i < PX * PX; i++) {
      var t = labels[i] ? tagOf[labels[i]] : 0;
      // a cover tag is the box inside its drawn outline (geometry `masks`, 2026-10-26); paint covers what it covers
      var isCover = (t === 1 && !(outline && outline[i])) || paintAt(cover, i) === 1;
      var isAcross = t === 2 || paintAt(across, i) === 1;
      baseWall[i] = !opaque[i] && !isAcross ? 1 : 0;
      seeAcross[i] = isAcross ? 1 : 0;
      if (wallLines[labels[i]]) wallLines[labels[i]].push(i);
      walk[i] = opaque[i] && !isCover && !paintAt(cantWalk, i) ? 1 : 0;
      coverOut[i] = isCover ? 1 : 0;
    }
    var extra = thinPadding(baseWall, edits.thin_wall_exempt), gateWall = new Uint8Array(baseWall);
    for (i = 0; i < PX * PX; i++) if (!seeAcross[i] && extra[i]) gateWall[i] = 1;
    var wall = new Uint8Array(baseWall), ids = Object.keys(wallLines);
    if (ids.length) {
      ids.forEach(function (key) {
        var grown = wallTagPixels(wallLines[key], baseWall);
        for (var j = 0; j < PX * PX; j++) if (grown[j] && !seeAcross[j]) wall[j] = 1;
      });
      extra = thinPadding(wall, edits.thin_wall_exempt);
      for (i = 0; i < PX * PX; i++) if (!seeAcross[i] && extra[i]) wall[i] = 1;
    } else wall.set(gateWall);
    for (i = 0; i < PX * PX; i++) sight[i] = wall[i] || coverOut[i] ? 1 : 0;
    return { sight: sight, walk: walk, cover: coverOut, wall: wall, gate_wall: gateWall };
  }

  function roundHalfEven(v) {
    var f = Math.floor(v), d = v - f;
    if (d > 0.5) return f + 1;
    if (d < 0.5) return f;
    return f % 2 === 0 ? f : f + 1;
  }

  // geometry.line_blocked: the pixels of np.round(np.linspace(a, b, n + 1)), ends trimmed.
  function linePixels(line) {
    var ax = line[0], ay = line[1], bx = line[2], by = line[3];
    var n = Math.max(Math.abs(bx - ax), Math.abs(by - ay)), out = [];
    if (n === 0) return out;
    var sx = (bx - ax) / n, sy = (by - ay) / n;
    for (var i = END_SKIP; i <= n - END_SKIP; i++) {
      var x = i === n ? bx : i * sx + ax, y = i === n ? by : i * sy + ay;
      out.push(roundHalfEven(y) * PX + roundHalfEven(x));
    }
    return out;
  }

  // A line with either end on a cover box isn't judged (geometry.kill_line_result, 2026-10-26): the flat test can't
  // tell a player standing on top of a box from one behind it.
  function onCover(cover, x, y) {
    if (!cover) return false;
    var yy = Math.min(PX - 1, Math.max(0, Math.floor(y))), xx = Math.min(PX - 1, Math.max(0, Math.floor(x)));
    return cover[yy * PX + xx] === 1;
  }

  function riskOne(sight, lines, cover) {
    var blocked = [], judged = 0;
    lines.forEach(function (line, k) {
      if (onCover(cover, line[0], line[1]) || onCover(cover, line[2], line[3])) return;
      judged += 1;
      var px = linePixels(line);
      for (var j = 0; j < px.length; j++) if (sight[px[j]]) { blocked.push(k); return; }
    });
    var share = judged ? blocked.length / judged : null;
    return { qualifying: judged, on_cover: lines.length - judged, blocked: blocked, share: share,
             passes: share === null ? null : share <= BAR };
  }

  function clone(value) { return JSON.parse(JSON.stringify(value)); }

  // The whole tags.json. `edits[name]`: {touched, tags: {id: tag}, paints: {key: cells | null},
  // cover_reviewed}. An untouched map keeps its loaded entry exactly; a touched one keeps its
  // unknown fields and the loaded rows of tags it didn't change.
  function exportTags(original, maps, edits) {
    var out = clone(original);
    out.maps = out.maps || {};
    Object.keys(edits).forEach(function (name) {
      var e = edits[name], map = maps[name];
      if (!e || !e.touched || !map) return;
      var entry = out.maps[name] || {};
      var before = {};
      (entry.tags || []).forEach(function (row) { before[row.id] = row; });
      var byId = {};
      map.candidates.forEach(function (c) { byId[c.id] = c; });
      var rows = Object.keys(e.tags).map(Number).sort(function (a, b) { return a - b; }).map(function (id) {
        var old = before[id], c = byId[id];
        if (old && old.tag === e.tags[id]) return old;
        return { id: id, tag: e.tags[id], kind: c.kind, bbox: c.bbox, px: c.px };
      });
      if (rows.length || entry.tags) entry.tags = rows;
      if (e.thin_wall_exempt !== undefined) entry.thin_wall_exempt = clone(e.thin_wall_exempt);
      var packed = {};
      PAINTS.forEach(function (key) {
        packed[key] = e.paints[key] ? packPaint(e.paints[key]) : null;
        if (packed[key]) entry[key] = packed[key]; else delete entry[key];
      });
      if (rows.length && !entry.params) entry.params = clone(map.params);
      if ((rows.length || PAINTS.some(function (k) { return packed[k]; })) && !entry.image_sha) entry.image_sha = map.image_sha;
      entry.cover_reviewed = !!e.cover_reviewed;
      if (!entry.specials) entry.specials = [];
      out.maps[name] = entry;
    });
    return out;
  }

  // A map's editable state from its loaded entry.
  function editsFrom(entry, heightEntry) {
    var e = { touched: false, heightTouched: false, tags: {}, paints: {}, heightPaints: {},
              cover_reviewed: !!(entry && entry.cover_reviewed) };
    ((entry && entry.tags) || []).forEach(function (row) { e.tags[row.id] = row.tag; });
    if (entry && entry.thin_wall_exempt !== undefined) e.thin_wall_exempt = clone(entry.thin_wall_exempt);
    PAINTS.forEach(function (key) { e.paints[key] = entry && entry[key] ? unpackPaint(entry[key]) : null; });
    HEIGHT_PAINTS.forEach(function (key) { e.heightPaints[key] = heightEntry && heightEntry[key] ? unpackPaint(heightEntry[key]) : null; });
    return e;
  }

  // ---- Chokes (docs/superpowers/specs/2026-10-02-timing-gaps-design.md, section 2; app/replays/choke_assets.py).
  // A choke is {id, name, cells, source: "auto" | "hand", deleted}; cells index the 128 x 128 grid (8 px a
  // cell): cell = row * 128 + col. Every edit returns a new list and leaves its input alone. An edited choke
  // becomes source "hand", which choke_assets.merge keeps on re-detection; a deleted one stays as a tombstone
  // with its cells, so the merge's overlap rule stops detection from bringing it back.
  var G = 128;

  function chokeCopy(c) {
    var d = { id: c.id, name: c.name, cells: c.cells.slice(), source: c.source || "auto", deleted: !!c.deleted };
    if (typeof c.site === "string" && c.site) d.site = c.site;   // last key, as choke_assets.as_dict writes it
    return d;
  }

  function maxId(chokes) {
    var m = 0;
    chokes.forEach(function (c) { m = Math.max(m, c.id); });
    return m;
  }

  function highWater(chokes, nextId) { return Math.max(nextId || 1, maxId(chokes) + 1); }

  function sortedCells(cells) {
    var seen = {}, out = [];
    cells.forEach(function (x) { x = Number(x); if (!seen[x]) { seen[x] = true; out.push(x); } });
    return out.sort(function (a, b) { return a - b; });
  }

  function edit(chokes, id, fn) {
    return chokes.map(function (c) { var d = chokeCopy(c); if (c.id === id) fn(d); return d; });
  }

  // The live choke whose cells include `cell` (null when none).
  function selectAt(chokes, cell) {
    for (var i = 0; i < chokes.length; i++) {
      var c = chokes[i];
      if (!c.deleted && c.cells.indexOf(cell) >= 0) return c;
    }
    return null;
  }

  function rename(chokes, id, name) {
    return edit(chokes, id, function (c) { c.name = String(name); c.source = "hand"; });
  }

  // The site letter a choke is an entrance of (a string), or none (null or ""); like a rename it makes the choke "hand".
  function setSite(chokes, id, site) {
    return edit(chokes, id, function (c) {
      if (typeof site === "string" && site) c.site = site; else delete c.site;
      c.source = "hand";
    });
  }

  function remove(chokes, id) {
    return edit(chokes, id, function (c) { c.deleted = true; c.source = "hand"; });
  }

  // Shifts a choke's cells by whole cells; cells pushed off the grid are dropped (a move that would drop
  // every cell is refused). A choke's first move in a session also leaves a tombstone, with a new id, on the
  // cells it had as loaded, whatever its source: otherwise re-detection could find the passage there again
  // and recreate it (a choke renamed in an earlier session loads as "hand", yet may still sit on detected
  // cells). `original` is the list as loaded this session (default: `chokes`); a choke not in it (added
  // this session) gets no tombstone, and none is added while a tombstone with exactly those cells exists,
  // so later moves add nothing. Returns {chokes, nextId}.
  function move(chokes, id, dCol, dRow, nextId, original) {
    var next = highWater(chokes, nextId), target = null, loadedCells = null;
    chokes.forEach(function (c) { if (c.id === id) target = c; });
    if (!target || target.deleted || (!dCol && !dRow)) return { chokes: chokes.map(chokeCopy), nextId: next };
    (original || chokes).forEach(function (c) { if (c.id === id && !c.deleted) loadedCells = c.cells; });
    if (loadedCells) {
      var key = JSON.stringify(sortedCells(loadedCells));
      chokes.forEach(function (c) { if (c.deleted && JSON.stringify(sortedCells(c.cells)) === key) loadedCells = null; });
    }
    var detected = loadedCells;
    var cells = [];
    target.cells.forEach(function (x) {
      var col = (x % G) + dCol, row = Math.floor(x / G) + dRow;
      if (col >= 0 && col < G && row >= 0 && row < G) cells.push(row * G + col);
    });
    if (!cells.length) return { chokes: chokes.map(chokeCopy), nextId: next };
    var out = edit(chokes, id, function (c) { c.cells = sortedCells(cells); c.source = "hand"; });
    if (detected) {
      out.push({ id: next, name: String(next), cells: detected.slice(), source: "hand", deleted: true });
      next += 1;
    }
    return { chokes: out, nextId: next };
  }

  // A new hand choke on `cells`, named by its id. Returns {chokes, nextId}.
  function add(chokes, cells, nextId) {
    var next = highWater(chokes, nextId), out = chokes.map(chokeCopy);
    cells = sortedCells(cells).filter(function (x) { return x >= 0 && x < G * G; });
    if (!cells.length) return { chokes: out, nextId: next };
    out.push({ id: next, name: String(next), cells: cells, source: "hand", deleted: false });
    return { chokes: out, nextId: next + 1 };
  }

  // choke_assets.save's body: {"version": 1, "map", "next_id", "chokes"} sorted by id, keys in its order.
  function exportAsset(map, chokes, nextId) {
    return { version: 1, map: map, next_id: highWater(chokes, nextId),
             chokes: chokes.map(chokeCopy).sort(function (a, b) { return a.id - b.id; }) };
  }

  // The file text exactly as choke_assets.save writes it: json.dumps(body, indent=1) + "\n", whose
  // ensure_ascii escapes every character outside printable ASCII (and DEL) as \uXXXX. JS strings are
  // UTF-16, so escaping per code unit gives Python's surrogate pairs for astral characters.
  function assetText(body) {
    return JSON.stringify(body, null, 1).replace(/[\u007f-￿]/g, function (ch) {
      return "\\u" + ("000" + ch.charCodeAt(0).toString(16)).slice(-4);
    }) + "\n";
  }

  // ---- Map features (docs/superpowers/plans/2026-10-04-map-interaction-tagger.md). `Features` holds the
  // pure model the features panel edits; every function returns new values and leaves its inputs alone.
  var Features = {};

  // -- The state reducer: a line-for-line twin of app/replays/map_feature_state.py (its docstring is the
  // contract). tests/replays/test_map_feature_tagger.py runs both on the same event fixtures.
  var FS_EVENTS = ["switch", "shoot", "activate", "destroy", "proximity_enter", "proximity_leave", "reset", "observed",
                   "motion_complete", "scheduled"];
  var FS_PRIORITY = { reset: 0, destroy: 1, motion_complete: 2, "switch": 3, shoot: 3, observed: 3,
                      activate: 3, proximity_enter: 4, proximity_leave: 5, scheduled: 6 };
  var FS_MAX_STEPS = 10000;

  function fsError(message) { var e = new Error(message); e.name = "FeatureStateError"; return e; }
  function isNum(v) { return typeof v === "number" && isFinite(v); }
  function present(v) { return v !== undefined && v !== null; }

  function known(value) {
    if (value && typeof value === "object" && value.status === "known" && isNum(value.value)) return value.value;
    return null;
  }

  function fsStates(feature) {
    var out = {};
    (feature.states || []).forEach(function (s) { out[s.name] = s; });
    return out;
  }

  function fsFresh(feature, epoch, generation) {
    return { state: present(feature.initial_state) ? feature.initial_state : null, epoch: epoch,
             generation: generation, occupants: [], anonymous: 0, motion: null, pending: [], queue: [] };
  }

  function occupancy(st) { return st.occupants.length + st.anonymous; }

  function guardOk(guard, st) {
    if (!present(guard)) return true;
    var keys = typeof guard === "object" ? Object.keys(guard) : [];
    if (keys.length !== 1) throw fsError("a guard is one condition: " + JSON.stringify(guard));
    var key = keys[0], arg = guard[key], results;
    if (key === "all") {
      results = arg.map(function (g) { return guardOk(g, st); });
      return results.indexOf(false) >= 0 ? false : (results.indexOf(null) >= 0 ? null : true);
    }
    if (key === "any") {
      results = arg.map(function (g) { return guardOk(g, st); });
      return results.indexOf(true) >= 0 ? true : (results.indexOf(null) >= 0 ? null : false);
    }
    if (key === "not") { var r = guardOk(arg, st); return r === null ? null : !r; }
    if (key === "state_in") return arg.indexOf(st.state) >= 0;
    if (key === "occupants_eq") return occupancy(st) === arg;
    if (key === "occupants_gt") return occupancy(st) > arg;
    if (key === "motion_idle") return (st.motion === null) === !!arg;
    if (key === "unresolved") return null;
    throw fsError("unknown guard " + key);
  }

  function fsMatch(feature, st, event) {
    var unresolved = false, rows = feature.transitions || [];
    for (var i = 0; i < rows.length; i++) {
      var row = rows[i];
      if (row.event !== event.kind) continue;
      if (event.kind === "scheduled" && (present(row.name) ? row.name : null) !== (present(event.name) ? event.name : null)) continue;
      if (row.from !== "*" && (row.from || []).indexOf(st.state) < 0) continue;
      var ok = guardOk(present(row.guard) ? row.guard : null, st);
      if (ok === null) { unresolved = true; continue; }
      if (ok) return [row, null];
    }
    return [null, unresolved ? "unresolved_guard" : "no_transition"];
  }

  function fsSchedule(st, t, kind, name) {
    st.pending.push({ t: t, kind: kind, name: present(name) ? name : null, generation: st.generation, epoch: st.epoch });
  }

  function fsFollowUp(st, row, t) {
    var follow = row.follow_up;
    if (!follow) return [];
    var after = known(follow.after);
    if (after === null) return ["unresolved_follow_up"];
    fsSchedule(st, t + after, "scheduled", follow.name);
    return [];
  }

  function fsEnter(feature, st, row, t) {
    var notes = [], states = fsStates(feature);
    st.generation += 1;
    st.pending = [];
    var motion = row.motion;
    if (motion) {
      st.motion = { row: present(row.id) ? row.id : null, from: st.state, to: present(row.to) ? row.to : null, start: t,
                    duration: known(motion.duration) };
      st.state = present(motion.state) ? motion.state : null;
      if (st.motion.duration === null) notes.push("unresolved_duration");
      else fsSchedule(st, t + st.motion.duration, "motion_complete");
    } else {
      st.state = present(row.to) ? row.to : null;
      st.motion = null;
      notes = notes.concat(fsFollowUp(st, row, t));
    }
    if ((states[st.state] || {}).terminal) { st.pending = []; st.queue = []; st.motion = null; }
    return notes;
  }

  function fsRow(feature, id) {
    var rows = feature.transitions || [];
    for (var i = 0; i < rows.length; i++) if (rows[i].id === id) return rows[i];
    return null;
  }

  function pendingKey(a, b) {
    if (a.t !== b.t) return a.t < b.t ? -1 : 1;
    if (FS_PRIORITY[a.kind] !== FS_PRIORITY[b.kind]) return FS_PRIORITY[a.kind] - FS_PRIORITY[b.kind];
    var an = a.name || "", bn = b.name || "";
    return an < bn ? -1 : an > bn ? 1 : 0;
  }

  function fsSnapshot(st) {
    return { state: st.state, epoch: st.epoch, generation: st.generation, occupancy: occupancy(st),
             moving: st.motion !== null,
             pending: st.pending.slice().sort(pendingKey).map(function (p) { return [p.t, p.kind, p.name]; }) };
  }

  function fsApply(feature, st, event) {
    st = clone(st);
    var kind = event.kind, t = Number(event.t);
    if (FS_EVENTS.indexOf(kind) < 0) throw fsError("unknown event " + kind);
    var entry = { t: t, kind: kind };
    if (present(event.name)) entry.name = event.name;
    var states = fsStates(feature);

    function done(result, reason, row, notes) {
      entry.result = result;
      if (reason) entry.reason = reason;
      if (row) entry.transition = present(row.id) ? row.id : null;
      if (notes && notes.length) entry.notes = notes;
      var snap = fsSnapshot(st);
      Object.keys(snap).forEach(function (k) { entry[k] = snap[k]; });
      return [st, entry];
    }

    if (kind === "reset") { st = fsFresh(feature, st.epoch + 1, st.generation + 1); return done("applied"); }
    if (kind === "motion_complete" || kind === "scheduled") {
      if (!("generation" in event) || !("epoch" in event)) return done("rejected", "no_token");
      if (event.epoch !== st.epoch || event.generation !== st.generation) return done("stale");
      st.pending = st.pending.filter(function (p) {
        return !(p.kind === event.kind && p.name === (present(event.name) ? event.name : null) && p.t === t);
      });
      if (kind === "motion_complete") {
        var motion = st.motion;
        if (motion === null) return done("stale");
        st.state = motion.to; st.motion = null;
        var notes = fsFollowUp(st, fsRow(feature, motion.row) || {}, t);
        var queued = st.queue; st.queue = [];
        queued.forEach(function (q) {
          var copy = Object.assign({}, q, { t: t }), out = fsApply(feature, st, copy);
          st = out[0];
          (entry.released = entry.released || []).push(out[1].result);
        });
        return done("applied", null, null, notes);
      }
    }
    if ((states[st.state] || {}).terminal) return done("rejected", "terminal");
    if (kind === "observed") {
      if (!Object.prototype.hasOwnProperty.call(states, event.state)) return done("rejected", "unknown_state");
      st.generation += 1;
      st.state = event.state; st.motion = null; st.pending = [];
      return done("applied");
    }
    var who = present(event.occupant) ? event.occupant : null;
    if (kind === "proximity_enter") {
      if (who === null) st.anonymous += 1;
      else if (st.occupants.indexOf(who) >= 0) return done("ignored", "duplicate_occupant");
      else st.occupants = st.occupants.concat([who]).sort();
    } else if (kind === "proximity_leave") {
      if (who === null) {
        if (!st.anonymous) return done("rejected", "unknown_occupant");
        st.anonymous -= 1;
      } else if (st.occupants.indexOf(who) < 0) return done("rejected", "unknown_occupant");
      else st.occupants = st.occupants.filter(function (o) { return o !== who; });
    }
    var m = fsMatch(feature, st, event);
    if (m[0]) { var n = fsEnter(feature, st, m[0], t); return done("applied", null, m[0], n); }
    if (kind === "proximity_enter" || kind === "proximity_leave") return done("applied", "occupancy_only");
    if (st.motion !== null) {
      var current = fsRow(feature, st.motion.row) || {}, policy = present(current.mid_motion) ? current.mid_motion : "unresolved";
      var mo = st.motion;
      if (policy === "ignore") return done("ignored", "in_motion");
      if (policy === "queue") {
        var q = {};
        Object.keys(event).forEach(function (k) { if (k !== "t") q[k] = event[k]; });
        st.queue.push(q);
        return done("queued");
      }
      if (policy === "restart") {
        st.generation += 1; st.pending = []; mo.start = t;
        if (mo.duration !== null) fsSchedule(st, t + mo.duration, "motion_complete");
        return done("applied", "restart", current);
      }
      if (policy === "reverse") {
        if (mo.duration === null) return done("rejected", "unresolved_duration");
        var elapsed = Math.min(Math.max(t - mo.start, 0.0), mo.duration);
        st.generation += 1; st.pending = [];
        var from = mo.from; mo.from = mo.to; mo.to = from;
        mo.start = t - (mo.duration - elapsed);
        fsSchedule(st, t + elapsed, "motion_complete");
        return done("applied", "reverse", current);
      }
      return done("rejected", "unresolved_policy");
    }
    return done("rejected", m[1]);
  }

  function fsRun(feature, events, until) {
    return fsEvaluate(feature, events, until).trace;
  }

  function fsEvaluate(feature, events, until) {
    var st = fsFresh(feature, 0, 0);
    events.forEach(function (e) { if (FS_EVENTS.indexOf(e.kind) < 0) throw fsError("unknown event " + e.kind); });
    var inputs = events.map(function (e, i) { return [i, e]; }).sort(function (a, b) {
      var ta = Number(a[1].t), tb = Number(b[1].t);
      if (ta !== tb) return ta - tb;
      if (FS_PRIORITY[a[1].kind] !== FS_PRIORITY[b[1].kind]) return FS_PRIORITY[a[1].kind] - FS_PRIORITY[b[1].kind];
      return a[0] - b[0];
    });
    var trace = [], i = 0;
    while (true) {
      if (trace.length >= FS_MAX_STEPS) throw fsError("more than " + FS_MAX_STEPS + " events: a follow-up loop?");
      var nIn = i < inputs.length ? inputs[i][1] : null;
      var nP = st.pending.length ? st.pending.slice().sort(pendingKey)[0] : null;
      if (nIn === null && nP === null) break;
      var useInput = nP === null || (nIn !== null && (Number(nIn.t) < nP.t ||
        (Number(nIn.t) === nP.t && FS_PRIORITY[nIn.kind] <= FS_PRIORITY[nP.kind])));
      var ev = useInput ? nIn : nP;
      if (present(until) && Number(ev.t) > until) break;
      if (useInput) i += 1;
      var out = fsApply(feature, st, ev);
      st = out[0];
      if (!useInput) out[1].scheduled = true;
      trace.push(out[1]);
    }
    return {state: st, trace: trace};
  }

  Features.known = known;
  Features.initial = function (feature) { return fsFresh(feature, 0, 0); };
  Features.apply = fsApply;
  Features.run = fsRun;
  Features.evaluate = fsEvaluate;
  Features.guardOk = guardOk;
  Features.PRIORITY = FS_PRIORITY;

  // -- The schema's model operations (app/replays/map_feature_schema.py is the reference; its presets and
  // checklist seed are embedded in the page by scripts/control_tagger.py, not copied here).
  var SCHEMA_VERSION = 1, UV_MAX = 10000, PAINT_BYTES = 256 * 256 / 8;
  var ID_KINDS = ["feature", "trigger", "route", "floor", "bundle"];
  var LISTS = ["features", "triggers", "routes", "floors", "bundles"];
  var ID_RE = /^(feature|trigger|route|floor|bundle)-([1-9][0-9]*)$/;
  var EDITORIAL = ["name", "notes", "review", "ui", "parser_bindings", "category"];
  var TOP_EDITORIAL = ["checklist", "next_id", "image_sha", "runtime_digest", "ui", "notes"];

  function emptyMf() {
    return { version: SCHEMA_VERSION, next_id: 1, features: [], triggers: [], routes: [], floors: [], bundles: [],
             checklist: {} };
  }

  function eachObject(mf, fn) {
    LISTS.forEach(function (kind) {
      (Array.isArray(mf[kind]) ? mf[kind] : []).forEach(function (o) { if (o && typeof o === "object") fn(kind, o); });
    });
  }

  function nextNumber(mf) {
    var top = 0;
    eachObject(mf, function (_, o) { var m = ID_RE.exec(String(o.id)); if (m) top = Math.max(top, Number(m[2])); });
    var n = mf.next_id;
    return Math.max(typeof n === "number" && Math.floor(n) === n ? n : 1, top + 1);
  }

  function allocate(mf, kind) {
    if (ID_KINDS.indexOf(kind) < 0) throw new Error("unknown id kind " + kind);
    var out = clone(mf), n = nextNumber(out);
    out.next_id = n + 1;
    return { id: kind + "-" + n, mf: out };
  }

  function listOf(kind) { return kind === "feature" ? "features" : kind + "s"; }
  function kindOf(id) { var m = ID_RE.exec(String(id)); return m ? m[1] : null; }

  function find(mf, id) {
    var kind = kindOf(id);
    if (!kind) return null;
    var list = mf[listOf(kind)] || [];
    for (var i = 0; i < list.length; i++) if (list[i] && list[i].id === id) return list[i];
    return null;
  }

  // A new feature from a preset template (an object from the page's embedded presets). A traversal preset
  // (`route` given: the page's route template) also gets its route, owned by the feature.
  function create(mf, template, name, extra, route) {
    var a = allocate(mf, "feature"), out = a.mf;
    var f = Object.assign({ id: a.id, name: name || a.id }, clone(template), extra || {});
    f.id = a.id;
    out.features = (out.features || []).concat([f]);
    var routeId = null;
    if (route) {
      var r = allocate(out, "route");
      out = r.mf;
      routeId = r.id;
      out.routes = (out.routes || []).concat([Object.assign({ id: r.id, name: (name || a.id) + " route", owner: a.id }, clone(route))]);
    }
    return { mf: out, id: a.id, route: routeId };
  }

  function addObject(mf, kind, body) {
    var a = allocate(mf, kind), out = a.mf, list = listOf(kind);
    out[list] = (out[list] || []).concat([Object.assign({}, clone(body || {}), { id: a.id })]);
    return { mf: out, id: a.id };
  }

  // Edit one object's field (a path of keys/indexes). Returns a new catalogue.
  function setField(mf, id, path, value) {
    var out = clone(mf), obj = find(out, id);
    if (!obj) throw new Error("no object " + id);
    var cur = obj;
    for (var i = 0; i < path.length - 1; i++) {
      if (cur[path[i]] === undefined || cur[path[i]] === null) cur[path[i]] = typeof path[i + 1] === "number" ? [] : {};
      cur = cur[path[i]];
    }
    if (value === undefined) delete cur[path[path.length - 1]];
    else cur[path[path.length - 1]] = clone(value);
    return out;
  }

  function renameObject(mf, id, name) { return setField(mf, id, ["name"], String(name)); }

  function link(mf, triggerId, featureId, event) {
    var out = clone(mf), t = find(out, triggerId);
    if (!t || !find(out, featureId)) throw new Error("link needs an existing trigger and feature");
    t.targets = t.targets || [];
    if (!t.targets.some(function (x) { return x.feature === featureId && x.event === event; }))
      t.targets.push({ feature: featureId, event: event });
    return out;
  }

  function unlink(mf, triggerId, featureId, event) {
    var out = clone(mf), t = find(out, triggerId);
    if (t) t.targets = (t.targets || []).filter(function (x) { return !(x.feature === featureId && (!event || x.event === event)); });
    return out;
  }

  // Every typed reference as [from id, field, to id] (map_feature_schema.references).
  function references(mf) {
    var out = [];
    function floorRef(src, field, v) { if (typeof v === "string") out.push([src, field, v]); }
    (mf.features || []).forEach(function (f) {
      if (typeof f.parent === "string") out.push([f.id, "parent", f.parent]);
      if (typeof f.bundle === "string") out.push([f.id, "bundle", f.bundle]);
      if (Array.isArray(f.floors)) f.floors.forEach(function (fl) { floorRef(f.id, "floors", fl); });
      (f.states || []).forEach(function (s) {
        (s.sight || []).forEach(function (occ) { floorRef(f.id, "states." + s.name + ".sight.floor", (occ.bounds || {}).floor); });
      });
      floorRef(f.id, "base_edits.ground_binding", (f.base_edits || {}).ground_binding);
    });
    (mf.triggers || []).forEach(function (t) {
      (t.targets || []).forEach(function (x) { if (x && typeof x.feature === "string") out.push([t.id, "targets", x.feature]); });
      floorRef(t.id, "floor", t.floor);
    });
    (mf.routes || []).forEach(function (r) {
      if (typeof r.owner === "string") out.push([r.id, "owner", r.owner]);
      (r.endpoints || []).forEach(function (e) { floorRef(r.id, "endpoints." + e.id + ".floor", e.floor); });
      if (r.access && typeof r.access === "object")
        (r.access.sites || []).forEach(function (s) { floorRef(r.id, "access." + s.id + ".floor", s.floor); });
    });
    (mf.bundles || []).forEach(function (b) { (b.members || []).forEach(function (m) { out.push([b.id, "members", m]); }); });
    return out;
  }

  function referrers(mf, target) {
    return references(mf).filter(function (r) { return r[2] === target; }).map(function (r) { return [r[0], r[1]]; });
  }

  // Rewrites every reference to `from` as `to` (null: drop it, or mark a floor unresolved).
  function rewriteRefs(mf, from, to) {
    var unres = { status: "unresolved" };
    function fl(v) { return v === from ? (to === null ? clone(unres) : to) : v; }
    (mf.features || []).forEach(function (f) {
      if (f.parent === from) { if (to === null) delete f.parent; else f.parent = to; }
      if (f.bundle === from) { if (to === null) delete f.bundle; else f.bundle = to; }
      if (Array.isArray(f.floors)) {
        f.floors = f.floors.map(fl).filter(function (x) { return typeof x === "string"; });
      }
      (f.states || []).forEach(function (s) {
        (s.sight || []).forEach(function (occ) { if (occ.bounds && occ.bounds.floor === from) occ.bounds.floor = fl(from); });
      });
      if (f.base_edits && f.base_edits.ground_binding === from) f.base_edits.ground_binding = to;
    });
    (mf.triggers || []).forEach(function (t) {
      t.targets = (t.targets || []).map(function (x) { return x.feature === from ? (to === null ? null : Object.assign({}, x, { feature: to })) : x; })
        .filter(function (x) { return x !== null; });
      if (t.floor === from) t.floor = fl(from);
    });
    (mf.routes || []).forEach(function (r) {
      if (r.owner === from) r.owner = to;
      (r.endpoints || []).forEach(function (e) { if (e.floor === from) e.floor = fl(from); });
      if (r.access && typeof r.access === "object") (r.access.sites || []).forEach(function (s) { if (s.floor === from) s.floor = fl(from); });
    });
    (mf.bundles || []).forEach(function (b) {
      b.members = (b.members || []).map(function (m) { return m === from ? to : m; }).filter(function (m) { return m !== null; });
    });
  }

  // Deletes an object. With references to it and neither option, nothing changes and the references are
  // returned (`refused`): no hidden dangling link. {cascade: true} removes the links (and the routes a
  // deleted feature owns, and its child features' parent links); {relink: id} points them at another object.
  function removeObject(mf, id, opts) {
    opts = opts || {};
    var refs = referrers(mf, id);
    if (refs.length && !opts.cascade && !opts.relink) return { mf: clone(mf), dangling: refs, refused: true };
    var out = clone(mf), kind = kindOf(id);
    if (!kind || !find(out, id)) return { mf: out, dangling: [], refused: true };
    out[listOf(kind)] = out[listOf(kind)].filter(function (o) { return o.id !== id; });
    var removed = [id];
    if (opts.relink) {
      if (!find(out, opts.relink) || kindOf(opts.relink) !== kind) throw new Error("relink needs an existing " + kind);
      rewriteRefs(out, id, opts.relink);
    } else {
      if (kind === "feature") {
        (out.routes || []).filter(function (r) { return r.owner === id; }).forEach(function (r) { removed.push(r.id); });
        out.routes = (out.routes || []).filter(function (r) { return r.owner !== id; });
      }
      removed.forEach(function (gone) { rewriteRefs(out, gone, null); });
    }
    return { mf: out, dangling: [], refused: false, removed: removed };
  }

  // A copy of a feature with fresh ids for it and what it owns (its routes, its child features), internal
  // links remapped. Triggers aimed at the original aim at the copy too only with {keepExternal: true}.
  function duplicate(mf, id, opts) {
    opts = opts || {};
    var out = clone(mf), orig = find(out, id);
    if (!orig || kindOf(id) !== "feature") throw new Error("duplicate needs a feature");
    var map = {}, a;
    var family = [orig].concat((out.features || []).filter(function (f) { return f.parent === id; }));
    family.forEach(function (f) { a = allocate(out, "feature"); out = a.mf; map[f.id] = a.id; });
    var routes = (out.routes || []).filter(function (r) { return map[r.owner]; });
    routes.forEach(function (r) { a = allocate(out, "route"); out = a.mf; map[r.id] = a.id; });
    family.forEach(function (f) {
      var c = clone(f);
      c.id = map[f.id];
      if (map[c.parent]) c.parent = map[c.parent];
      delete c.bundle;
      if (f.id === id) c.name = (f.name || f.id) + " (copy)";
      out.features.push(c);
    });
    routes.forEach(function (r) {
      var c = clone(r);
      c.id = map[r.id]; c.owner = map[r.owner];
      out.routes.push(c);
    });
    if (opts.keepExternal) {
      (out.triggers || []).forEach(function (t) {
        var extra = [];
        (t.targets || []).forEach(function (x) { if (map[x.feature]) extra.push(Object.assign({}, x, { feature: map[x.feature] })); });
        t.targets = (t.targets || []).concat(extra);
      });
    }
    return { mf: out, id: map[id], ids: map };
  }

  // Undo/redo over whole immutable snapshots: links and properties undo with the strokes. `high` is the
  // allocation high-water mark: the largest next number any snapshot of this history has reached (or the caller
  // carried in from a save, a recovery or an import). It only grows, and every present is raised to it, so an
  // id allocated, undone and allocated again is never handed out twice; the content itself undoes as before
  // (next_id is editorial).
  function mfHighWater(mf) { return isObj(mf) ? nextNumber(mf) : 1; }
  function raiseNextId(mf, high) {
    if (!isObj(mf) || !high || nextNumber(mf) >= high) return mf;
    var out = clone(mf);
    out.next_id = high;
    return out;
  }
  function history(present, high) {
    var hw = Math.max(high || 1, mfHighWater(present));
    return { past: [], present: raiseNextId(present, hw), future: [], high: hw };
  }
  function historyPush(h, next) {
    var hw = Math.max(h.high || 1, mfHighWater(next));
    return { past: h.past.concat([h.present]), present: raiseNextId(next, hw), future: [], high: hw };
  }
  function undo(h) {
    if (!h.past.length) return h;
    return { past: h.past.slice(0, -1), present: raiseNextId(h.past[h.past.length - 1], h.high),
             future: [h.present].concat(h.future), high: h.high };
  }
  function redo(h) {
    if (!h.future.length) return h;
    return { past: h.past.concat([h.present]), present: raiseNextId(h.future[0], h.high), future: h.future.slice(1),
             high: h.high };
  }

  // -- Canonical JSON and SHA-256 (map_feature_schema.digest: sorted keys, no spaces, ASCII escapes).
  function canonicalJson(v) {
    if (v === null || typeof v !== "object") {
      if (typeof v === "number" && !isFinite(v)) throw new Error("non-finite number");
      return JSON.stringify(v).replace(/[\u007f-￿]/g, function (ch) {
        return "\\u" + ("000" + ch.charCodeAt(0).toString(16)).slice(-4);
      });
    }
    if (Array.isArray(v)) return "[" + v.map(canonicalJson).join(",") + "]";
    return "{" + Object.keys(v).filter(function (k) { return v[k] !== undefined; }).sort().map(function (k) {
      return canonicalJson(k) + ":" + canonicalJson(v[k]);
    }).join(",") + "}";
  }

  var SHA_K = [0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786,
    0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
    0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb,
    0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3, 0x748f82ee, 0x78a5636f,
    0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2];

  // SHA-256 of an ASCII string (canonicalJson's output is ASCII), as hex.
  function sha256Hex(text) {
    var n = text.length, words = new Array(((n + 9 + 63) >> 6) << 4).fill(0), i;
    for (i = 0; i < n; i++) words[i >> 2] |= (text.charCodeAt(i) & 0xff) << (24 - (i & 3) * 8);
    words[n >> 2] |= 0x80 << (24 - (n & 3) * 8);
    words[words.length - 1] = n * 8;
    var h = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];
    var w = new Array(64);
    function rotr(x, r) { return (x >>> r) | (x << (32 - r)); }
    for (var blk = 0; blk < words.length; blk += 16) {
      for (i = 0; i < 16; i++) w[i] = words[blk + i] | 0;
      for (i = 16; i < 64; i++) {
        var s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >>> 3);
        var s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >>> 10);
        w[i] = (w[i - 16] + s0 + w[i - 7] + s1) | 0;
      }
      var a = h[0], b = h[1], c = h[2], d = h[3], e = h[4], f = h[5], g = h[6], hh = h[7];
      for (i = 0; i < 64; i++) {
        var t1 = (hh + (rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)) + ((e & f) ^ (~e & g)) + SHA_K[i] + w[i]) | 0;
        var t2 = ((rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) | 0;
        hh = g; g = f; f = e; e = (d + t1) | 0; d = c; c = b; b = a; a = (t1 + t2) | 0;
      }
      h = [h[0] + a, h[1] + b, h[2] + c, h[3] + d, h[4] + e, h[5] + f, h[6] + g, h[7] + hh].map(function (x) { return x | 0; });
    }
    return h.map(function (x) { return ("00000000" + (x >>> 0).toString(16)).slice(-8); }).join("");
  }

  function digest(value) { return sha256Hex(canonicalJson(value)).slice(0, 16); }

  function runtimeProjection(mf) {
    mf = withoutFloorSelectors(mf);
    var out = {};
    Object.keys(mf).forEach(function (k) { if (TOP_EDITORIAL.indexOf(k) < 0) out[k] = clone(mf[k]); });
    LISTS.forEach(function (kind) {
      if (!Array.isArray(mf[kind])) return;
      out[kind] = mf[kind].map(function (o) {
        if (!o || typeof o !== "object") return o;
        var c = {};
        Object.keys(o).forEach(function (k) { if (EDITORIAL.indexOf(k) < 0) c[k] = clone(o[k]); });
        return c;
      }).sort(function (x, y) {
        var a = x && typeof x === "object" ? String(x.id) : "", b = y && typeof y === "object" ? String(y.id) : "";
        return a < b ? -1 : a > b ? 1 : 0;
      });
    });
    return out;
  }

  function withoutFloorSelectors(source) {
    var mf = clone(source);
    delete mf.floors;
    function bounds(b) { if (b && b.ref === "ground") delete b.floor; }
    (mf.features || []).forEach(function(f) {
      delete f.floors;
      if (f.base_edits) delete f.base_edits.ground_binding;
      (f.states || []).concat((f.rotation || {}).phases || []).forEach(function(s) {
        bounds(s.sight_bounds); bounds(s.bounds);
        (s.sight || []).forEach(function(o) { bounds(o.bounds); });
      });
    });
    (mf.triggers || []).forEach(function(t) { delete t.floor; });
    (mf.routes || []).forEach(function(r) {
      (r.endpoints || []).concat(isObj(r.access) ? r.access.sites || [] : []).forEach(function(e) { delete e.floor; });
    });
    return mf;
  }

  function tagCanonicalJson(value) {
    function typed(v, path) {
      if (v === null) return ["null"];
      if (typeof v === "boolean") return ["bool", v];
      if (typeof v === "number") {
        if (!Number.isFinite(v)) throw new Error(path + ": nonfinite number");
        if (Number.isInteger(v) && !Number.isSafeInteger(v)) throw new Error(path + ": whole number outside JavaScript safe range");
        var bytes = new ArrayBuffer(8), view = new DataView(bytes);
        view.setFloat64(0, v === 0 ? 0 : v, false);
        var hex = "";
        for (var i = 0; i < 8; i++) hex += view.getUint8(i).toString(16).padStart(2, "0");
        return ["number", hex];
      }
      if (typeof v === "string") return ["string", v];
      if (Array.isArray(v)) return ["array", v.map(function(x, i) { return typed(x, path + "[" + i + "]"); })];
      if (isObj(v)) return ["object", Object.keys(v).sort().map(function(k) { return [k, typed(v[k], path + "." + k)]; })];
      throw new Error(path + ": unsupported JSON value");
    }
    return canonicalJson(["feature-tags-v2", typed(value, "$")]);
  }

  function runtimeDigest(mf) { return sha256Hex(tagCanonicalJson(runtimeProjection(mf))).slice(0, 16); }

  // -- Validation: a twin of map_feature_schema.validate (same codes and places; test_map_feature_tagger.py
  // compares them). `seed` is the map's checklist seed from the page ([{key, label, preset, expected}]).
  var GEOMETRY_TYPES = ["point", "polyline", "polygon", "paint"], TRIGGER_TYPES = ["switch", "shoot", "proximity", "other"];
  var ROUTE_KINDS = ["zipline", "rope", "teleporter", "drop", "custom"], IN_TRANSIT = ["complete", "abort", "unresolved"];
  var BOUND_REFS = ["ground", "world", "all_height", "unresolved"];
  var GUARD_KEYS = ["all", "any", "not", "state_in", "occupants_eq", "occupants_gt", "motion_idle", "unresolved"];
  var MID_MOTION = ["ignore", "restart", "queue", "reverse", "unresolved"];

  function isObj(v) { return v !== null && typeof v === "object" && !Array.isArray(v); }
  function finite(x) { return typeof x === "number" && isFinite(x); }
  function uvOk(p) { return Array.isArray(p) && p.length === 2 && p.every(function (c) { return finite(c) && c >= 0 && c <= UV_MAX; }); }
  function geometryProblems(g, allowed) {
    allowed = allowed || GEOMETRY_TYPES;
    var out = [];
    function err(code, message) {out.push({code:code, message:message});}
    if (!isObj(g) || allowed.indexOf(g.type) < 0) {err("bad_geometry", "geometry must be one of " + allowed.join(", ")); return out;}
    if (g.type === "point" && !uvOk(g.uv)) err("bad_coordinates", "a point needs uv [u, v] within 0..10000");
    else if (g.type === "polyline" || g.type === "polygon") {
      var need = g.type === "polyline" ? 2 : 3;
      if (!Array.isArray(g.uv) || g.uv.length < need || !g.uv.every(uvOk))
        err("bad_coordinates", "a " + g.type + " needs at least " + need + " uv points within 0..10000");
      if (g.type === "polyline" && "width" in g && !(finite(g.width) && g.width > 0))
        err("bad_dimensions", "a polyline's width must be a positive number");
    } else if (g.type === "paint") {
      var ok = typeof g.cells === "string" && /^[A-Za-z0-9+/]*={0,2}$/.test(g.cells) && g.cells.length % 4 === 0;
      var len = ok ? g.cells.length / 4 * 3 - g.cells.match(/=*$/)[0].length : -1;
      if (len !== PAINT_BYTES) err("bad_paint", "paint must be " + PAINT_BYTES + " bytes of base64");
    }
    return out;
  }
  function pyRepr(v) { return v === null || v === undefined ? "None" : typeof v === "string" ? "'" + v + "'" : JSON.stringify(v); }

  function checkVersion(mf) {
    if (!isObj(mf)) return "map_features is not an object";
    if (mf.version !== SCHEMA_VERSION) return "map_features version " + pyRepr(mf.version) + " is not " + SCHEMA_VERSION +
      "; refusing to read or rewrite it";
    return null;
  }

  function validate(mf, seed, specials) {
    var errors = [], warnings = [];
    function err(where, code, message) { errors.push({ where: where, code: code, message: message }); }
    function warn(where, code, message) { warnings.push({ where: where, code: code, message: message }); }
    var problem = checkVersion(mf);
    if (problem) { err("map_features", "incompatible_version", problem); return { errors: errors, warnings: warnings }; }
    mf = withoutFloorSelectors(mf);

    function value(where, v, unit, required) {
      if (required === undefined) required = true;
      if (v === undefined || v === null) {
        if (required) err(where, "missing_value", "missing; use {\"status\": \"unresolved\"} for an unknown value");
        return false;
      }
      if (!isObj(v) || (v.status !== "known" && v.status !== "unresolved")) { err(where, "bad_value", "not a value object"); return false; }
      if (v.status === "unresolved") return true;
      if (!finite(v.value) || v.value < 0) err(where, "bad_value", "known value must be a finite number >= 0");
      if (unit && v.unit !== unit) err(where, "bad_unit", "unit must be '" + unit + "'");
      return false;
    }
    function geometry(where, g, allowed) {
      geometryProblems(g, allowed).forEach(function(p) {err(where, p.code, p.message);});
    }
    function landing(where, l) {
      if (!isObj(l)) {err(where, 'bad_landing', 'landing needs measured world position-z and tolerance'); return;}
      var z = known(l.world_z), tolerance = known(l.tolerance);
      if (z === null || !finite(z) || l.world_z.unit !== 'm' || tolerance === null ||
          !finite(tolerance) || !(tolerance > 0 && tolerance <= .5) || l.tolerance.unit !== 'm')
        err(where, 'bad_landing', 'world position-z and tolerance (0, 0.5] must be finite metres');
    }
    function guard(where, g) {
      if (g === undefined || g === null) return;
      var keys = isObj(g) ? Object.keys(g) : [];
      if (keys.length !== 1 || GUARD_KEYS.indexOf(keys[0]) < 0) { err(where, "bad_guard", "unknown guard"); return; }
      var key = keys[0], arg = g[key];
      if (key === "all" || key === "any") (Array.isArray(arg) ? arg : []).forEach(function (sub, i) { guard(where + "." + key + "[" + i + "]", sub); });
      else if (key === "not") guard(where + ".not", arg);
      else if (key === "unresolved") warn(where, "unresolved_guard", "guard unresolved: the transition can't run until it is described");
    }

    var ids = {};
    eachObject(mf, function (kind, o) {
      var oid = o.id, singular = kind.slice(0, -1);
      if (typeof oid !== "string" || !ID_RE.test(oid) || oid.indexOf(singular + "-") !== 0)
        err(kind + ":" + (oid === undefined ? "None" : oid), "bad_id", "id must be '" + singular + "-<n>'");
      else if (ids[oid]) err(oid, "duplicate_id", "id used twice (" + ids[oid] + " and " + kind + ")");
      else ids[oid] = kind;
    });
    LISTS.forEach(function (kind) { if (kind in mf && !Array.isArray(mf[kind])) err(kind, "bad_shape", kind + " must be a list"); });
    function byId(list) { var out = {}; (Array.isArray(list) ? list : []).forEach(function (o) { if (isObj(o)) out[o.id] = o; }); return out; }
    var features = byId(mf.features), floors = byId(mf.floors), bundles = byId(mf.bundles);
    function has(map, k) { return Object.prototype.hasOwnProperty.call(map, k); }
    references(mf).forEach(function (r) {
      var field = r[1], expected = { parent: features, owner: features, targets: features, members: features, bundle: bundles }[field] || floors;
      if (!has(expected, r[2])) err(r[0], "dangling_reference", field + " -> " + pyRepr(r[2]) + ", which doesn't exist");
    });
    Object.keys(floors).forEach(function (k) {
      var fl = floors[k], band = fl.z_band;
      if (band === undefined || band === null) warn(fl.id, "unresolved_floor", "floor has no height band: a manual label only");
      else if (!(Array.isArray(band) && band.length === 2 && band.every(finite) && band[0] < band[1]))
        err(fl.id, "bad_dimensions", "z_band must be [low, high] metres with low < high");
      else if (!fl.height_sha) warn(fl.id, "unbound_floor", "a height band without the height asset it was read from");
      else if (!Number.isInteger(fl.origin_z)) warn(fl.id, "unframed_floor", "a height band without the lowest floor (origin_z) of the asset it was read from: it stops binding when the map's heights are rebuilt");
    });
    Object.keys(features).forEach(function (k) { validateFeature(features[k]); });
    function validateFeature(f) {
      var fid = f.id, states = Array.isArray(f.states) ? f.states : [];
      var names = states.filter(isObj).map(function (s) { return s.name; });
      var uniq = names.filter(function (n, i) { return names.indexOf(n) === i; });
      if (uniq.length !== names.length || !names.every(function (n) { return typeof n === "string" && n; }))
        err(fid, "bad_states", "state names must be unique non-empty strings");
      var init = f.initial_state;
      if (init === undefined || init === null) warn(fid, "uncertain_initial_state", "round-start state not given");
      else if (names.indexOf(init) < 0) err(fid, "bad_state_reference", "initial_state is not one of its states");
      var rowIds = {}, rows = f.transitions || [];
      rows.forEach(function (row, i) {
        var where = fid + ".transitions[" + i + "]";
        if (!isObj(row)) { err(where, "bad_shape", "a transition is an object"); return; }
        if (typeof row.id !== "string" || rowIds[row.id]) err(where, "duplicate_id", "transition ids must be unique strings within the feature");
        rowIds[row.id] = true;
        if (FS_EVENTS.indexOf(row.event) < 0 || row.event === "motion_complete" || row.event === "reset")
          err(where, "bad_event", "unknown or reducer-owned event");
        if (row.event === "activate") warn(where, "unresolved_trigger", "what starts this transition is not classified yet");
        var src = row.from;
        if (src !== "*" && !(Array.isArray(src) && src.every(function (s) { return names.indexOf(s) >= 0; })))
          err(where, "bad_state_reference", "from names a state the feature doesn't have");
        if (names.indexOf(row.to) < 0) err(where, "bad_state_reference", "to is not one of its states");
        var motion = row.motion;
        if (motion !== undefined && motion !== null) {
          if (!isObj(motion) || names.indexOf(motion.state) < 0) err(where, "bad_state_reference", "motion.state must be one of its states");
          else if (value(where + ".motion.duration", motion.duration, "s")) warn(where, "unresolved_timing", "motion duration unresolved");
          var mm = row.mid_motion === undefined ? "unresolved" : row.mid_motion;
          if (MID_MOTION.indexOf(mm) < 0) err(where, "bad_policy", "mid_motion must be one of " + MID_MOTION.join(", "));
          else if (mm === "unresolved") warn(where, "unresolved_policy", "what a press during the motion does is unresolved");
        }
        var follow = row.follow_up;
        if (follow !== undefined && follow !== null) {
          if (!isObj(follow) || typeof follow.name !== "string") err(where, "bad_follow_up", "follow_up needs a name");
          else if (value(where + ".follow_up.after", follow.after, "s")) warn(where, "unresolved_timing", "follow-up delay unresolved");
          else if (!rows.some(function (r) { return isObj(r) && r.event === "scheduled" && r.name === follow.name; }))
            err(where, "dangling_reference", "no row handles the scheduled event");
        }
        guard(where + ".guard", row.guard);
      });
      states.forEach(function (s) {
        if (!isObj(s)) return;
        var where = fid + ".states." + (s.name === undefined ? "None" : s.name);
        ["blocks_movement", "blocks_sight"].forEach(function (key) {
          if (key in s && typeof s[key] !== "boolean") err(where, "bad_shape", key + " is true or false");
        });
        if (s.footprint !== undefined && s.footprint !== null) geometry(where + ".footprint", s.footprint);
        (s.sight || []).forEach(function (occ, j) { occluder(where + ".sight[" + j + "]", occ); });
      });
      var rot = f.rotation;
      if (f.sight_source_area !== undefined && f.sight_source_area !== null) {
        if (!isObj(rot)) err(fid, "bad_source_area", "a sight source area belongs to a rotating door");
        geometry(fid + ".sight_source_area", f.sight_source_area, ["paint"]);
      }
      if (f.sliding !== undefined) {
        slidingProblems(f).concat(slidingVerticalProblems(f)).forEach(function(message) { warn(fid + ".sliding", "motion_incomplete", message); });
        if (isObj(f.sliding) && Object.prototype.hasOwnProperty.call(f.sliding,"movement_cutoff") && slidingMovementCutoff(f) === null)
          err(fid + ".sliding.movement_cutoff", "bad_movement_cutoff", "conservative movement cutoff must be a known fraction >= 0 and < 1");
      }
      if ((f.capabilities || []).indexOf("rotating") >= 0) {
        if (!isObj(rot) || rot.pivot === undefined || rot.pivot === null || rot.panel === undefined || rot.panel === null)
          warn(fid, "motion_incomplete", "rotating door without a pivot and panel: motion not fully described");
        else geometry(fid + ".rotation.pivot", rot.pivot, ["point"]);
      }
      if (isObj(f.noise) && f.noise.origin !== undefined && f.noise.origin !== null) geometry(fid + ".noise.origin", f.noise.origin, ["point"]);
      var edits = f.base_edits || {};
      ["potential_ground", "remove_sight"].forEach(function (key) {
        if (edits[key] !== undefined && edits[key] !== null) geometry(fid + ".base_edits." + key, edits[key]);
      });
      (edits.reclassify || []).forEach(function (rc, k) {
        var where = fid + ".base_edits.reclassify[" + k + "]";
        if (!isObj(rc) || ["cover_paint", "cant_walk_paint", "tag", "base"].indexOf(rc.source) < 0 || rc.geometry === undefined || rc.geometry === null)
          err(where, "bad_reclassify", "reclassify names its source and the exact geometry");
        else geometry(where, rc.geometry);
      });
    }
    function occluder(where, occ) {
      if (!isObj(occ)) { err(where, "bad_shape", "an occluder is an object"); return; }
      geometry(where + ".geometry", occ.geometry, ["polyline", "polygon"]);
      var b = occ.bounds;
      if (!isObj(b) || BOUND_REFS.indexOf(b.ref) < 0) { err(where, "bad_bounds", "bounds.ref must be one of " + BOUND_REFS.join(", ")); return; }
      if (b.ref === "unresolved") { warn(where, "unresolved_height", "sight bounds unresolved: saved, pending, blocks nothing"); return; }
      if (b.ref === "all_height") return;
      var unres = [value(where + ".bounds.bottom", b.bottom, "m"), value(where + ".bounds.top", b.top, "m")];
      if (unres[0] || unres[1]) warn(where, "unresolved_height", "a sight bound is unresolved");
      else if (b.bottom.value >= b.top.value) err(where, "bad_dimensions", "bottom must be below top");
    }
    (Array.isArray(mf.triggers) ? mf.triggers : []).forEach(function (t) {
      if (!isObj(t)) return;
      var tid = t.id;
      if (TRIGGER_TYPES.indexOf(t.type) < 0) err(tid, "bad_trigger", "type must be one of " + TRIGGER_TYPES.join(", "));
      if (t.geometry !== undefined && t.geometry !== null) geometry(tid + ".geometry", t.geometry, ["point", "polygon", "paint"]);
      if (t.type === "proximity") {
        var area = t.geometry !== undefined && t.geometry !== null && (t.geometry.type === "polygon" || t.geometry.type === "paint");
        if (!area) {
          if (t.range === undefined || t.range === null) err(tid, "missing_range", "a proximity trigger needs an area or an explicitly unresolved range");
          else if (value(tid + ".range", t.range, "m")) warn(tid, "unresolved_range", "proximity range unresolved");
        }
      }
      var targets = t.targets || [];
      if (!targets.length) warn(tid, "no_target", "trigger linked to nothing");
      targets.forEach(function (x) { if (!isObj(x) || FS_EVENTS.indexOf(x.event) < 0) err(tid, "bad_target", "a target is {feature, event} with a known event"); });
    });
    (Array.isArray(mf.routes) ? mf.routes : []).forEach(function (r) { if (isObj(r)) validateRoute(r); });
    function validateRoute(r) {
      var rid = r.id;
      if (ROUTE_KINDS.indexOf(r.kind) < 0) err(rid, "bad_route", "kind must be one of " + ROUTE_KINDS.join(", "));
      var ends = r.endpoints;
      if (!Array.isArray(ends) || ends.length !== 2) { err(rid, "missing_endpoint", "a route has exactly two endpoints"); return; }
      var names = {};
      ends.forEach(function (e) {
        if (!isObj(e) || typeof e.id !== "string") { err(rid, "missing_endpoint", "an endpoint needs an id"); return; }
        names[e.id] = true;
        if (e.uv === undefined || e.uv === null) err(rid + "." + e.id, "missing_endpoint", "endpoint not placed");
        else if (!uvOk(e.uv)) err(rid + "." + e.id, "bad_coordinates", "endpoint uv must be within 0..10000");
        if ('landing' in e) landing(rid + '.' + e.id + '.landing', e.landing);
      });
      var access = r.access === undefined ? "endpoint_only" : r.access;
      if (isObj(access)) {
        (access.sites || []).forEach(function (s) {
          if (!isObj(s) || !uvOk(s.uv) || typeof s.id !== "string") err(rid, "bad_coordinates", "an access site needs an id and uv");
          else names[s.id] = true;
        });
        warn(rid, "unsupported_access", "intermediate access is recorded but not yet consumable");
      } else if (access !== "endpoint_only") err(rid, "bad_route", "access is 'endpoint_only' or {sites: [...]}");
      if (r.path !== undefined && r.path !== null) geometry(rid + ".path", r.path, ["polyline"]);
      (r.directions || []).forEach(function (d, i) {
        var where = rid + ".directions[" + i + "]";
        if (!isObj(d) || !names[d.from] || !names[d.to] || d.from === d.to) { err(where, "bad_route", "a direction joins two of the route's endpoints or access sites"); return; }
        var u1 = value(where + ".entry", d.entry, "s"), u2 = value(where + ".transit", d.transit, "s");
        if (u1 || u2) warn(where, "unresolved_cost", "travel cost unresolved: the arc is saved but not consumable");
        if (d.length !== undefined && d.length !== null) value(where + ".length", d.length, "m", false);
      });
      if (!r.directions || !r.directions.length) err(rid, "bad_route", "a route needs at least one direction");
      (r.quiet_directions || []).forEach(function (d, i) {
        var where = rid + '.quiet_directions[' + i + ']';
        if (!isObj(d) || !names[d.from] || !names[d.to] || d.from === d.to) {
          err(where, 'bad_route', 'quiet direction must join distinct route endpoints'); return;
        }
        ['entry', 'transit'].forEach(function (key) {value(where + '.' + key, d[key], 's');});
      });
      (r.quiet_cuts || []).forEach(function (cut, i) {
        ['from', 'to'].forEach(function (key) {
          var point = isObj(cut) ? cut[key] : null, where = rid + '.quiet_cuts[' + i + '].' + key;
          if (!isObj(point) || !uvOk(point.uv)) err(where, 'bad_coordinates', 'quiet cut needs a placed measured landing');
          else landing(where + '.landing', point.landing);
        });
      });
      var it = r.in_transit === undefined ? "unresolved" : r.in_transit;
      if (IN_TRANSIT.indexOf(it) < 0) err(rid, "bad_route", "in_transit must be one of " + IN_TRANSIT.join(", "));
      else if (r.states !== undefined && r.states !== null && it === "unresolved")
        warn(rid, "unresolved_policy", "conditional route with no policy for travel underway at closure");
      var owner = features[r.owner];
      if (r.states !== undefined && r.states !== null) {
        var owned = ((owner || {}).states || []).map(function (s) { return s.name; });
        if (!Array.isArray(r.states) || !r.states.every(function (s) { return owned.indexOf(s) >= 0; }))
          err(rid, "bad_state_reference", "a route's states are states of its owner");
      }
      var good = ends.filter(function (e) { return isObj(e) && uvOk(e.uv); });
      if (good.length === 2 && good[0].uv[0] === good[1].uv[0] && good[0].uv[1] === good[1].uv[1]) {
        warn(rid, "zero_length", "endpoints share a position");
      }
      (specials || []).forEach(function (sp) {
        if (!sp || !Array.isArray(sp.a) || !Array.isArray(sp.b) || good.length !== 2) return;
        var k = function (p) { return p[0] + "," + p[1]; };
        var pair = [k(sp.a), k(sp.b)].sort().join("|"), mine = [k(good[0].uv), k(good[1].uv)].sort().join("|");
        if (pair === mine) warn(rid, "duplicates_special", "this route repeats a legacy special: it would run twice");
      });
    }
    Object.keys(bundles).forEach(function (k) { if (!(bundles[k].members || []).length) warn(bundles[k].id, "empty_bundle", "a bundle with no members"); });
    (seed || []).forEach(function (cat) {
      if (cat.expected === null || cat.expected === undefined) return;
      var n = (mf.features || []).filter(function (f) { return isObj(f) && f.category === cat.key; }).length;
      var entry = (mf.checklist || {})[cat.key] || {};
      if (n && n !== cat.expected) warn(cat.key, "count_mismatch", n + " annotated; the user's catalogue says " + cat.expected);
      else if (!n && entry.status === "user_reviewed" && !entry.none) warn(cat.key, "count_mismatch", "reviewed with none annotated");
    });
    return { errors: errors, warnings: warnings };
  }

  // -- The canonical catalogue: the whole tags.json the page edits, every map and unknown field kept.
  // `importCatalogue` is transactional: any problem leaves the current catalogue and returns the report by
  // map and feature. `seeds` = {map: checklist seed}. Returns {ok, catalogue, errors: [{map, where, code,
  // message}], warnings, affected: [{map, change}]}.
  function importCatalogue(current, text, seeds, specialsByMap) {
    var parsed, errors = [], warnings = [];
    try { parsed = typeof text === "string" ? JSON.parse(text) : clone(text); }
    catch (e) { return { ok: false, catalogue: current, errors: [{ map: null, where: "file", code: "bad_json", message: String(e.message) }], warnings: [], affected: [] }; }
    if (!isObj(parsed) || !isObj(parsed.maps))
      return { ok: false, catalogue: current, errors: [{ map: null, where: "file", code: "bad_shape", message: "not a tags.json: no maps object" }], warnings: [], affected: [] };
    Object.keys(parsed.maps).forEach(function (name) {
      var entry = parsed.maps[name];
      if (!isObj(entry) || !("map_features" in entry)) return;
      var rep = validate(entry.map_features, (seeds || {})[name], (specialsByMap || {})[name] || entry.specials);
      rep.errors.forEach(function (e) { errors.push(Object.assign({ map: name }, e)); });
      rep.warnings.forEach(function (w) { warnings.push(Object.assign({ map: name }, w)); });
    });
    var affected = diffCatalogues(current, parsed);
    if (errors.length) return { ok: false, catalogue: current, errors: errors, warnings: warnings, affected: affected };
    return { ok: true, catalogue: parsed, errors: [], warnings: warnings, affected: affected };
  }

  // What replacing `a` with `b` changes, per map: added / removed / features changed / other keys changed.
  function diffCatalogues(a, b) {
    var out = [], am = (a && a.maps) || {}, bm = (b && b.maps) || {};
    Object.keys(Object.assign({}, am, bm)).sort().forEach(function (name) {
      if (!(name in bm)) { out.push({ map: name, change: "removed" }); return; }
      if (!(name in am)) { out.push({ map: name, change: "added" }); return; }
      var fa = canonicalJson(am[name].map_features === undefined ? null : am[name].map_features);
      var fb = canonicalJson(bm[name].map_features === undefined ? null : bm[name].map_features);
      var ra = clone(am[name]), rb = clone(bm[name]);
      delete ra.map_features; delete rb.map_features;
      if (fa !== fb) out.push({ map: name, change: "features" });
      if (canonicalJson(ra) !== canonicalJson(rb)) out.push({ map: name, change: "tags" });
    });
    return out;
  }

  // The whole tags.json for download: exactly exportTags (the legacy tags and paints) plus, for each map
  // whose features were edited (`featureEdits[name].dirty`), its map_features with the map image's checksum
  // and the runtime digest (a claim readers recompute, never trust). A map with no feature edits, or not on
  // the page, keeps its loaded map_features byte for byte. So does a map whose loaded map_features this page
  // can't read (another schema version): an edit never replaces it.
  function exportCatalogue(canonical, maps, edits, featureEdits) {
    var out = exportTags(canonical, maps, edits);
    Object.keys(featureEdits || {}).forEach(function (name) {
      var fe = featureEdits[name];
      if (!fe || !fe.dirty || fe.incompatible || !isObj(fe.mf)) return;
      var loaded = ((canonical && canonical.maps) || {})[name];
      if (isObj(loaded) && loaded.map_features !== undefined && checkVersion(loaded.map_features) !== null) return;
      var mf = clone(fe.mf);
      if (maps[name] && maps[name].image_sha) mf.image_sha = maps[name].image_sha;
      mf.runtime_digest = runtimeDigest(mf);
      out.maps = out.maps || {};
      out.maps[name] = Object.assign({}, out.maps[name] || {}, { map_features: mf });
    });
    return out;
  }

  // -- Rasterising: the twin of app/control/features.py `raster` (same float operations in the same order, so
  // the cells agree bit for bit): P x P cells, row-major, tested at cell centres in u/v.
  var CELL_UV = UV_MAX / P;

  function segmentCells(out, a, b, r2) {
    var ax = Number(a[0]), ay = Number(a[1]), dx = Number(b[0]) - ax, dy = Number(b[1]) - ay, dd = dx * dx + dy * dy;
    for (var row = 0; row < P; row++) {
      var v = (row + 0.5) * CELL_UV;
      for (var col = 0; col < P; col++) {
        var u = (col + 0.5) * CELL_UV, ex, ey;
        if (dd === 0) { ex = u - ax; ey = v - ay; }
        else {
          var t = ((u - ax) * dx + (v - ay) * dy) / dd;
          t = Math.min(Math.max(t, 0.0), 1.0);
          ex = ax + t * dx - u; ey = ay + t * dy - v;
        }
        if (ex * ex + ey * ey <= r2) out[row * P + col] = 1;
      }
    }
  }

  function raster(geometry) {
    var out = new Uint8Array(P * P);
    if (!geometry) return out;
    var kind = geometry.type, i, j, row, col;
    if (kind === "paint") return unpackPaint(geometry.cells);
    if (kind === "point") {
      col = Math.min(Math.floor(geometry.uv[0] / CELL_UV), P - 1); row = Math.min(Math.floor(geometry.uv[1] / CELL_UV), P - 1);
      out[row * P + col] = 1;
      return out;
    }
    var pts = geometry.uv;
    if (kind === "polyline") {
      var width = Number(geometry.width || 0.0), r = Math.max(width / 2.0, CELL_UV / 2.0);
      for (i = 0; i + 1 < pts.length; i++) segmentCells(out, pts[i], pts[i + 1], r * r);
      return out;
    }
    if (kind === "polygon") {
      var n = pts.length;
      j = n - 1;
      for (i = 0; i < n; i++) {
        var xi = Number(pts[i][0]), yi = Number(pts[i][1]), xj = Number(pts[j][0]), yj = Number(pts[j][1]);
        if (yi !== yj) {
          for (row = 0; row < P; row++) {
            var v = (row + 0.5) * CELL_UV;
            if ((yi > v) === (yj > v)) continue;
            var xAt = (xj - xi) * (v - yi) / (yj - yi) + xi;
            for (col = 0; col < P; col++) if ((col + 0.5) * CELL_UV < xAt) out[row * P + col] ^= 1;
          }
        }
        j = i;
      }
      return out;
    }
    throw new Error("unknown geometry type " + kind);
  }

  // The preview masks with each feature's state drawn in: app/control/features.py `compose_masks`, bit for bit.
  // `sight`/`walk` are PX * PX Uint8Arrays (1 blocks / 1 walkable); returns new arrays.
  function composeFeatures(sight, walk, mf, states, placement) {
    var s = new Uint8Array(sight), w = new Uint8Array(walk);
    function apply(cells, fn) {
      for (var i = 0; i < PX * PX; i++) if (cells[((i >> 10) >> 2) * P + ((i & 1023) >> 2)]) fn(i);
    }
    (mf.features || []).forEach(function (f) {
      if (placement && (!placement[f.id] || !placement[f.id].ok)) return;
      if (f.sliding !== undefined && f.sliding !== null) return; // Separate motion/height preview.
      var st = stateOf(f, states);
      if (!st) return;
      if (st.footprint) {
        var cells = raster(st.footprint);
        if (st.blocks_movement) apply(cells, function (i) { w[i] = 0; });
        if (st.blocks_sight) apply(cells, function (i) { s[i] = 1; });
      }
      if (st.blocks_sight) (st.sight || []).forEach(function (occ) {
        if ((occ.bounds || {}).ref !== "unresolved") apply(raster(occ.geometry), function (i) { s[i] = 1; });
      });
    });
    return { sight: s, walk: w };
  }

  function resolvePlacement(cells, context) {
    var ordered = Array.from(new Set(cells)).sort(function(a,b) {return a-b;}), grouped = {}, counts = [];
    var path = context.path || 'geometry';
    function reason(code, bad, floors) {return {code: code, path: path, cells: bad, cell_count: bad.length, floor_counts: floors};}
    ordered.forEach(function(cell) {
      var count = context.flat ? Number(!!context.walk[cell]) : (context.floor_counts[cell] || 0), code = null;
      counts.push(count);
      if (!Number.isInteger(cell) || cell < 0 || cell >= 128 * 128) code = 'off_map';
      else if (!context.walk[cell]) code = 'off_ground';
      else if (!context.flat && context.unresolved[cell]) code = 'unresolved_height';
      else if (!context.flat && count === 0) code = 'missing_floor';
      else if (!context.flat && count !== 1) code = 'multi_floor';
      if (code) {var bucket = grouped[code] || (grouped[code] = [[], []]); bucket[0].push(cell); bucket[1].push(count);}
    });
    var reasons = Object.keys(grouped).sort().map(function(code) {return reason(code, grouped[code][0], grouped[code][1]);});
    if (!ordered.length) reasons.push(reason('empty_geometry', [], []));
    return {ok: reasons.length === 0, cells: ordered, floor_counts: counts, reasons: reasons};
  }

  // The engine requires more than half of an 8x8 pixel cell to be walkable.
  function walkableCells(pixels) {
    var counts = new Uint8Array(128 * 128), cells = new Uint8Array(128 * 128);
    if (pixels) for (var i = 0; i < pixels.length; i++) if (pixels[i])
      counts[Math.floor(Math.floor(i / PX) / 8) * 128 + Math.floor((i % PX) / 8)]++;
    for (var c = 0; c < cells.length; c++) cells[c] = counts[c] > 32 ? 1 : 0;
    return cells;
  }

  // Preview only: required parents and linked placements are atomic per bundle.
  function previewPlacement(mf, context) {
    var out = {}, features = {};
    (mf.features || []).forEach(function(f) {features[f.id] = f;});
    function reason(code, path) {return {code:code, path:path, cells:[], cell_count:0, floor_counts:[]};}
    function candidateFor(members) {
      var candidate = Object.assign({}, context, {walk:context.walk_px ? walkableCells(context.walk_px) : Array.from(context.walk)});
      var ground = (mf.features || []).filter(function(f) {return members.indexOf(f.id) >= 0 && (f.base_edits || {}).potential_ground;});
      if (context.flat && ground.length) {
        // Restoration is private to the bundle and precedes the same pixel reduction as Python.
        var pixels = context.walk_px ? Uint8Array.from(context.walk_px) : new Uint8Array(PX * PX);
        if (!context.walk_px) for (var i = 0; i < pixels.length; i++)
          pixels[i] = context.walk[Math.floor(Math.floor(i / PX) / 8) * 128 + Math.floor((i % PX) / 8)] ? 1 : 0;
        ground.forEach(function(f) {
          var g = f.base_edits.potential_ground;
          if (geometryProblems(g).length) return;
          var mask = raster(g);
          for (var i = 0; i < mask.length; i++) if (mask[i]) {
            var x = (i % P) * 4, y = Math.floor(i / P) * 4;
            for (var dy = 0; dy < 4; dy++) for (var dx = 0; dx < 4; dx++) pixels[(y + dy) * PX + x + dx] = 1;
          }
        });
        candidate.walk = walkableCells(pixels);
      }
      return candidate;
    }
    function partsOf(f, candidate) {
      var reasons = [];
      function shape(g, path) {
        var problems = geometryProblems(g);
        if (problems.length) {
          reasons.push(reason(problems.some(function(p) {return p.code === 'bad_coordinates';}) ? 'off_map' : 'invalid_geometry', path));
          return;
        }
        var cells = [], mask = raster(g);
        for (var i = 0; i < mask.length; i++) if (mask[i]) cells.push(Math.floor(Math.floor(i / P) / 2) * 128 + Math.floor((i % P) / 2));
        reasons = reasons.concat(resolvePlacement(cells, Object.assign({}, candidate, {path: path})).reasons);
      }
      function bounds(b, path) {
        var ref = b && b.ref, lo = b && known(b.bottom), hi = b && known(b.top);
        if (ref !== 'all_height' && !((ref === 'ground' || ref === 'world') && lo !== null && hi !== null && hi > lo))
          reasons.push({code: 'invalid_bounds', path: path, cells: [], cell_count: 0, floor_counts: []});
      }
      function parts(s, path, phase) {
        if (s.footprint || s.blocks_movement) shape(s.footprint, path + '.footprint');
        if (s.blocks_sight && s.footprint) bounds(s.sight_bounds, path + '.sight_bounds');
        (s.sight || []).forEach(function(o,i) {shape(o.geometry, path + '.sight[' + i + '].geometry'); bounds(o.bounds, path + '.sight[' + i + '].bounds');});
        if (phase && (s.panel || s.geometry || s.footprint)) {shape(s.panel || s.geometry || s.footprint, path + '.panel'); bounds(s.sight_bounds, path + '.sight_bounds');}
      }
      (f.states || []).forEach(function(s) {parts(s, 'features.' + f.id + '.states.' + s.name, false);});
      ((f.rotation || {}).phases || []).forEach(function(s,i) {parts(s, 'features.' + f.id + '.rotation.phases[' + i + ']', true);});
      ['potential_ground', 'remove_sight'].forEach(function(k) {if ((f.base_edits || {})[k]) shape(f.base_edits[k], 'features.' + f.id + '.base_edits.' + k);});
      (mf.triggers || []).forEach(function(t) {if ((t.targets || []).some(function(x) {return x.feature === f.id;})) shape(t.geometry, 'triggers.' + t.id + '.geometry');});
      (mf.routes || []).forEach(function(r) {if (r.owner === f.id) (r.endpoints || []).concat((r.access || {}).sites || []).forEach(function(e) {shape({type:'point', uv:e.uv}, 'routes.' + r.id + '.' + e.id);});});
      return reasons;
    }
    (mf.features || []).forEach(function(f) {
      var bundle = (mf.bundles || []).find(function(b) {return (b.members || []).indexOf(f.id) >= 0;});
      var candidate = candidateFor(bundle ? bundle.members : [f.id]), reasons = [], seen = {}, visiting = {};
      function visit(id) {
        if (visiting[id]) {reasons.push(reason('dependency_cycle', 'features.' + id + '.parent')); return;}
        if (seen[id]) return;
        seen[id] = true;
        var required = features[id];
        if (!required) {reasons.push(reason('missing_dependency', 'features.' + id)); return;}
        reasons = reasons.concat(partsOf(required, candidate));
        visiting[id] = true;
        if (required.parent) visit(required.parent);
        delete visiting[id];
      }
      visit(f.id);
      out[f.id] = {ok:!reasons.length, reasons:reasons};
    });
    (mf.bundles || []).forEach(function(b) {
      var reasons = [].concat.apply([], (b.members || []).map(function(id) {return out[id] ? out[id].reasons : [{code:'missing_member', path:id, cells:[], cell_count:0, floor_counts:[]}];}));
      if (reasons.length) (b.members || []).forEach(function(id) {if (out[id]) out[id] = {ok:false, reasons:reasons};});
    });
    return out;
  }

  function stateOf(feature, states) {
    var name = states && Object.prototype.hasOwnProperty.call(states, feature.id) ? states[feature.id] : feature.initial_state;
    var list = feature.states || [];
    for (var i = 0; i < list.length; i++) if (list[i].name === name) return list[i];
    return null;
  }

  // The twin of features.py `rotation_pose` (coordinates agree to rounding: cos/sin may differ in the last bit).
  function slidingClosed(feature) {
    var name = (feature.sliding || {}).closed_state;
    return (Array.isArray(feature.states) ? feature.states : []).find(function(s) {return isObj(s) && s.name === name;}) || null;
  }
  function slidingCenter(feature) {
    var points = slidingClosed(feature).footprint.uv;
    return [0, 1].map(function(i) {return points.reduce(function(n,p) {return n + p[i];},0) / points.length;});
  }
  function slidingProblems(feature) {
    var slide = feature.sliding;
    if (!isObj(slide)) return ["sliding definition missing"];
    if (!Array.isArray(feature.states) || !feature.states.every(function(s) {return isObj(s) && typeof s.name === "string";}))
      return ["sliding needs distinct existing open and closed states"];
    var names = feature.states.map(function(s) {return s.name;});
    if (names.indexOf(slide.open_state) < 0 || names.indexOf(slide.closed_state) < 0 || slide.open_state === slide.closed_state)
      return ["sliding needs distinct existing open and closed states"];
    var closed = slidingClosed(feature), panel = closed && closed.footprint;
    if (!panel || ["polygon", "polyline"].indexOf(panel.type) < 0 || geometryProblems(panel).length)
      return ["draw a valid closed polygon or polyline footprint first"];
    var axis = slide.axis === undefined ? "horizontal" : slide.axis;
    if (["horizontal", "vertical"].indexOf(axis) < 0)
      return ["choose whether the panel slides across the map or descends from above"];
    if (axis === "vertical") {
      if ((closed.sight || []).some(function(o) {return !o.geometry || ["polygon","polyline"].indexOf(o.geometry.type)<0 || geometryProblems(o.geometry).length;}))
        return ["draw valid closed sight edges for the descending panel"];
      return [];
    }
    if (!slide.open_center || slide.open_center.type !== "point" || geometryProblems(slide.open_center).length)
      return ["open panel centre unresolved"];
    if ((closed.sight || []).length) return ["separate closed sight edges are not supported by the sliding panel preview"];
    var centre = slidingCenter(feature);
    if (slide.open_center.uv[0] === centre[0] && slide.open_center.uv[1] === centre[1])
      return ["open and closed panel centres must differ"];
    return [];
  }
  function slidingPose(feature, closure) {
    if (typeof closure !== "number" || !Number.isFinite(closure) || slidingProblems(feature).length) return null;
    closure = Math.min(Math.max(closure,0),1);
    if (feature.sliding.axis === "vertical") return clone(slidingClosed(feature).footprint);
    var panel = slidingClosed(feature).footprint, centre = slidingCenter(feature), opened = feature.sliding.open_center.uv;
    var offset = [0,1].map(function(i) {return (opened[i] - centre[i]) * (1 - closure);});
    return Object.assign({}, panel, {uv: panel.uv.map(function(p) {return [p[0]+offset[0],p[1]+offset[1]];})});
  }
  function slidingCoverage(feature, closure) {
    var pose = slidingPose(feature, closure);
    if (!pose) return null;
    var cells = raster(pose), aperture = raster(slidingClosed(feature).footprint);
    for (var i=0;i<cells.length;i++) cells[i] &= aperture[i];
    return cells;
  }
  function slidingClosureAt(feature, state, t) {
    var slide = feature.sliding || {}, opened = slide.open_state, closed = slide.closed_state, motion = state.motion;
    if (!opened || !closed || opened === closed || !Number.isFinite(t)) return null;
    if (motion) {
      if (!Number.isFinite(motion.duration) || motion.duration <= 0 || !Number.isFinite(motion.start)) return null;
      if (!((motion.from === opened && motion.to === closed) || (motion.from === closed && motion.to === opened))) return null;
      var progress = Math.min(Math.max((t-motion.start)/motion.duration,0),1);
      return motion.to === closed ? progress : 1-progress;
    }
    return state.state === opened ? 0 : state.state === closed ? 1 : null;
  }

  function knownMetres(value) {
    var v = known(value);
    return Number.isFinite(v) && value.unit === "m" ? v : null;
  }
  function slidingMovementCutoff(feature) {
    var p = (feature.sliding || {}).movement_cutoff, v = known(p);
    return Number.isFinite(v) && 0 <= v && v < 1 && p.unit === "fraction" && p.basis === "conservative" ? v : null;
  }
  function slidingMovementBlocked(feature, closure) {
    if (typeof closure !== "number" || !Number.isFinite(closure)) return null;
    closure = Math.min(Math.max(closure,0),1);
    var slide = feature.sliding || {};
    if (Object.prototype.hasOwnProperty.call(slide,"movement_cutoff")) {
      var cutoff = slidingMovementCutoff(feature);
      return cutoff === null ? null : closure > cutoff;
    }
    if (closure === 0) return false;
    if (closure === 1) return true;
    var band = slidingVerticalBounds(feature,closure), clearance = knownMetres(slide.movement_clearance);
    return !band || clearance === null || clearance <= 0 ? null : knownMetres(band.bottom) < clearance;
  }
  function slidingVerticalProblems(feature) {
    if ((feature.sliding || {}).axis !== "vertical") return [];
    var height = knownMetres(feature.sliding.open_clearance), problems = [], closed = slidingClosed(feature);
    if (height === null || height <= 0)
      problems.push("open clearance in metres unresolved (player-height estimate is not a metre measurement)");
    if (!closed) return problems;
    var primary = closed.sight_bounds || {}, primaryLo = knownMetres(primary.bottom);
    var entries = [primary].concat((closed.sight || []).map(function(o) {return o.bounds || {};}));
    for (var i=0;i<entries.length;i++) {
      var b = entries[i], lo = knownMetres(b.bottom), hi = knownMetres(b.top);
      if (b.ref !== "ground" || lo === null || hi === null || !(0 <= lo && lo < hi)) {
        problems.push("descending panel needs finite ground-relative bottom/top bounds"); break;
      }
      if (height !== null && primaryLo !== null && lo + height - primaryLo < hi) {
        problems.push("fully open clearance must reach the top of every doorway sight blocker"); break;
      }
    }
    return problems;
  }
  function slidingVerticalBounds(feature, closure, bounds) {
    if (slidingProblems(feature).length || slidingVerticalProblems(feature).length || !Number.isFinite(closure) || feature.sliding.axis !== "vertical") return null;
    var primary = slidingClosed(feature).sight_bounds, target = bounds || primary;
    var lo = knownMetres(target.bottom), hi = knownMetres(target.top);
    if (target.ref !== "ground" || lo === null || hi === null || !(0 <= lo && lo < hi)) return null;
    var offset = (knownMetres(feature.sliding.open_clearance) - knownMetres(primary.bottom)) * (1 - Math.min(Math.max(closure,0),1));
    return Object.assign({},target,{bottom:{status:"known",value:Math.min(lo+offset,hi),unit:"m"},top:{status:"known",value:hi,unit:"m"}});
  }

  function rotationPose(feature, fraction) {
    var rot = feature.rotation || {};
    var phases = (rot.phases || []).filter(function (p) { return p && p.panel; }).sort(function (a, b) { return a.at - b.at; });
    if (phases.length) {
      var chosen = phases.filter(function (p) { return p.at <= fraction; });
      return (chosen.length ? chosen[chosen.length - 1] : phases[0]).panel;
    }
    var pivot = rot.pivot, panel = rot.panel, dir = rot.direction || {}, start = known(rot.start_deg), end = known(rot.end_deg);
    if (!pivot || !panel || start === null || end === null || dir.status !== "known" || (dir.value !== "cw" && dir.value !== "ccw")) return null;
    var theta = (dir.value === "cw" ? 1 : -1) * (end - start) * fraction * Math.PI / 180, c = Math.cos(theta), s = Math.sin(theta);
    var cx = pivot.uv[0], cy = pivot.uv[1];
    return Object.assign({}, panel, { uv: panel.uv.map(function (p) {
      return [cx + (p[0] - cx) * c - (p[1] - cy) * s, cy + (p[0] - cx) * s + (p[1] - cy) * c];
    }) });
  }

  // What a map's annotations amount to, three ways the plan keeps apart: the user's own completeness, whether
  // the geometry is fully described, and whether any replay signal exists for it (none yet: no decoder).
  function mapSummary(mf, seed) {
    var review = { draft: 0, needs_verification: 0, user_reviewed: 0 }, checklist = { not_started: 0, in_progress: 0, user_reviewed: 0 };
    (mf.features || []).forEach(function (f) { review[f.review || "draft"] = (review[f.review || "draft"] || 0) + 1; });
    (seed || []).forEach(function (c) { var e = (mf.checklist || {})[c.key] || {}; checklist[e.status || "not_started"]++; });
    var rep = validate(mf, seed || []), open = rep.warnings.filter(function (w) {
      return /unresolved|uncertain|motion_incomplete|zero_length|no_target/.test(w.code);
    }).length;
    return { annotation: { features: (mf.features || []).length, review: review, checklist: checklist },
             geometry: { errors: rep.errors.length, unresolved: open, ready: !rep.errors.length && !open },
             replay: { decoder: false, note: "authoring does not qualify replay signals; check the source-binding audit" } };
  }

  function makeBreakable(feature) {
    var out = clone(feature);
    out.capabilities = out.capabilities || [];
    if (out.capabilities.indexOf("breakable") < 0) out.capabilities.push("breakable");
    out.states = out.states || [];
    if (!out.states.some(function (s) { return s.name === "broken"; }))
      out.states.push({ name: "broken", blocks_movement: false, blocks_sight: false, terminal: true });
    out.transitions = out.transitions || [];
    if (!out.transitions.some(function (r) { return r.event === "destroy"; }))
      out.transitions.push({ id: "break", from: "*", event: "destroy", to: "broken" });
    return out;
  }

  // -- Drafts: autosaved snapshots in a key/value store (the page passes a localStorage wrapper; tests a fake).
  // A draft belongs to its source: the catalogue, map images and floor assets it was started from (their
  // digests) and the schema version. A save writes the whole new snapshot, reads it back, and only then
  // moves the active pointer, keeping the previous snapshot; a failed or interrupted save leaves the last good
  // one active, and a corrupt active snapshot falls back to the previous. A draft from another source is listed
  // for restore or download, never applied silently. Store errors (quota, permission) come back as
  // {ok: false}: the page shows "not saved" and offers the download.
  var DRAFT_PREFIX = "control-tagger-features-v1";

  function draftSourceKey(source) { return digest(source).slice(0, 12); }

  // {map: high-water} taking the larger number per map (either side may be absent): null when neither has any.
  function maxHigh(a, b) {
    if (!isObj(a) && !isObj(b)) return null;
    var out = {};
    [a, b].forEach(function (h) {
      if (!isObj(h)) return;
      Object.keys(h).forEach(function (m) {
        var n = h[m];
        if (typeof n === "number" && Math.floor(n) === n && n > 0) out[m] = Math.max(out[m] || 1, n);
      });
    });
    return out;
  }

  // Why a draft body's own feature models can't be restored by this page: a model that isn't an object or is of
  // another schema version, or an edit of a map whose catalogue entry is of another version (it would replace
  // annotations this page can't read).
  function draftModelProblems(body) {
    var out = [], maps = (isObj(body) && isObj(body.canonical) && isObj(body.canonical.maps)) ? body.canonical.maps : {};
    Object.keys((isObj(body) && isObj(body.features)) ? body.features : {}).sort().forEach(function (m) {
      var entry = body.features[m], why = isObj(entry) ? checkVersion(entry.mf) : "not a feature draft";
      if (why) out.push("the draft of " + m + ": " + why);
      var loaded = isObj(maps[m]) ? maps[m].map_features : undefined;
      if (loaded !== undefined && checkVersion(loaded) !== null)
        out.push("the draft edits " + m + ", whose map_features can't be read by this page: " + checkVersion(loaded));
    });
    return out;
  }

  // What differs between the source a draft was saved for and this page's source.
  function sourceDiffers(src, mine) {
    var differs = [];
    src = src || {}; mine = mine || {};
    if (src.catalogue_digest !== mine.catalogue_digest) differs.push("catalogue");
    if (src.schema_version !== mine.schema_version) differs.push("schema");
    ["image_digests", "floor_digests"].forEach(function (part) {
      var a = src[part] || {}, b = mine[part] || {};
      Object.keys(Object.assign({}, a, b)).sort().forEach(function (m) {
        if (a[m] !== b[m]) differs.push((part === "image_digests" ? "image of " : "floors of ") + m);
      });
    });
    return differs;
  }

  // A draft's whole catalogue: its canonical tags.json with each edited map's model in place.
  function draftCatalogue(body) {
    var out = clone(body.canonical);
    out.maps = out.maps || {};
    Object.keys(body.features || {}).forEach(function (m) {
      out.maps[m] = Object.assign({}, out.maps[m] || {}, { map_features: clone(body.features[m].mf) });
    });
    return out;
  }

  // The Download draft file: the draft body ({canonical, features, high}) with what it was saved for and a
  // checksum, so a restore can show what changed since and refuse a damaged file.
  var DRAFT_FORMAT = "control-tagger-draft";
  function draftFile(source, body) {
    var core = { canonical: body.canonical, features: body.features || {}, high: body.high || null };
    return Object.assign({ format: DRAFT_FORMAT, version: 1, provenance: source, checksum: digest(core) }, core);
  }

  // Reads a downloaded draft (or an older draft's snapshot body) for restore. Returns null when `text` isn't a
  // draft (a tags.json goes to importCatalogue). Transactional like importCatalogue: any problem restores
  // nothing. A draft may be incomplete: its models' structural errors are warnings, not refusals. A file from
  // before drafts carried a provenance ({canonical, features}) is read with that noted. Returns {draft: true,
  // ok, body, errors, warnings, affected (against `working`, the page's current catalogue), differs}.
  function importDraft(source, text, working, provenance) {
    var parsed;
    try { parsed = typeof text === "string" ? JSON.parse(text) : clone(text); }
    catch (e) { return null; }
    var envelope = isObj(parsed) && parsed.format === DRAFT_FORMAT;
    var bare = isObj(parsed) && !("maps" in parsed) && isObj(parsed.canonical) && isObj(parsed.features);
    if (!envelope && !bare) return null;
    var errors = [], warnings = [], differs = [];
    function fail(code, message) { errors.push({ map: null, where: "draft", code: code, message: message }); }
    var body = { canonical: parsed.canonical, features: parsed.features, high: parsed.high || null };
    if (envelope && parsed.version !== 1) fail("incompatible_draft", "draft file version " + pyRepr(parsed.version) + " is not 1");
    if (!isObj(body.canonical) || !isObj(body.canonical.maps)) fail("bad_shape", "the draft has no catalogue (canonical.maps)");
    if (!isObj(body.features) || !Object.keys(body.features).every(function (m) { return isObj(body.features[m]) && isObj(body.features[m].mf); }))
      fail("bad_shape", "the draft's feature models aren't {map: {mf}}");
    if (body.high !== null && !isObj(body.high)) fail("bad_shape", "the draft's id high-water marks aren't {map: number}");
    if (envelope && !errors.length) {
      var sum;
      try { sum = digest({ canonical: body.canonical, features: body.features, high: body.high }); } catch (e) { sum = null; }
      if (sum !== parsed.checksum) fail("corrupt", "the draft's checksum doesn't match its contents (damaged or edited)");
    }
    if (!errors.length) draftModelProblems(body).forEach(function (p) { fail("incompatible_version", p); });
    var prov = envelope ? parsed.provenance : provenance;
    if (isObj(prov)) differs = sourceDiffers(prov, source);
    else differs = ["no provenance recorded"];
    if (errors.length) return { draft: true, ok: false, body: null, errors: errors, warnings: [], affected: [], differs: differs };
    Object.keys(body.features).sort().forEach(function (m) {
      var rep = validate(body.features[m].mf, null, (body.canonical.maps[m] || {}).specials);
      rep.errors.concat(rep.warnings).forEach(function (w) { warnings.push(Object.assign({ map: m }, w)); });
    });
    return { draft: true, ok: true, body: clone(body), errors: [], warnings: warnings,
             affected: diffCatalogues(working, draftCatalogue(body)), differs: differs };
  }

  function Drafts(store, source) {
    this.store = store;
    this.source = source;
    this.key = draftSourceKey(source);
  }

  Drafts.prototype._k = function (sourceKey, part) { return DRAFT_PREFIX + ":" + sourceKey + ":" + part; };

  Drafts.prototype._get = function (k) {
    try { var v = this.store.getItem(k); return v === null || v === undefined ? null : JSON.parse(v); }
    catch (e) { return undefined; }           // unreadable: treated as corrupt by the caller
  };

  Drafts.prototype._readSnap = function (sourceKey, rev) {
    var s = this._get(this._k(sourceKey, "snap:" + rev));
    if (!s || typeof s !== "object" || s.revision !== rev || !s.body) return null;
    try { if (digest(s.body) !== s.checksum) return null; } catch (e) { return null; }
    return s;
  };

  Drafts.prototype.save = function (body) {
    var pointer = this._get(this._k(this.key, "active"));
    var rev = (pointer && typeof pointer.revision === "number" ? pointer.revision : 0) + 1;
    var snap = { provenance: this.source, revision: rev, checksum: digest(body), body: body };
    var stage = "snapshot";
    try {
      this.store.setItem(this._k(this.key, "snap:" + rev), JSON.stringify(snap));
      if (!this._readSnap(this.key, rev)) throw new Error("the snapshot did not read back intact");
      stage = "pointer";
      // the pointer also carries the id high-water marks (the larger of this body's and the last pointer's), so a
      // recovery to the previous snapshot never hands out an id the damaged newest one had already used
      this.store.setItem(this._k(this.key, "active"), JSON.stringify({ revision: rev, previous: pointer ? pointer.revision : null,
                                                                       high: maxHigh(pointer && pointer.high, body && body.high) }));
      stage = "cleanup";
      if (pointer && typeof pointer.previous === "number") this.store.removeItem(this._k(this.key, "snap:" + pointer.previous));
      stage = "index";
      var index = this._get(DRAFT_PREFIX + ":index") || {};
      index[this.key] = { source: this.source, revision: rev };
      this.store.setItem(DRAFT_PREFIX + ":index", JSON.stringify(index));
    } catch (e) {
      var advanced = stage === "cleanup" || stage === "index";
      if (!advanced) { try { this.store.removeItem(this._k(this.key, "snap:" + rev)); } catch (e2) { /* nothing to undo */ } }
      return { ok: advanced, revision: advanced ? rev : (pointer ? pointer.revision : null),
               error: (e && e.name ? e.name + ": " : "") + (e && e.message ? e.message : String(e)), stage: stage };
    }
    return { ok: true, revision: rev };
  };

  // {status: "ok" | "recovered" | "none" | "corrupt" | "incompatible", body, revision, problems}
  Drafts.prototype.load = function () {
    var pointer = this._get(this._k(this.key, "active"));
    if (pointer === null) return { status: "none", body: null, revision: null, problems: [] };
    if (!pointer || typeof pointer.revision !== "number") return { status: "corrupt", body: null, revision: null, problems: ["the active pointer is unreadable"] };
    var problems = [], tries = [[pointer.revision, "ok"], [pointer.previous, "recovered"]];
    for (var i = 0; i < tries.length; i++) {
      var rev = tries[i][0];
      if (typeof rev !== "number") continue;
      var s = this._readSnap(this.key, rev);
      if (!s) { problems.push("snapshot " + rev + " is missing or corrupt"); continue; }
      // the draft's own feature models must be readable; a catalogue entry of another schema is only carried
      // (read-only, kept byte for byte), unless the draft holds an edit of it
      var bad = draftModelProblems(s.body);
      if (bad.length) return { status: "incompatible", body: null, revision: rev, problems: bad };
      var body = s.body;
      if (isObj(pointer.high)) { body = clone(body); body.high = maxHigh(body.high, pointer.high); }
      return { status: tries[i][1], body: body, revision: rev, problems: problems };
    }
    return { status: "corrupt", body: null, revision: null, problems: problems };
  };

  // Drafts saved for other sources: {key, source, revision, differs: [what changed]}.
  Drafts.prototype.others = function () {
    var index = this._get(DRAFT_PREFIX + ":index") || {}, mine = this.source, out = [];
    Object.keys(index).sort().forEach(function (k) {
      if (k === this.key) return;
      var src = index[k].source || {};
      out.push({ key: k, source: src, revision: index[k].revision, differs: sourceDiffers(src, mine) });
    }, this);
    return out;
  };

  // Another source's draft, for an explicit restore (the page revalidates it against the current maps) or a
  // download. Never applied by itself.
  Drafts.prototype.readOther = function (key) {
    var pointer = this._get(this._k(key, "active"));
    if (!pointer || typeof pointer.revision !== "number") return null;
    return this._readSnap(key, pointer.revision) || (typeof pointer.previous === "number" ? this._readSnap(key, pointer.previous) : null);
  };

  Object.assign(Features, {
    Drafts: Drafts, draftSourceKey: draftSourceKey, DRAFT_PREFIX: DRAFT_PREFIX,
    DRAFT_FORMAT: DRAFT_FORMAT, draftFile: draftFile, importDraft: importDraft, draftCatalogue: draftCatalogue,
    draftModelProblems: draftModelProblems, sourceDiffers: sourceDiffers, maxHigh: maxHigh, raiseNextId: raiseNextId,
    raster: raster, composeFeatures: composeFeatures, geometryProblems: geometryProblems, walkableCells: walkableCells,
    resolvePlacement: resolvePlacement, previewPlacement: previewPlacement,
    stateOf: stateOf, makeBreakable: makeBreakable, CELL_UV: CELL_UV,
    rotationPose: rotationPose, mapSummary: mapSummary,
    slidingClosed: slidingClosed, slidingCenter: slidingCenter, slidingProblems: slidingProblems,
    slidingPose: slidingPose, slidingCoverage: slidingCoverage, slidingClosureAt: slidingClosureAt,
    slidingVerticalProblems: slidingVerticalProblems, slidingVerticalBounds: slidingVerticalBounds,
    slidingMovementCutoff: slidingMovementCutoff, slidingMovementBlocked: slidingMovementBlocked,
    importCatalogue: importCatalogue, diffCatalogues: diffCatalogues,
    exportCatalogue: exportCatalogue,
    SCHEMA_VERSION: SCHEMA_VERSION, UV_MAX: UV_MAX, emptyMf: emptyMf, checkVersion: checkVersion, validate: validate, nextNumber: nextNumber, allocate: allocate,
    find: find, create: create, addObject: addObject, setField: setField, rename: renameObject, link: link, unlink: unlink,
    references: references, referrers: referrers, remove: removeObject, duplicate: duplicate,
    history: history, historyPush: historyPush, undo: undo, redo: redo,
    canonicalJson: canonicalJson, sha256Hex: sha256Hex, digest: digest, runtimeProjection: runtimeProjection,
    runtimeDigest: runtimeDigest, tagCanonicalJson: tagCanonicalJson
  });

  // Areas paints the coarse walk grid. Floor selectors use indices for editing.
  // Stored overrides use the world-height bounds from the paint.
  var AREA_REGIONS = ["A", "B", "C", "Mid", "Attacker Side", "Defender Side"];

  function areaDecode(runs, size) {
    var out = new Array(size), cursor = 0;
    runs.forEach(function (run) {
      out.fill(run[0], cursor, cursor + run[1]);
      cursor += run[1];
    });
    return out;
  }

  function areaEncode(cells) {
    var out = [];
    cells.forEach(function (id) {
      var last = out[out.length - 1];
      if (last && last[0] === id) last[1]++;
      else out.push([id, 1]);
    });
    return out;
  }

  function areaWalkHash(walk) {
    var text = JSON.stringify(areaEncode(walk)), hash = 2166136261;
    for (var i = 0; i < text.length; i++) hash = Math.imul(hash ^ text.charCodeAt(i), 16777619);
    return "fnv1a:" + (hash >>> 0).toString(16);
  }

  function areaBandOrder(a, b) { return a[0] - b[0] || a[1] - b[1] || (a[2] || 0) - (b[2] || 0); }

  function areaRoots(names) {
    var byId = new Map(names.map(function (row) { return [row.id, row]; })), roots = new Map();
    for (var row of names) {
      var root = row, depth = 1;
      while (root.parent !== null) {
        root = byId.get(root.parent);
        if (!root || ++depth > 3) return null;     // missing parent, cycle, or a fourth level
      }
      roots.set(row.id, root);
    }
    return roots;
  }

  function areaLinksValid(names) {
    var byId = new Map();
    for (var row of names) {
      if (!Number.isInteger(row.id) || row.id < 1 || byId.has(row.id)) return false;
      if (row.parent !== null && !Number.isInteger(row.parent)) return false;
      if (Object.prototype.hasOwnProperty.call(row, "also_parents")) {
        var also = row.also_parents;
        if (row.parent === null || !Array.isArray(also) || !also.length ||
            also.some(function (id) { return !Number.isInteger(id) || id < 1 || id === row.id || id === row.parent; }) ||
            new Set(also).size !== also.length) return false;
      }
      byId.set(row.id, row);
    }
    function visit(id, path) {
      if (!byId.has(id) || path.indexOf(id) !== -1 || path.length >= 3) return false;
      var row = byId.get(id), parents = row.parent === null ? [] : [row.parent];
      return parents.concat(row.also_parents || []).every(function (parent) {
        return visit(parent, path.concat(id));
      });
    }
    return names.every(function (row) { return visit(row.id, []); });
  }

  function AreasModel(data) {
    var source = data.existing || data.draft, size = data.grid * data.grid;
    var draftRegions = new Map(data.draft.names.map(function (row) { return [row.id, row.super]; }));
    this.map = data.map;
    this.grid = data.grid;
    this.walk = areaDecode(data.walk, size);
    this.cells = areaDecode(source.cells, size);
    this.names = clone(source.names).sort(function (a, b) { return a.id - b.id; });
    this.bands = clone(source.bands || {});
    this.floors = clone(data.floors || {});
    Object.values(this.bands).forEach(function (bands) { bands.sort(areaBandOrder); });
    this._draftRegions = areaDecode(data.draft.cells, size).map(function (id) { return draftRegions.get(id); });
    this._nextId = this.names.length ? this.names[this.names.length - 1].id + 1 : 1;
    this.hand = new Set();
    if (data.existing) {
      var draftCells = areaDecode(data.draft.cells, size);
      var draftNames = new Map(data.draft.names.map(function (row) { return [row.id, row.name]; }));
      var savedNames = new Map(this.names.map(function (row) { return [row.id, row.name]; }));
      this.cells.forEach(function (id, cell) {
        if (this.walk[cell] && savedNames.get(id) !== draftNames.get(draftCells[cell])) this.hand.add(cell);
      }, this);
    }
    this.queue = [];
    this._undoStack = [];
    this.autoSupers();
  }

  AreasModel.prototype.checkpoint = function () {
    this._undoStack.push(clone({cells: this.cells, bands: this.bands, names: this.names,
                               _nextId: this._nextId, hand: Array.from(this.hand), queue: this.queue}));
    if (this._undoStack.length > 50) this._undoStack.shift();
  };

  AreasModel.prototype.undo = function () {
    var saved = this._undoStack.pop();
    if (!saved) return false;
    this.cells = saved.cells;
    this.bands = saved.bands;
    this.names = saved.names;
    this._nextId = saved._nextId;
    this.hand = new Set(saved.hand);
    this.queue = saved.queue;
    return true;
  };

  AreasModel.prototype.pasteNames = function (text) {
    var seen = new Set(), matched = [], queued = [], matchedIds = new Set();
    var names = clone(this.names), queue = this.queue.slice();
    var queuedKeys = new Set(queue.map(function (name) { return name.toLowerCase(); }));
    text.split(/\r?\n/).forEach(function (line) {
      var name = line.trim(), key = name.toLowerCase();
      if (!name || seen.has(key)) return;
      seen.add(key);
      var rows = names.filter(function (row) { return row.name.toLowerCase() === key; });
      if (rows.length) {
        // Leave an ambiguous legacy spelling alone rather than choose an id or create a collision.
        if (rows.length !== 1) return;
        rows[0].name = name;
        matchedIds.add(rows[0].id);
        matched.push(name);
      } else if (!queuedKeys.has(key)) {
        queue.push(name);
        queuedKeys.add(key);
        queued.push(name);
      }
    });
    this.checkpoint();
    this.names = names;
    this.queue = queue;
    this._reconcileQueue();
    return {matched: matched, queued: queued, unlisted: names.filter(function (row) {
      return !matchedIds.has(row.id);
    }).map(function (row) { return row.name; })};
  };

  AreasModel.prototype.unplaced = function () { return this.queue.slice(); };

  AreasModel.prototype._reconcileQueue = function () {
    var placed = new Set(this.names.map(function (row) { return row.name.trim().toLowerCase(); }));
    this.queue = this.queue.filter(function (name) {
      return typeof name !== "string" || !placed.has(name.trim().toLowerCase());
    });
  };

  AreasModel.prototype.draftState = function () {
    return clone({v: 1, map: this.map, grid: this.grid, walk_hash: areaWalkHash(this.walk),
                  names: this.names, cells: areaEncode(this.cells), bands: this.bands,
                  hand: Array.from(this.hand), queue: this.queue, next_id: this._nextId});
  };

  AreasModel.prototype.restoreDraft = function (obj) {
    function object(value) { return value !== null && typeof value === "object" && !Array.isArray(value); }
    function text(value) { return typeof value === "string" && value.trim().length > 0; }
    function key(value) { return value.trim().toLowerCase(); }
    if (!object(obj) || obj.v !== 1 || obj.map !== this.map || obj.grid !== this.grid ||
        obj.walk_hash !== areaWalkHash(this.walk)) return false;
    // Validation and normalization touch only copies. A refused stored draft remains available.
    var saved = clone(obj), names = saved.names, labels = new Set(), nameKeys = new Set(), ids = new Set([0]);
    if (!Array.isArray(names)) return false;
    for (var row of names) {
      if (!object(row) || !Number.isSafeInteger(row.id) || row.id < 1 || ids.has(row.id) ||
          !text(row.name) || labels.has(row.name) || !text(row.super) ||
          (row.super_source !== "auto" && row.super_source !== "set")) return false;
      ids.add(row.id);
      labels.add(row.name);
      nameKeys.add(key(row.name));
    }
    if (!areaLinksValid(names)) return false;
    var roots = areaRoots(names);
    if (names.some(function (row) { return row.super !== roots.get(row.id).super; })) return false;
    var size = this.grid * this.grid, count = 0;
    if (!Array.isArray(saved.cells)) return false;
    for (var run of saved.cells) {
      if (!Array.isArray(run) || run.length !== 2 || !ids.has(run[0]) ||
          !Number.isSafeInteger(run[1]) || run[1] <= 0) return false;
      count += run[1];
      if (count > size) return false;
    }
    if (count !== size) return false;
    var cells = areaDecode(saved.cells, size), bands = saved.bands;
    if (!object(bands)) return false;
    for (var cellKey of Object.keys(bands)) {
      var cell = Number(cellKey), at = bands[cellKey];
      if (!/^(0|[1-9][0-9]*)$/.test(cellKey) || !Number.isSafeInteger(cell) || cell >= size ||
          String(cell) !== cellKey || !Array.isArray(at) || !at.length) return false;
      for (var band of at) {
        if (!Array.isArray(band) || band.length !== 3 || !band.every(Number.isSafeInteger) ||
            band[0] > band[1] || !ids.has(band[2])) return false;
      }
      for (var i = 0; i < at.length; i++) {
        for (var j = i + 1; j < at.length; j++) {
          if (at[i][2] !== at[j][2] && Math.max(at[i][0], at[j][0]) <= Math.min(at[i][1], at[j][1])) return false;
        }
      }
      at.sort(areaBandOrder);
      if (at[0][2] !== cells[cell]) return false;
    }
    if (!Array.isArray(saved.hand) || new Set(saved.hand).size !== saved.hand.length ||
        saved.hand.some(function (cell) {
          return !Number.isInteger(cell) || cell < 0 || cell >= size || !this.walk[cell];
        }, this)) return false;
    if (!Array.isArray(saved.queue)) return false;
    var queued = new Set();
    for (var name of saved.queue) {
      if (!text(name) || nameKeys.has(key(name)) || queued.has(key(name))) return false;
      queued.add(key(name));
    }
    if (!Number.isSafeInteger(saved.next_id) || saved.next_id < 1 ||
        names.some(function (row) { return row.id >= saved.next_id; })) return false;
    this.checkpoint();
    this.names = names.sort(function (a, b) { return a.id - b.id; });
    this.cells = cells;
    this.bands = bands;
    this.hand = new Set(saved.hand);
    this.queue = saved.queue;
    this._nextId = saved.next_id;
    return true;
  };

  AreasModel.prototype._row = function (id) {
    return this.names.find(function (row) { return row.id === id; });
  };

  AreasModel.prototype.floorBands = function (cell) {
    var bands = this.bands[cell];
    return bands ? bands.map(function (row) { return row.slice(0, 2); }) : this.floors[cell] || [];
  };

  function areaFloorIndex(ranges, band) {
    if (Array.isArray(band)) return ranges.findIndex(function (range) { return range[0] === band[0] && range[1] === band[1]; });
    return Number.isInteger(band) && band >= 0 && band < Math.max(1, ranges.length) ? band : -1;
  }

  AreasModel.prototype.nameAt = function (cell, band) {
    if (!this.walk[cell]) return null;
    if (band == null) return this.cells[cell];
    var index = areaFloorIndex(this.floorBands(cell), band);
    if (index < 0) return null;
    return this.bands[cell] ? this.bands[cell][index][2] : this.cells[cell];
  };

  AreasModel.prototype._saveBands = function (cell, bands) {
    // Validate a proposed cell before publishing any of it. Same-name overlaps are legal.
    bands = bands.slice().sort(areaBandOrder);
    for (var i = 0; i < bands.length; i++) {
      for (var j = i + 1; j < bands.length; j++) {
        if (bands[i][2] !== bands[j][2] &&
            Math.max(bands[i][0], bands[j][0]) <= Math.min(bands[i][1], bands[j][1])) return false;
      }
    }
    var ground = bands[0][2];
    this.cells[cell] = ground;
    if (bands.some(function (band) { return band[2] !== ground; })) this.bands[cell] = bands;
    else delete this.bands[cell];
    return true;
  };

  AreasModel.prototype.paint = function (cells, nameId, band) {
    if (nameId !== 0 && !this._row(nameId)) return 0;
    var changed = 0;
    for (var cell of cells) {
      if (!this.walk[cell]) continue;
      var ranges = this.floorBands(cell), index = band == null ? 0 : areaFloorIndex(ranges, band);
      if (index < 0) continue;
      var ground = this.cells[cell], bands = this.bands[cell];
      if (band == null || !ranges.length) {
        this.hand.add(cell);
        if (ground === nameId && !bands) continue;
        this.cells[cell] = nameId;
        delete this.bands[cell];
      } else {
        bands = bands ? bands.map(function (row) { return row.slice(); }) :
          ranges.map(function (range) { return [range[0], range[1], ground]; });
        if (bands[index][2] === nameId) { this.hand.add(cell); continue; }
        bands[index][2] = nameId;
        if (!this._saveBands(cell, bands)) continue;
        this.hand.add(cell);
      }
      changed++;
    }
    return changed;
  };

  AreasModel.prototype.erase = function (cells, band) { return this.paint(cells, 0, band); };

  AreasModel.prototype.fill = function (cell, nameId, band) {
    var from = this.nameAt(cell, band), grid = this.grid;
    if (from === null || (nameId !== 0 && !this._row(nameId))) return 0;
    var queue = [cell], seen = new Set(queue);
    for (var head = 0; head < queue.length; head++) {
      var here = queue[head], x = here % grid, y = Math.floor(here / grid);
      for (var yy = Math.max(0, y - 1); yy < Math.min(grid, y + 2); yy++) {
        for (var xx = Math.max(0, x - 1); xx < Math.min(grid, x + 2); xx++) {
          var next = yy * grid + xx;
          if (!seen.has(next) && this.walk[y * grid + xx] && this.walk[yy * grid + x] &&
              this.nameAt(next, band) === from) {
            seen.add(next);
            queue.push(next);
          }
        }
      }
    }
    return this.paint(queue, nameId, band);
  };

  AreasModel.prototype._multiFloor = function (cell) {
    return (this.bands[cell] || []).length > 1 || (this.floors[cell] || []).length > 1;
  };

  AreasModel.prototype._walkNeighbours = function (cell) {
    var grid = this.grid, x = cell % grid, y = Math.floor(cell / grid), out = [];
    for (var yy = Math.max(0, y - 1); yy < Math.min(grid, y + 2); yy++) {
      for (var xx = Math.max(0, x - 1); xx < Math.min(grid, x + 2); xx++) {
        var next = yy * grid + xx;
        if (next !== cell && this.walk[next] && this.walk[y * grid + xx] && this.walk[yy * grid + x]) out.push(next);
      }
    }
    return out;
  };

  // Sorted seeds make the first visit at each BFS depth choose the lowest name id.
  AreasModel.prototype._walkFlood = function (sources, allowed) {
    var distances = new Array(this.cells.length).fill(Infinity), owners = new Array(this.cells.length).fill(0);
    var queue = [];
    sources.slice().sort(function (a, b) { return a.id - b.id || a.cell - b.cell; }).forEach(function (source) {
      if (allowed.has(source.cell) && this.walk[source.cell] && distances[source.cell] === Infinity) {
        distances[source.cell] = 0;
        owners[source.cell] = source.id;
        queue.push(source.cell);
      }
    }, this);
    for (var head = 0; head < queue.length; head++) {
      var here = queue[head];
      for (var next of this._walkNeighbours(here)) {
        if (!allowed.has(next) || distances[next] !== Infinity) continue;
        distances[next] = distances[here] + 1;
        owners[next] = owners[here];
        queue.push(next);
      }
    }
    return {distances: distances, owners: owners};
  };

  AreasModel.prototype._walkDistances = function (sources, allowed) {
    return this._walkFlood(Array.from(sources, function (cell) { return {cell: cell, id: 0}; }), allowed).distances;
  };

  AreasModel.prototype.place = function (cell, name, parentId) {
    if (!this.walk[cell]) return {error: "Choose a walkable cell"};
    if (this.hand.has(cell)) return {error: "This cell is hand-painted"};
    if (this._multiFloor(cell)) return {error: "Use the brush and floor picker for multiple floors"};
    if (!this._availableName(name)) return {error: "Choose an unused name"};
    var id = this._nextId, names = this.names.concat({
      id: id, name: name.trim(), parent: parentId == null ? null : parentId, super: "Mid", super_source: "auto"
    });
    if (!areaLinksValid(names)) return {error: "Invalid parent"};
    var from = this.cells[cell], allowed = new Set(), sumX = 0, sumY = 0, grid = this.grid;
    this.cells.forEach(function (old, index) {
      if (!this.walk[index] || old !== from) return;
      if (!from && (this.hand.has(index) || this._multiFloor(index))) return;
      allowed.add(index);
      sumX += index % grid;
      sumY += Math.floor(index / grid);
    }, this);
    var clicked = this._walkDistances([cell], allowed), centred = null;
    if (from && allowed.size > 1) {
      var centre, best = Infinity, count = allowed.size;
      for (var candidate of allowed) {
        if (candidate === cell) continue;
        var dx = (candidate % grid) * count - sumX, dy = Math.floor(candidate / grid) * count - sumY;
        var score = dx * dx + dy * dy;
        if (score < best) { centre = candidate; best = score; }
      }
      centred = this._walkDistances([centre], allowed);
    }
    var placed = [];
    for (var target of allowed) {
      if (this.hand.has(target) || this._multiFloor(target) || clicked[target] === Infinity) continue;
      if (target === cell || !centred || clicked[target] < centred[target]) placed.push(target);
    }
    this.checkpoint();
    this.names = names;
    this._nextId++;
    placed.forEach(function (target) { this.cells[target] = id; delete this.bands[target]; }, this);
    this._reconcileQueue();
    this.autoSupers();
    return {id: id, count: placed.length};
  };

  AreasModel.prototype._nearestRemaining = function (nameId) {
    var sources = [], allowed = new Set();
    this.cells.forEach(function (id, cell) {
      if (!this.walk[cell]) return;
      allowed.add(cell);
      var ids = [id].concat((this.bands[cell] || []).map(function (band) { return band[2]; }));
      ids.forEach(function (other) { if (other && other !== nameId) sources.push({cell: cell, id: other}); });
    }, this);
    return this._walkFlood(sources, allowed).owners;
  };

  // Change only entries being vacated; this path deliberately preserves hand protection.
  AreasModel.prototype._vacate = function (cells, nameId, band, owners) {
    var changed = 0;
    for (var cell of new Set(cells)) {
      if (!this.walk[cell]) continue;
      var bands = this.bands[cell], replacement = owners[cell];
      if (band == null) {
        if (this.cells[cell] !== nameId && !(bands || []).some(function (row) { return row[2] === nameId; })) continue;
        if (bands) {
          if (!this._saveBands(cell, bands.map(function (row) {
            return [row[0], row[1], row[2] === nameId ? replacement : row[2]];
          }))) continue;
        } else this.cells[cell] = replacement;
      } else {
        if (this.nameAt(cell, band) !== nameId) continue;
        var ranges = this.floorBands(cell), index = areaFloorIndex(ranges, band);
        if (!ranges.length) this.cells[cell] = replacement;
        else {
          bands = bands ? bands.map(function (row) { return row.slice(); }) :
            ranges.map(function (range) { return [range[0], range[1], this.cells[cell]]; }, this);
          bands[index][2] = replacement;
          if (!this._saveBands(cell, bands)) continue;
        }
      }
      changed++;
    }
    return changed;
  };

  AreasModel.prototype.shrink = function (cells, nameId, band) {
    if (!this._row(nameId)) return 0;
    var count = this._vacate(cells, nameId, band, this._nearestRemaining(nameId));
    this.autoSupers();
    return count;
  };

  AreasModel.prototype.deleteName = function (id) {
    if (!this._row(id)) return false;
    var names = this.names.filter(function (row) { return row.id !== id; }).map(function (row) {
      var edited = Object.assign({}, row), also = (row.also_parents || []).filter(function (parent) { return parent !== id; });
      if (row.parent === id) {
        edited.parent = also.length ? also.shift() : null;
        if (edited.parent === null) edited.super_source = "auto";
      }
      if (also.length) edited.also_parents = also;
      else delete edited.also_parents;
      return edited;
    });
    if (!areaLinksValid(names)) return false;
    var owners = this._nearestRemaining(id);
    this.checkpoint();
    this.names = names;
    // Deletion must remove wall references too; shrink still visits only walkable cells.
    this.cells.forEach(function (name, cell) {
      if (this.walk[cell]) return;
      var bands = this.bands[cell];
      if (bands && bands.some(function (row) { return row[2] === id; })) {
        this._saveBands(cell, bands.map(function (row) {
          return [row[0], row[1], row[2] === id ? 0 : row[2]];
        }));
      } else if (name === id) this.cells[cell] = 0;
    }, this);
    this._vacate(this.cells.map(function (_, cell) { return cell; }), id, null, owners);
    this.autoSupers();
    return true;
  };

  AreasModel.prototype._availableName = function (name, id) {
    return typeof name === "string" && name.trim() && !this.names.some(function (row) {
      return row.id !== id && row.name === name.trim();
    });
  };

  AreasModel.prototype.addName = function (name, parentId) {
    if (!this._availableName(name)) return null;
    var id = this._nextId;
    var names = this.names.concat({
      id: id, name: name.trim(), parent: parentId == null ? null : parentId, super: "Mid", super_source: "auto"
    });
    if (!areaLinksValid(names)) return null;
    this.checkpoint();
    this.names = names;
    this._nextId++;
    this._reconcileQueue();
    this.autoSupers();
    return id;
  };

  AreasModel.prototype.rename = function (id, name) {
    var row = this._row(id);
    if (!row || !this._availableName(name, id)) return false;
    this.checkpoint();
    row.name = name.trim();
    this._reconcileQueue();
    this.autoSupers();
    return true;
  };

  AreasModel.prototype.setParent = function (id, parentId) {
    if (!this._row(id)) return false;
    var parent = parentId == null ? null : parentId;
    var names = this.names.map(function (row) {
      if (row.id !== id) return row;
      var source = row.parent !== null && parent === null ? "auto" : row.super_source;
      var edited = Object.assign({}, row, {parent: parent, super_source: source});
      if (edited.also_parents) {
        var also = edited.also_parents.filter(function (other) { return other !== parent; });
        if (parent === null || !also.length) delete edited.also_parents;
        else edited.also_parents = also;
      }
      return edited;
    });
    if (!areaLinksValid(names)) return false;
    this.checkpoint();
    this.names = names;
    this.autoSupers();
    return true;
  };

  AreasModel.prototype.setAlsoParents = function (id, ids) {
    if (!this._row(id) || !Array.isArray(ids)) return false;
    var names = this.names.map(function (row) {
      if (row.id !== id) return row;
      var edited = Object.assign({}, row);
      if (ids.length) edited.also_parents = ids.slice().sort(function (a, b) { return a - b; });
      else delete edited.also_parents;
      return edited;
    });
    if (!areaLinksValid(names)) return false;
    this.checkpoint();
    this.names = names;
    this.autoSupers();
    return true;
  };

  AreasModel.prototype.merge = function (fromId, intoId) {
    var from = this._row(fromId), into = this._row(intoId);
    if (!from || !into || from === into) return false;
    var ancestor = into;
    while (ancestor && ancestor !== from) ancestor = this._row(ancestor.parent);
    var names = this.names.filter(function (row) { return row.id !== fromId; }).map(function (row) {
      var edited = Object.assign({}, row);
      if (ancestor && row.id === intoId) edited.parent = from.parent;
      else if (row.parent === fromId) edited.parent = intoId;
      if (row.also_parents) {
        var also = Array.from(new Set(row.also_parents.map(function (id) { return id === fromId ? intoId : id; })))
          .filter(function (id) { return id !== edited.id && id !== edited.parent; });
        if (also.length) edited.also_parents = also.sort(function (a, b) { return a - b; });
        else delete edited.also_parents;
      }
      return edited;
    });
    if (!areaLinksValid(names)) return false;
    this.checkpoint();
    this.names = names;
    this.cells = this.cells.map(function (id) { return id === fromId ? intoId : id; });
    Object.keys(this.bands).forEach(function (cell) {
      this._saveBands(cell, this.bands[cell].map(function (band) {
        return [band[0], band[1], band[2] === fromId ? intoId : band[2]];
      }));
    }, this);
    this.autoSupers();
    return true;
  };

  AreasModel.prototype.autoSupers = function () {
    var roots = areaRoots(this.names), votes = new Map();
    this.cells.forEach(function (id, cell) {
      var region = this._draftRegions[cell];
      if (!region) return;
      var covered = new Set();
      if (id) covered.add(roots.get(id).id);
      (this.bands[cell] || []).forEach(function (band) {
        if (band[2]) covered.add(roots.get(band[2]).id);
      });
      covered.forEach(function (root) {
        if (!votes.has(root)) votes.set(root, new Map());
        var count = votes.get(root);
        count.set(region, (count.get(region) || 0) + 1);
      });
    }, this);
    this.names.forEach(function (row) {
      if (row.parent !== null || row.super_source !== "auto") return;
      var count = votes.get(row.id);
      if (AREA_REGIONS.indexOf(row.name) !== -1) row.super = row.name;
      else if (count) {
        row.super = Array.from(count.keys()).sort().sort(function (a, b) { return count.get(b) - count.get(a); })[0];
      }
    });
    this.names.forEach(function (row) {
      var root = roots.get(row.id);
      row.super = root.super;
      row.super_source = root.super_source;
    });
    return this.names;
  };

  AreasModel.prototype.setSuper = function (id, region) {
    var root = areaRoots(this.names).get(id);
    if (!root || AREA_REGIONS.indexOf(region) === -1) return false;
    this.checkpoint();
    root.super = region;
    root.super_source = "set";
    this.autoSupers();
    return true;
  };

  AreasModel.prototype.confirmSuper = function (id) {
    var root = areaRoots(this.names).get(id);
    if (!root) return false;
    this.checkpoint();
    this.autoSupers();
    root.super_source = "set";
    this.autoSupers();
    return true;
  };

  AreasModel.prototype.stillAuto = function () {
    return this.names.filter(function (row) { return row.super_source === "auto"; }).length;
  };

  AreasModel.prototype._pinPath = function (pin) {
    if (pin.map !== this.map || !Number.isFinite(pin.u) || !Number.isFinite(pin.v)) return [];
    var grid = this.grid;
    function axis(uv) { return Math.min(grid - 1, Math.max(0, Math.trunc(uv / 10000 * grid))); }
    var cell = axis(pin.v) * grid + axis(pin.u), id = this.cells[cell], bands = this.bands[cell];
    if (bands) {
      var matched = Number.isFinite(pin.z) && bands.find(function (band) { return band[0] <= pin.z && pin.z <= band[1]; });
      if (matched) id = matched[2];
      else if (bands.some(function (band) { return band[2] !== id; })) return [];
    }
    var path = [];
    for (var row = this._row(id); row; row = this._row(row.parent)) path.push(row.name);
    path.reverse();
    var pending = [id], seen = new Set(), also = [];
    while (pending.length) {
      var current = pending.pop(), row = this._row(current);
      if (!row || seen.has(current)) continue;
      seen.add(current);
      if (path.indexOf(row.name) === -1) also.push(row.name);
      if (row.parent !== null) pending.push(row.parent);
      pending.push.apply(pending, row.also_parents || []);
    }
    return path.concat(also.sort());
  };

  AreasModel.prototype.pinStatus = function (pins) {
    return pins.map(function (pin) {
      return Object.assign({}, pin, {ok: this._pinPath(pin).indexOf(pin.area) !== -1});
    }, this);
  };

  AreasModel.prototype.fixtureFromPins = function (pins) {
    return this.pinStatus(pins).filter(function (pin) { return pin.ok; }).map(function (pin) {
      return {map: pin.map, u: pin.u, v: pin.v, z: Number.isFinite(pin.z) ? pin.z : null, area: pin.area};
    });
  };

  AreasModel.prototype.exportText = function () {
    var names = this.autoSupers().map(function (row) {
      var name = {id: row.id, name: row.name, parent: row.parent};
      if (row.also_parents && row.also_parents.length) {
        name.also_parents = row.also_parents.slice().sort(function (a, b) { return a - b; });
      }
      name.super = row.super;
      name.super_source = row.super_source;
      return name;
    });
    return JSON.stringify({version: 1, map: this.map, reviewed: true, names: names,
                           cells: areaEncode(this.cells), bands: this.bands}, null, 1) + "\n";
  };

  // Coordinates are [image point, map point] pairs. The matrix maps image coordinates to map coordinates.
  function solveAreaAlign(pairs) {
    function point(p) { return Array.isArray(p) && p.length === 2 && p.every(Number.isFinite); }
    if (!Array.isArray(pairs) || (pairs.length !== 2 && pairs.length !== 3) ||
        !pairs.every(function (pair) { return Array.isArray(pair) && pair.length === 2 && pair.every(point); })) return null;
    var x0 = pairs[0][0][0], y0 = pairs[0][0][1], u0 = pairs[0][1][0], v0 = pairs[0][1][1];
    var x = pairs[1][0][0] - x0, y = pairs[1][0][1] - y0;
    var u = pairs[1][1][0] - u0, v = pairs[1][1][1] - v0;
    var a, b, c, d;
    if (pairs.length === 2) {
      var length2 = x * x + y * y;
      if (length2 === 0 || (u === 0 && v === 0)) return null;
      a = (u * x + v * y) / length2;
      c = (v * x - u * y) / length2;
      b = -c;
      d = a;
    } else {
      var xx = pairs[2][0][0] - x0, yy = pairs[2][0][1] - y0;
      var uu = pairs[2][1][0] - u0, vv = pairs[2][1][1] - v0;
      var det = x * yy - xx * y;
      if (det === 0 || u * vv - uu * v === 0) return null;
      a = (u * yy - uu * y) / det;
      b = (x * uu - xx * u) / det;
      c = (v * yy - vv * y) / det;
      d = (x * vv - xx * v) / det;
    }
    return [[a, b, u0 - a * x0 - b * y0], [c, d, v0 - c * x0 - d * y0]];
  }

  var Areas = {
    fromData: function (mapData) { return new AreasModel(mapData.areas || mapData); },
    solveAlign: solveAreaAlign, REGIONS: AREA_REGIONS.slice()
  };

  var api = {
    rotatePoint: rotatePoint, unrotatePoint: unrotatePoint, pointerToMap: pointerToMap,
    Areas: Areas,
    Features: Features,
    PX: PX, P: P, BAR: BAR, PAINTS: PAINTS, HEIGHT_PAINTS: HEIGHT_PAINTS,
    paintHeightCells: paintHeightCells, heightPaintExport: heightPaintExport,
    TAG_KINDS: TAG_KINDS, rleDecode: rleDecode, unpackPaint: unpackPaint,
    packPaint: packPaint, compose: compose, linePixels: linePixels, riskOne: riskOne, exportTags: exportTags,
    editsFrom: editsFrom, base64Bytes: base64Bytes, roundHalfEven: roundHalfEven,
    CHOKE_GRID: G, selectAt: selectAt, rename: rename, setSite: setSite, remove: remove, move: move, add: add, exportAsset: exportAsset,
    assetText: assetText
  };
  global.TaggerCore = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
