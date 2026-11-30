"""The map control value page: which areas are worth controlling, from the stored build.

- `GET /control-value`: the maps with a build (rounds, matches), else "no build yet".
- `GET /control-value/{map_name}?layout=&side=&view=&window=`: one map, one side, one window.
- `GET /control-value/{map_name}/cells.json?layout=&side=&window=`: one side and window's cell arrays.

A request reads the stored build only and never condenses or builds (R16). All three 404 in demo mode and for an
unknown map. The page says "goes with", never "causes" (R19). It names nobody: no players, opponents or matches."""

from __future__ import annotations

import math
from pathlib import Path
from urllib.parse import quote

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.controlvalue import record
from app.db import get_db
from app.models.control_value import ControlValueBuild
from app.replays import layouts
from app.services import control_value_store as store
from app.services import map_rotation
from app.services import replays as replay_service
from app.services.auth import get_current_player
from app.templates import templates

router = APIRouter(prefix="/control-value", tags=["control-value"])

CAVEAT = ("Holding ground may be a sign of winning rather than a cause; "
          "alive players, the spike and the time are already accounted for.")
UPDATING_NOTE = ("Updating: these figures are from an earlier set of replays (or no build is stored yet) "
                 "and refresh when the next build finishes.")
LABEL_TEXT = {"no_data": "data doesn't support this yet", "no_gain": "no gain for this area",
              "unclear": "not clear yet", "value": ""}
SIDES = ("attack", "defense")
VIEWS = ("cells", "areas", "contested")
FULL_STRENGTH_PTS = 15
STATIC = Path(__file__).resolve().parents[1] / "static"
_AREA_CACHE: dict = {}
_AREA_CACHE_MAX = 8


def _enabled_or_404() -> None:
    if not replay_service.replays_enabled():
        raise HTTPException(status_code=404)


def _built_keys(db: Session) -> set:
    return set(db.scalars(select(ControlValueBuild.asset_key)).all())


def _choose_layout(db: Session, map_name: str, requested: str | None) -> str:
    registry = layouts.load_registry()["maps"]
    if map_name not in registry:
        raise HTTPException(status_code=404)
    keys = [layout.asset_key for layout in layouts.layouts_of(map_name)]
    if requested in keys:
        return requested
    built = _built_keys(db)
    return ([key for key in keys if key in built] or keys)[-1]


def _map_image(asset_key: str, map_name: str) -> str:
    """The layout's own minimap, else the base map's."""
    if not (STATIC / "img" / "maps" / f"{asset_key}.png").is_file():
        asset_key = map_name
    return f"/static/img/maps/{quote(asset_key)}.png"


def _signed(value) -> str:
    return "-" if value is None else f"{value:+.1f}"


def _pct(value) -> str:
    return "-" if value is None else f"{round(value * 100):d}%"


def _contest_text(contest) -> str | None:
    """"won X of Y", then the won contests' adjusted points with their interval and their own n (distinct rounds), or
    the R12 wording when they do not support one. Never a bare points figure. The figure is for the whole round, so
    it does not change with the window."""
    if not contest:
        return None
    counts = f"won {contest['won']} of {contest['n']}"
    n = f"n={contest.get('n_rounds', 0)} rounds"
    label = contest.get("label", "no_data")
    if label == "value" and contest.get("value") is not None and contest.get("lo") is not None \
            and contest.get("hi") is not None:
        return f"{counts}; {_signed(contest['value'])} pts ({_signed(contest['lo'])} to {_signed(contest['hi'])}), {n}"
    return f"{counts}; {LABEL_TEXT.get(label) or LABEL_TEXT['no_data']} ({n})"


def _rows(meta: dict, side: str, window: str, usage: dict | None) -> list:
    """The area table: one dict per area, every figure with its n. `usage` is None when logged out (R18)."""
    stored = (meta["areas"].get(side) or {}).get(window) or {}
    contests = (meta.get("contests") or {}).get(side) or {}
    held = ((usage or {}).get(side) or {}).get(window) or {}
    rows = []
    for name in sorted(stored):
        a = stored[name]
        contest = contests.get(name)
        row = {
            "name": name, "num": a["value"], "label_key": a["label"], "label": LABEL_TEXT[a["label"]],
            "value": _signed(a["value"]),
            "interval": "-" if a["lo"] is None or a["hi"] is None else f"{_signed(a['lo'])} to {_signed(a['hi'])}",
            "n": f"n={a['n_held']} held, n={a['n_other']} other",
            "contested": _pct(a["contested_share"]),
            "contest": _contest_text(contest),
        }
        if usage is not None:
            u = held.get(name) or {"held": 0, "n": 0}
            row["usage"] = f"{_pct(u['held'] / u['n'])} (n={u['n']})" if u["n"] else "- (n=0)"
        rows.append(row)
    return rows


def _map_check(meta, side: str):
    """The side's map check note (R13 is per side), or None."""
    return (((meta or {}).get("map_check") or {}).get(side) or {}).get("note") or None


def _viewer_usage(db, request, asset_key):
    viewer = get_current_player(request, db)
    return None if viewer is None else store.usage(db, asset_key, viewer.id)


def _number(x, digits=2):
    x = float(x)
    return round(x, digits) if math.isfinite(x) else None


def _array(values, digits=2) -> list:
    return [_number(x, digits) for x in np.asarray(values, dtype=float).tolist()]


def _cell_areas(asset_key: str, walk: list):
    """(area names, leaf index per walk cell, -1 for none): static callouts and paint, never a build."""
    cache_key = (asset_key, store.areas_hash(asset_key), len(walk), walk[0] if walk else None,
                 walk[-1] if walk else None, hash(tuple(walk)))
    hit = _AREA_CACHE.get(cache_key)
    if hit is None:
        found = record.cell_areas(asset_key, np.asarray(walk, dtype=np.int64))
        hit = (list(found.names), [int(i) for i in found.leaf])
        while len(_AREA_CACHE) >= _AREA_CACHE_MAX:
            _AREA_CACHE.pop(next(iter(_AREA_CACHE)))
        _AREA_CACHE[cache_key] = hit
    return hit


@router.get("")
def control_value_index(request: Request, db: Session = Depends(get_db)):
    _enabled_or_404()
    rows = []
    for key in sorted(_built_keys(db)):
        meta, stale = store.read_meta(db, key)
        if meta is None:
            continue
        rows.append({"map": layouts.map_of(key), "asset_key": key, "rounds": meta["rounds"],
                     "matches": meta["matches"], "stale": stale})
    return templates.TemplateResponse(request, "control_value/index.html", {"maps": rows, "caveat": CAVEAT})


@router.get("/{map_name}/cells.json")
def cells_json(request: Request, map_name: str, db: Session = Depends(get_db)):
    _enabled_or_404()
    query = request.query_params
    asset_key = _choose_layout(db, map_name, query.get("layout"))
    side = query.get("side", "attack")
    window = query.get("window", "any")
    meta, _ = store.read_meta(db, asset_key)
    if meta is None or side not in SIDES or window not in {"any", *[w["key"] for w in meta["windows"]]}:
        raise HTTPException(status_code=404)
    piece = store.read_cells(db, asset_key, side, window)
    if piece is None:
        raise HTTPException(status_code=404)
    names, leaf = _cell_areas(asset_key, meta["walk"])
    return JSONResponse({
        "asset_key": asset_key, "side": side, "window": window, "walk": meta["walk"],
        "value": _array(piece["value"]), "lo": _array(piece["lo"]), "hi": _array(piece["hi"]),
        "contested": _array(piece["contested"], 3), "n_held": [int(x) for x in piece["n_held"]],
        "n_other": [int(x) for x in piece["n_other"]], "label": [int(x) for x in piece["label"]],
        "areas": names, "area": leaf, "map_check": _map_check(meta, side),
        "rows": _rows(meta, side, window, _viewer_usage(db, request, asset_key)),
    })


@router.get("/{map_name}")
def control_value_map(request: Request, map_name: str, db: Session = Depends(get_db)):
    _enabled_or_404()
    query = request.query_params
    asset_key = _choose_layout(db, map_name, query.get("layout"))
    meta, stale = store.read_meta(db, asset_key)
    side = query.get("side") if query.get("side") in SIDES else "attack"
    view = query.get("view") if query.get("view") in VIEWS else "cells"
    windows = [{"key": "any", "label": "Any time", "n_rounds": None}] + (meta["windows"] if meta else [])
    window = query.get("window") if query.get("window") in {w["key"] for w in windows} else "any"
    logged_in = get_current_player(request, db) is not None
    rows = [] if meta is None else _rows(meta, side, window, _viewer_usage(db, request, asset_key))
    turns = map_rotation.quarter_turns(map_name)
    base = f"/control-value/{map_name}"
    requested = query.get("layout") == asset_key

    def link(**params):
        merged = {"layout": asset_key if requested else None, "side": side if side != "attack" else None,
                  "view": view if view != "cells" else None, "window": window if window != "any" else None,
                  **params}
        pairs = [f"{k}={quote(str(v))}" for k, v in merged.items() if v]
        return base + ("?" + "&".join(pairs) if pairs else "")

    json_params = f"?layout={quote(asset_key)}"
    return templates.TemplateResponse(request, "control_value/map.html", {
        "map_name": map_name, "asset_key": asset_key, "image": _map_image(asset_key, map_name),
        "turns": turns, "degrees": turns * 90, "meta": meta, "has_build": meta is not None,
        "updating": stale or meta is None, "updating_note": UPDATING_NOTE, "caveat": CAVEAT,
        "side": side, "view": view, "window": window, "windows": windows,
        "window_index": next(i for i, w in enumerate(windows) if w["key"] == window),
        "rows": rows, "logged_in": logged_in,
        "map_check": _map_check(meta, side),
        "cells_url": f"{base}/cells.json{json_params}",
        "links": {"index": "/control-value",
                  "sides": {s: link(side=s) for s in SIDES},
                  "views": {v: link(view=v if v != "cells" else None) for v in VIEWS},
                  "windows": {w["key"]: link(window=w["key"] if w["key"] != "any" else None) for w in windows}},
    })
