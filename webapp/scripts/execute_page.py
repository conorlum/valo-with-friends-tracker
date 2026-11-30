"""Local check page of the execute-timing research (rules R14, R15, decision D7): pure, no database, no network.

`build_page(cards, out)` writes `out/check.html` (plus `out/maps/<Map>.png`, copied offline), a seeded sample of each
kind of detection with Right / Wrong / note buttons and an Export button that downloads the answers JSON.
`score(cards, answers)` tallies an exported answers file per kind.

Card dict (a later item builds these from real data). Only the keys below are read; every other key of a card,
including any name field, is dropped and never reaches the HTML or the embedded data (R15):

  kind          "take" | "dry" | "split" | "fake" | "miss" | "via_zone"
  uuid, round   the replay (uuid) and round number; they make the link `/replays/<uuid>?round=<n>&t=<s>`
  asset         map name, as in `app/static/img/maps/<asset>.png`
  site          site letter
  t_ref         seconds into the round: the take's start for take, dry, split and via_zone cards. A fake card has
                no take and a miss card has no take on the planted site, so they carry a time instead (the first cast
                of the fake, the plant of the miss). The viewer link is at `max(0, t_ref - 8)`.
  t_end         seconds, end of the take (optional; None keeps every sample after the window start)
  region_cells  site region: flat indices `v * 128 + u` on the 128 x 128 choke grid (`execute_detect.cell128`,
                u, v being on the 0..10000 scale, so one cell is 10000 / 128 units wide)
  chokes        entrance chokes: [{"id": int, "label": str, "cells": [flat 128-grid indices]}]
  players       attackers: [{"label": str, "path": [[t, u, v], ...]}]; label is already made ("<roster name>" or
                "player <k>"; an opponent would read "the enemy <agent>"). Paths from `t_ref - 8` to `t_end` are
                kept, thinned to one sample per 0.25 s.
  util          take util spots: [{"kind": str, "t": seconds, "u": number, "v": number}]
  numbers       {"flash_leads": [s], "smoke_leads": [s], "spread": s or {"first_to_second", "first_to_third"},
                 "util_count": int, "planted": bool, "won": bool, "state": "5v4"}
  entrants      counted entrants: [{"label": str, "t": seconds, "via": "zone" or the choke's name}] (optional)
  split_gap     seconds between the first entries through two entrances (optional)
  t_plant       plant time in seconds (optional; a miss card is anchored on it)
  take_site, take_start   a fake card only: the take that made it a fake (site letter, start in seconds)
Answers and notes persist in the browser's localStorage (try/catch-wrapped) and are restored on load.

Units: paths and util spots are (u, v) on the 0..10000 scale, as replay tracks and util casts use. The minimap PNG
covers that whole square and is never rotated (as on the peek page), so a point is drawn at
`u / 10000 * size, v / 10000 * size`. The card's `key` is `<uuid>:<round>:<kind>:<site>`, made here and stable across
rebuilds; two cards with one key keep only the first (by sorted order).
Answers JSON: `{key: {"right": bool, "note": str}}`.
"""
from __future__ import annotations

import json
import random
import re
import shutil
import sys
from html import escape
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clutch_stats  # noqa: E402

SITE = "https://valowithfriendstracker.onrender.com"
KINDS = ("take", "dry", "split", "fake", "miss", "via_zone")
LEAD_S = 8.0
THIN_S = 0.25
DEFAULT_IMG_DIR = Path(__file__).resolve().parents[1] / "app" / "static" / "img" / "maps"
PLAYER_COLORS = ("#55d9ff", "#a6ff7a", "#ff7ad9", "#ffe066", "#ffffff")     # path colour of the i-th player
_SAFE_NAME = re.compile(r"[A-Za-z0-9_-]+")


def card_key(card) -> str:
    return f"{card['uuid']}:{card['round']}:{card['kind']}:{card['site']}"


def _thin(path, start, end):
    kept, last = [], None
    for t, u, v in sorted(path, key=lambda p: p[0]):
        if t < start - 1e-9 or (end is not None and t > end + 1e-9):
            continue
        if last is None or t - last >= THIN_S - 1e-9:
            kept.append([round(t, 3), round(u, 1), round(v, 1)])
            last = t
    return kept


def _clean(card) -> dict:
    """The whitelisted, privacy-safe copy of one card, with its key, link and thinned paths."""
    if card["kind"] not in KINDS:
        raise ValueError(f"unknown card kind {card['kind']!r}")
    t_ref = float(card["t_ref"])
    t_end = card.get("t_end")
    start = max(0.0, t_ref - LEAD_S)
    asset = str(card.get("asset") or "")
    return {
        "key": card_key(card), "kind": card["kind"], "uuid": str(card["uuid"]), "round": int(card["round"]),
        "asset": asset if _SAFE_NAME.fullmatch(asset) else "", "site": str(card["site"]),
        "t_ref": t_ref, "t_end": None if t_end is None else float(t_end),
        "viewer_url": f"{SITE}/replays/{card['uuid']}?round={int(card['round'])}&t={start:.2f}",
        "region_cells": [int(c) for c in card.get("region_cells") or ()],
        "chokes": [{"id": int(c["id"]), "label": str(c.get("label", "")),
                    "cells": [int(x) for x in c.get("cells") or ()]} for c in card.get("chokes") or ()],
        "players": [{"label": str(p["label"]), "path": _thin(p.get("path") or (), start, t_end)}
                    for p in card.get("players") or ()],
        "util": [{"kind": str(u["kind"]), "t": float(u["t"]), "u": float(u["u"]), "v": float(u["v"])}
                 for u in card.get("util") or ()],
        "numbers": {k: v for k, v in (card.get("numbers") or {}).items()
                    if k in ("flash_leads", "smoke_leads", "spread", "util_count", "planted", "won", "state")},
        "entrants": [{"label": str(e["label"]), "t": float(e["t"]), "via": str(e["via"])}
                     for e in card.get("entrants") or ()],
        "split_gap": _opt_float(card.get("split_gap")), "t_plant": _opt_float(card.get("t_plant")),
        "take_site": None if card.get("take_site") is None else str(card["take_site"]),
        "take_start": _opt_float(card.get("take_start")),
    }


def _opt_float(v):
    return None if v is None else float(v)


def _fmt(v):
    return f"{v:.2f}".rstrip("0").rstrip(".") if isinstance(v, float) else str(v)


def _numbers_line(n: dict) -> str:
    def seq(v):
        return ", ".join(_fmt(x) for x in v) if v else "none"
    spread = n.get("spread")
    if isinstance(spread, dict):
        spread = " / ".join(_fmt(v) if v is not None else "-" for v in spread.values())
    parts = [f"flash leads: {seq(n.get('flash_leads'))} s", f"smoke leads: {seq(n.get('smoke_leads'))} s",
             f"spread: {_fmt(spread) if spread is not None else '-'} s", f"util: {n.get('util_count', '-')}",
             f"planted: {'yes' if n.get('planted') else 'no'}", f"won: {'yes' if n.get('won') else 'no'}",
             f"state: {n.get('state') or '-'}"]
    return " · ".join(parts)


def _colored(c: dict, label: str) -> str:
    """The label in the colour of that player's path (the player's place in the card's player list)."""
    labels = [p["label"] for p in c["players"]]
    if label not in labels:
        return escape(label)
    colour = PLAYER_COLORS[labels.index(label) % len(PLAYER_COLORS)]
    return f'<span style="color:{colour}">{escape(label)}</span>'


def _times_line(c: dict) -> str:
    """What the detection is, in seconds into the round: the take's window, or the fake's cast and take, or the plant."""
    if c["kind"] == "fake":
        parts = [f"first cast at {_fmt(c['t_ref'])} s"]
        if c["take_site"] is not None:
            parts.append(f"take on {c['take_site']} site from {_fmt(c['take_start'])} s"
                         if c["take_start"] is not None else f"take on {c['take_site']} site")
    elif c["kind"] == "miss":
        parts = [f"window {_fmt(max(0.0, c['t_ref'] - LEAD_S))} to {_fmt(c['t_end'])} s"] if c["t_end"] is not None else []
    else:
        parts = [f"start {_fmt(c['t_ref'])} s"] + ([f"end {_fmt(c['t_end'])} s"] if c["t_end"] is not None else [])
    if c["split_gap"] is not None:
        parts.append(f"split gap {_fmt(c['split_gap'])} s")
    if c["t_plant"] is not None:
        parts.append(f"plant at {_fmt(c['t_plant'])} s")
    return " · ".join(parts)


def _article(c: dict) -> str:
    who = ", ".join(_colored(c, p["label"]) for p in c["players"]) or "no attackers"
    shown = f"{c['kind'].replace('_', ' ')} · {c['asset'] or 'unknown map'} · {c['site']} site · round {c['round']}"
    entrants = "".join(f"<li>{_colored(c, e['label'])} enters at {_fmt(e['t'])} s via {escape(e['via'])}</li>"
                       for e in c["entrants"])
    return (f'<article data-kind="{escape(c["kind"], quote=True)}" data-key="{escape(c["key"], quote=True)}">'
            f'<h3>{escape(shown)}</h3><p class="who">{who}</p><p>{escape(_times_line(c))}</p>'
            + (f'<ul class="entrants">{entrants}</ul>' if entrants else "")
            + f'<p>{escape(_numbers_line(c["numbers"]))}</p>'
            '<canvas width="320" height="320" aria-label="Minimap with site region, entrances, paths and util">'
            '</canvas>'
            f'<p><a href="{escape(c["viewer_url"], quote=True)}" target="_blank" rel="noopener noreferrer">'
            f'Open replay at {_fmt(max(0.0, c["t_ref"] - LEAD_S))} s</a></p>'
            '<button class="right" type="button">Right</button> <button class="wrong" type="button">Wrong</button> '
            '<input class="note" type="text" placeholder="note" aria-label="Note">'
            '<p class="answer" aria-live="polite">Unanswered</p></article>')


def build_page(cards, out, per_kind=8, seed=0, img_dir=None) -> Path:
    """Write `out/check.html` and return its path. `out` must be under the system temp folder (ValueError)."""
    if per_kind < 1:
        raise ValueError("per_kind must be at least 1")
    out = clutch_stats._output(out)
    img_dir = Path(img_dir) if img_dir is not None else DEFAULT_IMG_DIR
    unique = {}
    for c in sorted((_clean(c) for c in cards), key=lambda c: c["key"]):
        unique.setdefault(c["key"], c)
    rng = random.Random(seed)
    chosen = []
    for kind in KINDS:
        group = [c for c in unique.values() if c["kind"] == kind]
        chosen += rng.sample(group, min(per_kind, len(group)))
    missing = []
    for asset in sorted({c["asset"] for c in chosen if c["asset"]}):
        source = img_dir / f"{asset}.png"
        if source.is_file():
            (out / "maps").mkdir(exist_ok=True)
            shutil.copyfile(source, out / "maps" / f"{asset}.png")
        else:
            missing.append(asset)
    for c in chosen:
        c["map"] = f"maps/{c['asset']}.png" if c["asset"] and c["asset"] not in missing else None
    sections = []
    for kind in KINDS:
        group = [c for c in chosen if c["kind"] == kind]
        total = sum(1 for c in unique.values() if c["kind"] == kind)
        sections.append(f'<section id="kind-{kind}"><h2>{kind.replace("_", " ")} ({len(group)} of {total})</h2>'
                        f'<div class="cards">{"".join(_article(c) for c in group)}</div></section>')
    notice = (f'<p>Missing minimap images (drawn without a background): {escape(", ".join(missing))}</p>'
              if missing else "")
    data = json.dumps({"cards": chosen, "kinds": list(KINDS), "colors": list(PLAYER_COLORS)},
                      ensure_ascii=False, allow_nan=False)
    data = data.replace("<", "\\u003c")
    js = Path(__file__).with_name("execute_page.js").read_text(encoding="utf-8").replace("</script", "<\\/script")
    html = ('<!doctype html><html lang="en"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1"><title>Execute check</title>'
            '<style>body{font:16px system-ui;background:#141c28;color:#eee;margin:24px}a{color:#8cceff}'
            '.cards{display:flex;flex-wrap:wrap;gap:16px}article{background:#243044;padding:16px;width:352px;'
            'border-radius:8px}canvas{background:#0a1018}button,input{padding:6px;margin:3px}'
            '</style><body><h1>Execute check</h1>'
            '<p>Mark each detection Right or Wrong. Blue region: the site; orange: entrance chokes; lines: the '
            'attackers from 8 s before the start, each name in the colour of its line; dots: util casts. Answers and '
            'notes are kept in this browser and restored when the page is reopened.</p>'
            '<button id="export" type="button">Export answers</button>'
            '<p id="answer-count" aria-live="polite"></p>' + notice + "".join(sections)
            + f'<script id="check-data" type="application/json">{data}</script><script>{js}</script></body></html>\n')
    page = out / "check.html"
    page.write_text(html, encoding="utf-8")
    return page


def score(cards, answers) -> dict:
    """Per kind {"n", "right", "wrong"} over answered cards; answers whose key no card has go under "unknown"."""
    keys = {card_key(c): c["kind"] for c in cards}
    tally: dict = {}
    for key, answer in answers.items():
        kind = keys.get(key, "unknown")
        t = tally.setdefault(kind, {"n": 0, "right": 0, "wrong": 0})
        t["n"] += 1
        t["right" if answer.get("right") else "wrong"] += 1
    return dict(sorted(tally.items()))
