// Map control value page: draws the 128 x 128 cells on a canvas over the minimap. No library.
// Cells, Areas and Contested views, a side selector and a window slider; each change fetches one cells.json.

var GRID = 128;
var FULL = 15;                       // points at which a colour is at full strength

// Strength (0..1) of a value's colour: linear in |value|, full at FULL points.
function strength(value) {
  if (value === null || value === undefined || isNaN(value)) return 0;
  return Math.min(Math.abs(value) / FULL, 1);
}

// "+8.0" / "-3.2": an explicit sign, never colour alone.
function signed(value) {
  if (value === null || value === undefined || isNaN(value)) return "-";
  return (value >= 0 ? "+" : "-") + Math.abs(value).toFixed(1);
}

// A point in the drawn (rotated) canvas -> the cell index of the unrotated map, or -1 when outside.
function cellAt(px, py, size, turns) {
  var c = size / 2, a = -turns * Math.PI / 2;
  var dx = px - c, dy = py - c;
  var x = c + dx * Math.cos(a) - dy * Math.sin(a);
  var y = c + dx * Math.sin(a) + dy * Math.cos(a);
  var cx = Math.floor(x / size * GRID), cy = Math.floor(y / size * GRID);
  if (cx < 0 || cy < 0 || cx >= GRID || cy >= GRID) return -1;
  return cy * GRID + cx;
}

var NO_DATA = "data doesn't support this yet";

// The hover text for walk index i under the shown view, or null for no tip. `data` is one cells.json and `byName`
// its table rows by area name. Cells: the cell's own figures. Areas: the hovered area's own figures (the same rows
// the table shows), and no tip outside any area. Contested: the cell's contested share as a percentage.
function tipText(view, i, data, byName) {
  var name = data.area[i] >= 0 ? data.areas[data.area[i]] : null;
  if (view === "areas") {
    if (!name) return null;
    var row = byName[name];
    if (!row || row.label_key === "no_data") return name + ": " + NO_DATA;
    var text = name + ": " + row.value + " pts, interval " + row.interval + ", " + row.n;
    return row.label_key === "value" ? text : text + ", " + row.label;
  }
  if (view === "contested") {
    return Math.round((data.contested[i] || 0) * 100) + "% of windows contested";
  }
  var cell = data.label[i] === 0 ? NO_DATA
    : signed(data.value[i]) + " pts, interval " + signed(data.lo[i]) + " to " + signed(data.hi[i]) +
      ", n=" + data.n_held[i] + " held, n=" + data.n_other[i] + " other";
  return (name ? name + ": " : "") + cell;
}

// The map check line for one side's note ("" when that side has none).
function mapCheckText(note) {
  return note ? "Map check: " + note + ". Nothing is hidden." : "";
}

// Fill the map check element for the side now shown, hiding it when the side has no note.
function applyMapCheck(el, note) {
  if (!el) return;
  var text = mapCheckText(note);
  el.textContent = text;
  el.hidden = !text;
}

var SOFT = 5;                        // points from which an unproven value still gets a light tint

// One cell's paint from a value and a label code (0 no data, 1 no gain, 2 unclear, 3 value). A proven value is
// coloured by its size; an unproven one of SOFT points or more gets one light tint, weaker than any proven colour.
function paint(label, value, colours) {
  var known = value !== null && value !== undefined && !isNaN(value);
  if (label === 3 && known) {
    return { fill: value >= 0 ? colours.good : colours.bad, alpha: 0.45 + 0.45 * strength(value) };
  }
  if ((label === 1 || label === 2) && known && Math.abs(value) >= SOFT) {
    return { fill: value >= 0 ? colours.good : colours.bad, alpha: 0.25 };
  }
  if (label === 2) return { fill: colours.grey, alpha: 0.5 };
  if (label === 1) return { fill: colours.grey, alpha: 0.12 };
  return { fill: colours.hatch, alpha: 0.7 };
}

if (typeof module !== "undefined") {
  module.exports = { strength: strength, signed: signed, cellAt: cellAt, tipText: tipText, paint: paint,
                     mapCheckText: mapCheckText, applyMapCheck: applyMapCheck };
}

if (typeof document !== "undefined" && document.getElementById("cv-canvas")) (function () {
  var canvas = document.getElementById("cv-canvas");
  var tip = document.getElementById("cv-tip");
  var slider = document.getElementById("cv-window");
  var windowLabel = document.getElementById("cv-window-label");
  var ctx = canvas.getContext("2d");
  var S = canvas.width;
  var turns = parseInt(canvas.dataset.turns, 10) || 0;
  var windows = JSON.parse(canvas.dataset.windows);
  var labels = JSON.parse(canvas.dataset.labels);
  var cellsUrl = canvas.dataset.cellsUrl;
  var state = { side: canvas.dataset.side, view: canvas.dataset.view, window: canvas.dataset.window };
  var data = null, index = {}, byName = {}, image = null, ticket = 0;

  function css(name, fallback) {
    var v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || fallback;
  }

  function hatch() {
    var p = document.createElement("canvas");
    p.width = p.height = 6;
    var g = p.getContext("2d");
    g.strokeStyle = css("--ink-muted", "#888");
    g.lineWidth = 1;
    g.beginPath(); g.moveTo(0, 6); g.lineTo(6, 0); g.stroke();
    return ctx.createPattern(p, "repeat");
  }

  var LABEL_CODE = { no_data: 0, no_gain: 1, unclear: 2, value: 3 };

  function draw() {
    ctx.clearRect(0, 0, S, S);
    ctx.save();
    ctx.translate(S / 2, S / 2);
    ctx.rotate(turns * Math.PI / 2);
    ctx.translate(-S / 2, -S / 2);
    if (image && image.complete && image.naturalWidth) ctx.drawImage(image, 0, 0, S, S);
    if (data) {
      var colours = { good: css("--good", "#2a9d4b"), bad: css("--critical", "#d64545"),
                      grey: css("--ink-muted", "#888"), hatch: hatch(), share: css("--accent", "#3b82f6") };
      var size = S / GRID, maxShare = 0, i;
      if (state.view === "contested") for (i = 0; i < data.contested.length; i++) maxShare = Math.max(maxShare, data.contested[i] || 0);
      for (i = 0; i < data.walk.length; i++) {
        var p = null, w = data.walk[i];
        if (state.view === "cells") {
          p = paint(data.label[i], data.value[i], colours);
        } else if (state.view === "areas") {
          var row = data.area[i] >= 0 ? byName[data.areas[data.area[i]]] : null;
          if (row) p = paint(LABEL_CODE[row.label_key], row.num, colours);
        } else if (maxShare > 0 && data.contested[i] > 0) {
          p = { fill: colours.share, alpha: 0.1 + 0.75 * data.contested[i] / maxShare };
        }
        if (!p) continue;
        ctx.globalAlpha = p.alpha;
        ctx.fillStyle = p.fill;
        ctx.fillRect((w % GRID) * size, Math.floor(w / GRID) * size, size + 0.5, size + 0.5);
      }
      ctx.globalAlpha = 1;
    }
    ctx.restore();
  }

  function fillTable(rows) {
    var table = document.getElementById("cv-table");
    if (!table) return;
    var body = table.tBodies[0];
    body.textContent = "";
    var hasUsage = table.tHead.rows[0].cells.length > 7;
    rows.forEach(function (r) {
      var tr = document.createElement("tr");
      tr.dataset.area = r.name;
      tr.dataset.label = r.label_key;
      var cells = [r.name, r.value, r.interval, r.n, r.label, r.contested, r.contest || "-"];
      if (hasUsage) cells.push(r.usage || "- (n=0)");
      cells.forEach(function (text, k) {
        var td = document.createElement("td");
        td.textContent = text;
        if (k === 1) td.className = r.label_key === "value" ? (r.num >= 0 ? "cv-pos" : "cv-neg") : "cv-grey";
        if (k === 7) td.dataset.usage = "1";
        tr.appendChild(td);
      });
      body.appendChild(tr);
    });
    if (!rows.length) {
      var empty = document.createElement("tr"), td = document.createElement("td");
      td.colSpan = hasUsage ? 8 : 7;
      td.textContent = "No areas in this window.";
      empty.appendChild(td);
      body.appendChild(empty);
    }
  }

  function url() {
    return cellsUrl + "&side=" + encodeURIComponent(state.side) + "&window=" + encodeURIComponent(state.window);
  }

  function remember() {
    if (!window.history || !history.replaceState) return;
    var layout = /[?&]layout=([^&]*)/.exec(cellsUrl);
    var q = [];
    if (layout) q.push("layout=" + layout[1]);
    if (state.side !== "attack") q.push("side=" + state.side);
    if (state.view !== "cells") q.push("view=" + state.view);
    if (state.window !== "any") q.push("window=" + encodeURIComponent(state.window));
    history.replaceState(null, "", location.pathname + (q.length ? "?" + q.join("&") : ""));
  }

  function load() {
    var mine = ++ticket;
    fetch(url(), { credentials: "same-origin" }).then(function (r) {
      if (!r.ok) throw new Error("cells.json " + r.status);
      return r.json();
    }).then(function (json) {
      if (mine !== ticket) return;
      data = json;
      index = {};
      json.walk.forEach(function (w, i) { index[w] = i; });
      byName = {};
      json.rows.forEach(function (r) { byName[r.name] = r; });
      fillTable(json.rows);
      applyMapCheck(document.querySelector("[data-map-check]"), json.map_check);
      draw();
    }).catch(function () { /* keep what is drawn */ });
  }

  function mark(selector, attr, value) {
    Array.prototype.forEach.call(document.querySelectorAll(selector), function (a) {
      a.classList.toggle("active", a.getAttribute(attr) === value);
    });
  }

  Array.prototype.forEach.call(document.querySelectorAll("a[data-side]"), function (a) {
    a.addEventListener("click", function (e) {
      e.preventDefault();
      state.side = a.getAttribute("data-side");
      mark("a[data-side]", "data-side", state.side);
      remember();
      load();
    });
  });
  Array.prototype.forEach.call(document.querySelectorAll("a[data-view]"), function (a) {
    a.addEventListener("click", function (e) {
      e.preventDefault();
      state.view = a.getAttribute("data-view");
      mark("a[data-view]", "data-view", state.view);
      remember();
      draw();
    });
  });
  if (slider) {
    slider.addEventListener("input", function () {
      var i = parseInt(slider.value, 10);
      state.window = windows[i];
      if (windowLabel) windowLabel.textContent = labels[i];
      remember();
      load();
    });
  }

  canvas.addEventListener("mousemove", function (e) {
    if (!data) return;
    var rect = canvas.getBoundingClientRect();
    var px = (e.clientX - rect.left) / rect.width * S, py = (e.clientY - rect.top) / rect.height * S;
    var cell = cellAt(px, py, S, turns), i = cell < 0 ? undefined : index[cell];
    if (i === undefined) { tip.hidden = true; return; }
    var text = tipText(state.view, i, data, byName);
    if (text === null) { tip.hidden = true; return; }
    tip.textContent = text;
    tip.style.left = Math.min(e.clientX - rect.left + 12, rect.width - 120) + "px";
    tip.style.top = (e.clientY - rect.top + 12) + "px";
    tip.hidden = false;
  });
  canvas.addEventListener("mouseleave", function () { tip.hidden = true; });

  image = new Image();
  image.onload = draw;
  image.src = canvas.dataset.image;
  load();
})();
