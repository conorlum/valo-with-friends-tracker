"""Map control value, the database layer (W5): round records, the current-record read, the corpus key, the values
build and the per-request reads.

`record_for_round` is the pure per-round entry point: no database, no writes. `condense_replay` (the loop) and the
measure command call it; `replay_inputs` is the one read per replay that feeds it. Requests never condense or build
(R16): `read_meta` and `read_cells` read the stored build, `usage` reads only the records' `area_states`.

A record is current when its fingerprint matches (R14): the control row's fingerprint, `RULES_VERSION`, the areas
hash, the round's outcome and plant time, the replay's clock offset and match id, and each side's player ids. The
values build reads only current records whose control row is current (R15). Nothing here names a player in its output.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import zlib
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone

import numpy as np
from sqlalchemy import and_, case, delete, func, or_, select
from sqlalchemy.orm import defer, load_only

from app.coach import areas
from app.controlvalue import record, values
from app.models.control_value import ControlValueBuild, ControlValueBuildCells, ReplayRoundControlValue
from app.models.match import MatchPlayer, Team
from app.models.replay import Replay, ReplayPlayer, ReplayRound, ReplayRoundControl
from app.models.round import Round
from app.replays import control_format as cf
from app.replays import db as replay_db
from app.replays import format as fmt
from app.replays import layouts
from app.replays import link
from app.scoring.plant_window import effective_plant_time
from app.services import circle, replay_control, replay_view, state_replay, util_model

logger = logging.getLogger(__name__)

SLICE_CACHE_MAX = 64
USAGE_CACHE_MAX = 64
META_CACHE_MAX = 16
KEY_MEMO_S = 30.0
FULL_CHECK_EVERY_S = 3600.0
PENDING_FACTOR = 4
_CHUNK = 500

_clock = time.monotonic
_lock = threading.RLock()
_slices: OrderedDict = OrderedDict()
_meta: OrderedDict = OrderedDict()
_usage: OrderedDict = OrderedDict()
_key_memo: dict = {}
_last_full = None


class NoUnknown(Exception):
    """A control blob without `unknown_a` / `unknown_b` streams (F4)."""


# ---- caches ---------------------------------------------------------------

def clear_cache() -> None:
    global _last_full
    with _lock:
        _slices.clear()
        _meta.clear()
        _usage.clear()
        _key_memo.clear()
        _last_full = None


def _lru_get(cache: OrderedDict, key):
    with _lock:
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
    return None


def _lru_put(cache: OrderedDict, key, value, limit: int) -> None:
    with _lock:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)


def _remember_slice(key, value) -> None:
    _lru_put(_slices, key, value, SLICE_CACHE_MAX)


# ---- facts a fingerprint reads --------------------------------------------

def _chunks(ids, size: int = _CHUNK):
    ids = list(ids)
    for i in range(0, len(ids), size):
        yield ids[i:i + size]


def _team_str(team) -> str:
    return team.value if isinstance(team, Team) else str(team)


def _aware(moment):
    if moment is None:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


@dataclass
class _Facts:
    replay_id: int
    match_id: int
    offset: float
    rounds: dict = field(default_factory=dict)       # n -> (outcome, effective plant time: None for no/phantom plant)
    teams: dict = field(default_factory=dict)        # "team-1" | "team-2" -> sorted player ids
    slot_team: dict = field(default_factory=dict)    # slot -> "team-1" | "team-2"


def _facts(db, replays) -> dict:
    replays = [r for r in replays if r.match_id is not None]
    out = {r.id: _Facts(r.id, r.match_id, float(r.clock_offset or 0.0)) for r in replays}
    by_match: dict = {}
    for r in replays:
        by_match.setdefault(r.match_id, []).append(r.id)
    teams: dict = {rid: {"team-1": set(), "team-2": set()} for rid in out}
    for ids in _chunks(out):
        query = (select(ReplayPlayer.replay_id, ReplayPlayer.slot, MatchPlayer.team, MatchPlayer.player_id)
                 .join(MatchPlayer, MatchPlayer.id == ReplayPlayer.match_player_id)
                 .where(ReplayPlayer.replay_id.in_(ids)))
        for rid, slot, team, player_id in db.execute(query):
            team = _team_str(team)
            out[rid].slot_team[slot] = team
            if player_id is not None:
                teams.setdefault(rid, {}).setdefault(team, set()).add(player_id)
    for rid, by_team in teams.items():
        out[rid].teams = {team: sorted(ids) for team, ids in by_team.items()}
    for ids in _chunks(by_match):
        query = select(Round.match_id, Round.round_number, Round.outcome, Round.planted, Round.plant_time).where(
            Round.match_id.in_(ids))
        for row in db.execute(query):
            # The plant is the repo's effective one (R2 ruling 3): a phantom plant (planted, then a Time Win) and a
            # plant time without the planted flag are no plant, here and in everything that reads it.
            for rid in by_match[row.match_id]:
                out[rid].rounds[row.round_number] = (row.outcome, effective_plant_time(row))
    return out


def _side_players(facts: _Facts, n: int):
    attacking = state_replay.attacking_team_for_round(n)
    if attacking is None:
        return None
    a = _team_str(attacking)
    d = "team-2" if a == "team-1" else "team-1"
    return {"attack": list(facts.teams.get(a, [])), "defense": list(facts.teams.get(d, []))}


def record_fingerprint(control_fp, areas_hash, outcome, plant_time, clock_offset, match_id, side_players) -> str:
    sides = side_players or {}
    text = "|".join([
        f"rules:{record.RULES_VERSION}", str(control_fp), str(areas_hash), repr(outcome),
        repr(None if plant_time is None else float(plant_time)), repr(float(clock_offset or 0.0)), str(match_id),
        "attack:" + ",".join(str(i) for i in sorted(sides.get("attack") or [])),
        "defense:" + ",".join(str(i) for i in sorted(sides.get("defense") or [])),
    ])
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def areas_hash(asset_key) -> str:
    """The hash `record.cell_areas` reports, which depends on the asset key alone (paint bytes or its callouts)."""
    painted = areas.load_painted(asset_key)
    if painted is not None:
        return record._sha16(painted.raw)
    return record._sha16(json.dumps(areas.callouts(asset_key), sort_keys=True).encode())


def _expected(facts: _Facts, n: int, control_fp: str, ahash: str) -> str:
    outcome, plant = facts.rounds.get(n, (None, None))
    return record_fingerprint(control_fp, ahash, outcome, plant, facts.offset, facts.match_id,
                              _side_players(facts, n))


def _control_fps(db, replay_ids) -> dict:
    out: dict = {}
    for ids in _chunks(replay_ids):
        query = select(ReplayRoundControl.replay_id, ReplayRoundControl.round_number,
                       ReplayRoundControl.fingerprint).where(
            ReplayRoundControl.replay_id.in_(ids), ReplayRoundControl.status == "ok")
        for rid, n, fp in db.execute(query):
            out.setdefault(rid, {})[n] = fp
    return out


def _stored(db, replay_ids) -> dict:
    """{(replay id, round): (status, fingerprint)} without the blobs."""
    out: dict = {}
    for ids in _chunks(replay_ids):
        query = select(ReplayRoundControlValue.replay_id, ReplayRoundControlValue.round_number,
                       ReplayRoundControlValue.status, ReplayRoundControlValue.fingerprint).where(
            ReplayRoundControlValue.replay_id.in_(ids))
        for rid, n, status, fp in db.execute(query):
            out[(rid, n)] = (status, fp)
    return out


# ---- replay inputs and the pure per-round entry point ---------------------

@dataclass
class ReplayInputs:
    replay_id: int
    match_id: int
    asset_key: str
    clock_offset: float
    facts: _Facts
    areas_hash: str
    control_fps: dict = field(default_factory=dict)       # n -> the control row's fingerprint
    decoded: dict = field(default_factory=dict)           # n -> (header, streams, walk, walk_hash)
    bad: dict = field(default_factory=dict)               # n -> why the control blob could not be read
    round_blobs: dict = field(default_factory=dict)       # n -> the replay round's stored bytes
    db_deaths: dict = field(default_factory=dict)         # str(n) -> [{"slot", "t_db"}, ...]
    areas: dict = field(default_factory=dict)             # walk hash -> CellAreas


def replay_inputs(db, replay, rounds=None) -> ReplayInputs:
    """One read per replay, no writes. `rounds` limits which control rows are read (default: every ok one)."""
    selection = replay_control.layout_of(replay)
    if selection.state != "ok":
        raise ValueError(f"layout {selection.state}")
    asset_key = selection.layout.asset_key
    facts = _facts(db, [replay])[replay.id]
    inputs = ReplayInputs(replay.id, replay.match_id, asset_key, facts.offset, facts, areas_hash(asset_key),
                          db_deaths=dict(replay.db_deaths or {}))
    query = select(ReplayRoundControl.round_number, ReplayRoundControl.fingerprint, ReplayRoundControl.data).where(
        ReplayRoundControl.replay_id == replay.id, ReplayRoundControl.status == "ok")
    if rounds is not None:
        query = query.where(ReplayRoundControl.round_number.in_(list(rounds)))
    for n, fingerprint, blob in db.execute(query.order_by(ReplayRoundControl.round_number)):
        inputs.control_fps[n] = fingerprint
        try:
            header, streams = cf.unpack_data(bytes(blob))
            walk = cf.walk_bitmap(header)
            walk_hash = record._sha16(json.dumps([int(c) for c in walk]).encode())
            if walk_hash not in inputs.areas:
                inputs.areas[walk_hash] = record.cell_areas(asset_key, walk)
            inputs.decoded[n] = (header, streams, walk, walk_hash)
        except Exception as exc:
            inputs.bad[n] = f"{type(exc).__name__}: {exc}"[:300]
    if inputs.control_fps:
        blobs = select(ReplayRound.round_number, ReplayRound.data).where(
            ReplayRound.replay_id == replay.id, ReplayRound.round_number.in_(list(inputs.control_fps)))
        inputs.round_blobs = {n: bytes(data) for n, data in db.execute(blobs)}
    return inputs


def record_for_round(inputs: ReplayInputs, n: int):
    """(record dict, fingerprint) of round n. Pure: no database, no writes (F3)."""
    if n in inputs.bad:
        raise ValueError(inputs.bad[n])
    if n not in inputs.decoded:
        raise ValueError("no control row")
    header, streams, walk, walk_hash = inputs.decoded[n]
    if "unknown_a" not in streams or "unknown_b" not in streams or not header.get("unknown_checkpoints"):
        raise NoUnknown("no unknown streams")
    facts = inputs.facts
    if n not in facts.rounds:
        raise ValueError("no round row")
    if n not in inputs.round_blobs:
        raise ValueError("no replay round")
    outcome, plant_time = facts.rounds[n]
    attacking = state_replay.attacking_team_for_round(n)
    if attacking is None:
        raise ValueError("no attacking team")
    attack_team = _team_str(attacking)
    side_players = _side_players(facts, n)
    blob = fmt.decode_blob(inputs.round_blobs[n])
    offset = inputs.clock_offset
    steps = replay_view.alive_steps(blob, facts.slot_team, (inputs.db_deaths or {}).get(str(n), []), offset)
    times = [t / header["hz"] for t in header["ticks"]]
    if not times:
        raise ValueError("no ticks")
    cells = len(walk)
    frames = np.array(cf.decode_states(streams["states"], len(times), cells), dtype=np.uint8)
    checkpoints = [x[0] for x in header["unknown_checkpoints"]]
    unknown = {g: np.array(cf.decode_unknown(streams[f"unknown_{g}"], len(times), cells, checkpoints), dtype=bool)
               for g in "ab"}
    winner = link.outcome_winner(outcome)
    winner_side = None if winner is None else ("attack" if winner == attack_team else "defense")
    cell_areas = inputs.areas.get(walk_hash) or record.cell_areas(inputs.asset_key, walk)
    rec = record.build_record(
        frames=frames, unknown_a=unknown["a"], unknown_b=unknown["b"], times=times, walk=walk,
        t_decided=header.get("t_decided"), t_end=header["t_end"], group_side=header["group_side"],
        cell_areas=cell_areas, alive_steps=steps, attack_team=attack_team,
        plant=None if plant_time is None else float(plant_time) - offset, winner_side=winner_side,
        side_players=side_players)
    fingerprint = record_fingerprint(inputs.control_fps[n], inputs.areas_hash, outcome, plant_time, offset,
                                     inputs.match_id, side_players)
    return rec, fingerprint


# ---- condense -------------------------------------------------------------

def _error_text(exc) -> str:
    if isinstance(exc, NoUnknown):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"[:500]


def condense_replay(session_factory, replay_id) -> str:
    """"ok:N" (rounds written ok, none failed), "ok:N:failed=M:<first why>" (some rounds failed), "skipped:<why>" or
    "failed:<why>" (every round failed, or the replay could not be read). One session, one commit; a round whose
    fingerprint is current is left alone. Failed rows are stored (so they are not pending) and never retried here."""
    try:
        with session_factory() as db:
            replay = db.get(Replay, replay_id)
            if replay is None:
                return "failed:no such replay"
            if not replay_db.is_linked(replay):
                return "skipped:not linked"
            selection = replay_control.layout_of(replay)
            if selection.state != "ok":
                return f"skipped:{selection.state}"
            facts = _facts(db, [replay])[replay.id]
            control_fps = _control_fps(db, [replay.id]).get(replay.id, {})
            if not control_fps:
                return "skipped:no control"
            ahash = areas_hash(selection.layout.asset_key)
            stored = _stored(db, [replay.id])
            todo = [n for n, fp in sorted(control_fps.items())
                    if (replay.id, n) not in stored or stored[(replay.id, n)][1] != _expected(facts, n, fp, ahash)]
            if not todo:
                return "skipped:current"
            inputs = replay_inputs(db, replay, rounds=todo)
            ok, errors = 0, []
            now = datetime.now(timezone.utc)
            for n in todo:
                # Everything stored for round n comes from `inputs`, the read the blob was decoded from: a control row
                # rewritten since the first read above must not leave the two fingerprints disagreeing (R1 F6).
                if n not in inputs.control_fps:
                    continue            # no longer ok at the second read: it is not work for this pass
                control_fp = inputs.control_fps[n]
                row = db.get(ReplayRoundControlValue, (replay.id, n))
                if row is None:
                    row = ReplayRoundControlValue(replay_id=replay.id, round_number=n)
                    db.add(row)
                row.rules_version = record.RULES_VERSION
                row.control_fingerprint = control_fp
                row.computed_at = now
                try:
                    rec, fingerprint = record_for_round(inputs, n)
                    cells_bytes, states_bytes = record.encode(rec)
                    row.status, row.fingerprint, row.error = "ok", fingerprint, None
                    row.data, row.area_states = cells_bytes, states_bytes
                    ok += 1
                except Exception as exc:
                    logger.warning("control value record failed (replay %s round %s)", replay.id, n, exc_info=True)
                    errors.append(_error_text(exc))
                    row.status, row.error = "failed", _error_text(exc)
                    row.fingerprint = _expected(inputs.facts, n, control_fp, inputs.areas_hash)
                    row.data = row.area_states = None
            db.commit()
            if not ok and not errors:
                return "skipped:no control"
            if not ok:
                return f"failed:{errors[0]}"
            return f"ok:{ok}" if not errors else f"ok:{ok}:failed={len(errors)}:{errors[0]}"
    except Exception as exc:
        logger.warning("control value condense failed (replay %s)", replay_id, exc_info=True)
        return f"failed:{_error_text(exc)}"


# ---- pending replays ------------------------------------------------------

def _layout_state(cache: dict, map_name, branch) -> str | None:
    key = (map_name, branch)
    if key not in cache:
        selection = layouts.layout_for(map_name, branch)
        cache[key] = selection.layout.asset_key if selection.state == "ok" else None
    return cache[key]


def pending_replay_ids(db, limit: int, skip=()) -> list:
    """Newest first: linked replays on an ok layout with ok control rows where a record is missing, was made under
    other rules or another control row (all three in SQL), or whose full fingerprint moved (outcome, plant, offset,
    areas, players: compared in Python, no blobs) for at most `limit * 4` of the rest; for all of them once an hour,
    and on every pass until a full check finds no more stale replays than `limit` (so a change only Python sees
    reaches every replay, `limit` per pass)."""
    global _last_full
    skip = set(skip)
    stale_sql = or_(ReplayRoundControlValue.replay_id.is_(None),
                    ReplayRoundControlValue.rules_version != record.RULES_VERSION,
                    ReplayRoundControlValue.control_fingerprint != ReplayRoundControl.fingerprint)
    query = (select(Replay.id, Replay.map_name, Replay.game_branch, func.max(case((stale_sql, 1), else_=0)))
             .join(ReplayRoundControl, ReplayRoundControl.replay_id == Replay.id)
             .outerjoin(ReplayRoundControlValue, and_(
                 ReplayRoundControlValue.replay_id == ReplayRoundControl.replay_id,
                 ReplayRoundControlValue.round_number == ReplayRoundControl.round_number))
             .where(Replay.link_status == "linked", Replay.match_id.is_not(None), ReplayRoundControl.status == "ok")
             .group_by(Replay.id, Replay.map_name, Replay.game_branch)
             .order_by(Replay.id.desc()))
    layout_cache: dict = {}
    flagged, rest = [], []
    for rid, map_name, branch, stale in db.execute(query):
        if rid in skip or _layout_state(layout_cache, map_name, branch) is None:
            continue
        (flagged if stale else rest).append(rid)
    now = _clock()
    full = _last_full is None or now - _last_full >= FULL_CHECK_EVERY_S
    pool = rest if full else rest[:max(1, limit) * PENDING_FACTOR]
    stale_python = _moved_fingerprints(db, pool, layout_cache)
    found = sorted(set(flagged) | set(stale_python), reverse=True)
    if full and len(found) <= limit:
        _last_full = now        # done only once this pass returns every stale replay; else the next pass checks again
    return found[:limit]


def _moved_fingerprints(db, replay_ids, layout_cache) -> list:
    if not replay_ids:
        return []
    replays = []
    for ids in _chunks(replay_ids):
        replays += db.scalars(select(Replay).options(load_only(
            Replay.id, Replay.match_id, Replay.clock_offset, Replay.map_name, Replay.game_branch))
            .where(Replay.id.in_(ids))).all()
    facts = _facts(db, replays)
    fps = _control_fps(db, [r.id for r in replays])
    stored = _stored(db, [r.id for r in replays])
    hashes: dict = {}
    out = []
    for replay in replays:
        asset_key = _layout_state(layout_cache, replay.map_name, replay.game_branch)
        if asset_key not in hashes:
            hashes[asset_key] = areas_hash(asset_key)
        for n, fp in fps.get(replay.id, {}).items():
            have = stored.get((replay.id, n))
            if have is None or have[1] != _expected(facts[replay.id], n, fp, hashes[asset_key]):
                out.append(replay.id)
                break
    return out


# ---- current records ------------------------------------------------------

def _linked_replays(db):
    return select(Replay).where(Replay.link_status == "linked", Replay.match_id.is_not(None))


def asset_keys(db) -> list:
    query = select(Replay.map_name, Replay.game_branch).where(
        Replay.link_status == "linked", Replay.match_id.is_not(None)).distinct()
    cache: dict = {}
    found = {_layout_state(cache, map_name, branch) for map_name, branch in db.execute(query)}
    return sorted(k for k in found if k is not None)


def _layout_replays(db, asset_key) -> dict:
    """{replay id: Replay} of the linked replays on this layout."""
    query = _linked_replays(db).options(defer(Replay.kill_impact), defer(Replay.kill_map)).where(
        Replay.map_name == layouts.map_of(asset_key))
    layout_cache: dict = {}
    return {r.id: r for r in db.scalars(query)
            if _layout_state(layout_cache, r.map_name, r.game_branch) == asset_key}


def incomplete_replays(db, asset_key) -> list:
    """Ids of the layout's linked replays with work outstanding (R2 ruling 2): a layout is not rebuilt, and its
    stored build reads as updating, until this is empty. A replay is outstanding when it has
    - an ok control row that is stale against the current geometry / revision fingerprint (or an older data
      version), or a round with no control row yet while the replay has others (control is working through it);
    - or an ok, current control row whose record is missing, made under other rules, or stale.
    A failed control row and a failed record never hold a layout back (they would not change by waiting), nor does
    a replay with no control row at all (control never processed it: waiting would be forever), nor a round whose
    current fingerprint cannot be worked out (layout or geometry not ready; every round of the layout is then out)."""
    replays = _layout_replays(db, asset_key)
    if not replays:
        return []
    ids = sorted(replays)
    numbers: dict = {}
    control: dict = {}
    stored: dict = {}
    for chunk in _chunks(ids):
        for rid, n in db.execute(select(ReplayRound.replay_id, ReplayRound.round_number).where(
                ReplayRound.replay_id.in_(chunk))):
            numbers.setdefault(rid, []).append(n)
        for rid, n, status, fp, version in db.execute(select(
                ReplayRoundControl.replay_id, ReplayRoundControl.round_number, ReplayRoundControl.status,
                ReplayRoundControl.fingerprint, ReplayRoundControl.data_version).where(
                ReplayRoundControl.replay_id.in_(chunk))):
            control.setdefault(rid, {})[n] = (status, fp, version)
        for rid, n, status, fp, rules, control_fp in db.execute(select(
                ReplayRoundControlValue.replay_id, ReplayRoundControlValue.round_number,
                ReplayRoundControlValue.status, ReplayRoundControlValue.fingerprint,
                ReplayRoundControlValue.rules_version, ReplayRoundControlValue.control_fingerprint).where(
                ReplayRoundControlValue.replay_id.in_(chunk))):
            stored[(rid, n)] = (status, fp, rules, control_fp)
    if not control:
        return []
    context = replay_control.resolve_current_geometry(db, asset_key)
    facts = _facts(db, [replays[i] for i in ids])
    ahash = areas_hash(asset_key)
    out = []
    for rid in ids:
        rows = control.get(rid)
        if not rows:
            continue
        groups = None
        for n in sorted(numbers.get(rid, [])):
            row = rows.get(n)
            if row is None:
                out.append(rid)                 # no control row yet for a round that will get one
                break
            status, fp, version = row
            if status != "ok":
                continue
            if groups is None:
                groups = replay_control.side_groups(db, replays[rid])
            current = replay_control.round_fingerprint(replays[rid], groups, n, context=context)
            if current is None:
                continue
            if fp != current or version != cf.DATA_VERSION:
                out.append(rid)
                break
            have = stored.get((rid, n))
            if have is None:
                out.append(rid)
                break
            r_status, r_fp, rules, control_fp = have
            if r_status == "failed":
                continue
            if rules != record.RULES_VERSION or control_fp != fp or r_fp != _expected(facts[rid], n, fp, ahash):
                out.append(rid)
                break
    return out


def current_rounds(db, asset_key, *, with_data: bool) -> list:
    """[(ReplayRoundControlValue row, Replay)] of every ok record on this layout whose fingerprint is current and
    whose control row is current (replay_control freshness), by replay then round. With `with_data` False the rows
    carry keys, fingerprints and computed_at only."""
    replays = _layout_replays(db, asset_key)
    if not replays:
        return []
    rows = []
    for ids in _chunks(sorted(replays)):
        q = select(ReplayRoundControlValue).where(
            ReplayRoundControlValue.status == "ok", ReplayRoundControlValue.rules_version == record.RULES_VERSION,
            ReplayRoundControlValue.replay_id.in_(ids))
        if not with_data:
            q = q.options(load_only(
                ReplayRoundControlValue.replay_id, ReplayRoundControlValue.round_number,
                ReplayRoundControlValue.status, ReplayRoundControlValue.fingerprint,
                ReplayRoundControlValue.control_fingerprint, ReplayRoundControlValue.rules_version,
                ReplayRoundControlValue.computed_at))
        rows += db.scalars(q).all()
    rows.sort(key=lambda r: (r.replay_id, r.round_number))
    if not rows:
        return []
    used = sorted({r.replay_id for r in rows})
    controls = _control_fps(db, used)
    context = replay_control.resolve_current_geometry(db, asset_key)
    facts = _facts(db, [replays[i] for i in used])
    groups = {i: replay_control.side_groups(db, replays[i]) for i in used}
    ahash = areas_hash(asset_key)
    out = []
    for row in rows:
        rid, n = row.replay_id, row.round_number
        control_fp = controls.get(rid, {}).get(n)
        if control_fp is None or row.control_fingerprint != control_fp:
            continue
        if replay_control.round_fingerprint(replays[rid], groups[rid], n, context=context) != control_fp:
            continue
        if row.fingerprint != _expected(facts[rid], n, control_fp, ahash):
            continue
        out.append((row, replays[rid]))
    return out


def corpus_key(rows, model) -> str:
    """What a build is made from: every (replay, round, record fingerprint) read, the model's key and the build's
    version and thresholds (R15)."""
    parts = sorted(f"{replay.id}:{row.round_number}:{row.fingerprint}" for row, replay in rows)
    parts += [f"model:{model.get('key', 'none') if model else 'none'}",
              f"calc:{values.CALCULATION_VERSION}", f"min_rounds:{values.MIN_ROUNDS}",
              f"min_matches:{values.MIN_MATCHES}"]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


# ---- the build ------------------------------------------------------------

def _stored_key(db, asset_key):
    return db.scalar(select(ControlValueBuild.key).where(ControlValueBuild.asset_key == asset_key))


def rebuild_due(db, asset_key, quiet_s: float = 120) -> bool:
    """The corpus key moved and no record was written in the last `quiet_s` seconds (R15)."""
    rows = current_rounds(db, asset_key, with_data=False)
    if not rows:
        return False
    model = util_model.load(db)
    if model is None:
        return False
    if _stored_key(db, asset_key) == corpus_key(rows, model):
        return False
    if incomplete_replays(db, asset_key):
        return False            # the layout is still being recomputed: the stored build stays (R2 ruling 2)
    newest = max(_aware(row.computed_at) for row, _ in rows)
    return (datetime.now(timezone.utc) - newest).total_seconds() >= quiet_s


def _json_default(obj):
    if isinstance(obj, np.generic):
        return obj.item()
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    raise TypeError(f"not JSON serialisable: {type(obj)}")


def rebuild(session_factory, asset_key) -> str:
    """Read the rows and the model, commit, build with no transaction open, then store the meta row and every
    slice in one short transaction."""
    with session_factory() as db:
        model = util_model.load(db)
        if model is None:
            return "skipped:no model"
        if incomplete_replays(db, asset_key):
            return "skipped:incomplete"
        rows = current_rounds(db, asset_key, with_data=True)
        if not rows:
            return "skipped:no records"
        key = corpus_key(rows, model)
        if _stored_key(db, asset_key) == key:
            return "skipped:current"
        inputs = []
        for row, replay in rows:
            try:
                rec = record.decode(row.data, row.area_states)
            except Exception:
                logger.warning("control value record unreadable (replay %s round %s)", replay.id, row.round_number,
                               exc_info=True)
                continue
            inputs.append(values.RoundIn(replay.match_id, rec, float(replay.clock_offset or 0.0),
                                         util_model.covers(model, [replay.match_id])))
        db.commit()
    out = values.build(inputs, model)
    meta = zlib.compress(json.dumps(out["meta"], separators=(",", ":"), default=_json_default).encode("utf-8"))
    with session_factory() as db:
        db.execute(delete(ControlValueBuildCells).where(ControlValueBuildCells.asset_key == asset_key))
        db.merge(ControlValueBuild(asset_key=asset_key, key=key, version=values.CALCULATION_VERSION, meta=meta,
                                   computed_at=datetime.now(timezone.utc)))
        db.flush()
        for (side, window_key), piece in out["cells"].items():
            db.add(ControlValueBuildCells(asset_key=asset_key, side=side, window_key=window_key,
                                          data=values.pack_slice(piece)))
        db.commit()
    return f"ok:{len(inputs)}"


# ---- requests: stored reads only ------------------------------------------

def _current(db, asset_key):
    """(corpus key, [(replay id, round)]) of the current records, memoised for KEY_MEMO_S seconds per asset key."""
    now = _clock()
    with _lock:
        hit = _key_memo.get(asset_key)
    if hit is not None and now - hit[0] < KEY_MEMO_S:
        return hit[1], hit[2]
    rows = current_rounds(db, asset_key, with_data=False)
    key = corpus_key(rows, util_model.load(db))
    if _stored_key(db, asset_key) == key and incomplete_replays(db, asset_key):
        # The keys agree only because the stale rounds dropped out: while the layout is held, the stored build is
        # not current, whatever the key says (R2 ruling 2).
        key += "|incomplete"
    ids = [(replay.id, row.round_number) for row, replay in rows]
    with _lock:
        _key_memo[asset_key] = (now, key, ids)
    return key, ids


def read_meta(db, asset_key):
    """(meta | None, stale). Stale when the corpus key has moved on from the stored build's, or none is stored."""
    stored = _stored_key(db, asset_key)
    if stored is None:
        return None, True
    meta = _lru_get(_meta, (asset_key, stored))
    if meta is None:
        row = db.execute(select(ControlValueBuild.key, ControlValueBuild.meta).where(
            ControlValueBuild.asset_key == asset_key)).first()
        if row is None:
            return None, True
        stored = row[0]
        meta = json.loads(zlib.decompress(row[1]))
        _lru_put(_meta, (asset_key, stored), meta, META_CACHE_MAX)
    current, _ = _current(db, asset_key)
    return meta, current != stored


def read_cells(db, asset_key, side, window_key):
    stored = _stored_key(db, asset_key)
    if stored is None:
        return None
    cache_key = (asset_key, stored, side, window_key)
    hit = _lru_get(_slices, cache_key)
    if hit is not None:
        return hit
    data = db.scalar(select(ControlValueBuildCells.data).where(
        ControlValueBuildCells.asset_key == asset_key, ControlValueBuildCells.side == side,
        ControlValueBuildCells.window_key == window_key))
    if data is None:
        return None
    piece = values.unpack_slice(bytes(data))
    _remember_slice(cache_key, piece)
    return piece


def usage(db, asset_key, viewer_id) -> dict:
    """{side: {window key: {area: {"held": k, "n": n}}}}: the share of the viewer's circle's rounds (a circle player
    on that side) in which that side controlled the area (R18). Reads `area_states` only, never the cells. Per
    window, n counts rounds with that window; "any" counts distinct rounds, held when the side controlled the area
    in at least one window of the round."""
    key, ids = _current(db, asset_key)
    members = sorted(circle.circle_ids(db, viewer_id))
    cache_key = (asset_key, key, hashlib.sha256(",".join(map(str, members)).encode()).hexdigest())
    hit = _lru_get(_usage, cache_key)
    if hit is not None:
        return hit
    out: dict = {"attack": {}, "defense": {}}
    wanted = set(ids)
    decoded = []
    for chunk in _chunks(sorted({rid for rid, _ in wanted})):
        query = select(ReplayRoundControlValue.replay_id, ReplayRoundControlValue.round_number,
                       ReplayRoundControlValue.area_states).where(
            ReplayRoundControlValue.status == "ok", ReplayRoundControlValue.replay_id.in_(chunk))
        for rid, n, states in db.execute(query):
            if (rid, n) in wanted and states is not None:
                decoded.append(record.decode(None, bytes(states)))
    for rec in decoded:
        for window in rec["windows"]:
            for area in window["areas"]:
                for side in out:
                    for key in (window["key"], "any"):
                        out[side].setdefault(key, {}).setdefault(area, {"held": 0, "n": 0})
    circle_set = set(members)
    for rec in decoded:
        for side in out:
            if not circle_set & set((rec.get("players") or {}).get(side) or []):
                continue
            round_held: dict = {}       # area -> the side controlled it in at least one window of this round
            for window in rec["windows"]:
                for area, holder in window["areas"].items():
                    cell = out[side][window["key"]][area]
                    cell["n"] += 1
                    cell["held"] += 1 if holder == side else 0
                    round_held[area] = round_held.get(area, False) or holder == side
            for area, held_any in round_held.items():        # "any": distinct rounds, as values.py counts them (F11)
                cell = out[side]["any"][area]
                cell["n"] += 1
                cell["held"] += 1 if held_any else 0
    _lru_put(_usage, cache_key, out, USAGE_CACHE_MAX)
    return out
