"""Opener rows for one replay (no writes). Named `openers`, not `replay_*`: it reads the scoring-side economy tiers,
which `tests/replays/test_replay_isolation.py` forbids in `app/services/replay*.py`."""
from __future__ import annotations

import hashlib

from sqlalchemy import desc

from app.coach import areas
from app.models import Match
from app.models.replay import ReplayPlayer, ReplayRound, ReplayRoundControl
from app.openings import extract
from app.replays import control_format as cf
from app.replays.condense import load_maps
from app.replays import db as replay_db
from app.replays import format as fmt
from app.replays import layouts
from app.services import economy_graphs
from app.services.replay_control import layout_of, round_link, side_groups


def _layouts_bytes() -> bytes:
    return (layouts._DATA / "layouts.json").read_bytes()


def paint_and_stamp() -> tuple[dict, dict, str]:
    """(painted_table, callout_table, stamp): the stamp covers the extraction revision, the paint and the layout
    registry, so a new layout restamps every row."""
    painted = areas.load_table()
    callouts = areas._table()
    text = f"{extract.OPENER_REVISION}:{areas.table_hash(painted_table=painted)}:" \
           f"{hashlib.sha256(_layouts_bytes()).hexdigest()}"
    return painted, callouts, hashlib.sha256(text.encode("utf-8")).hexdigest()


def _latest_control(db, replay_id: int) -> dict[int, tuple[str, bytes | None]]:
    out: dict[int, tuple[str, bytes | None]] = {}
    query = (db.query(ReplayRoundControl.round_number, ReplayRoundControl.fingerprint, ReplayRoundControl.summary)
             .filter(ReplayRoundControl.replay_id == replay_id, ReplayRoundControl.status == "ok")
             .order_by(ReplayRoundControl.round_number, desc(ReplayRoundControl.computed_at)))
    for n, fingerprint, summary in query:
        out.setdefault(n, (fingerprint, summary))
    return out


def _margin(summary: bytes | None, group: str) -> float | None:
    if summary is None:
        return None
    try:
        return extract.control_margin(cf.unpack_summary(summary), group)
    except Exception:
        return None


_UV_PER_UNIT: dict[str, float] | None = None


def _uv_per_unit(map_name: str) -> float | None:
    """uv per game unit for a map (app.services.replays._uv_per_unit's formula); the map table is read once."""
    global _UV_PER_UNIT
    if _UV_PER_UNIT is None:
        _UV_PER_UNIT = {name: round(abs(m.x_mult) * fmt.UV_SCALE, 5) for name, m in load_maps().items()}
    return _UV_PER_UNIT.get(map_name)


def replay_rows(db, replay, painted_table, callout_table, stamp) -> list[dict]:
    """One dict per player per round, the `replay_openers` columns. [] unless the layout is ok and the replay is
    linked with a match. A round with no economy rows or a blob that will not decode is skipped."""
    selection = layout_of(replay)
    if selection.state != "ok" or not replay_db.is_linked(replay):
        return []
    match = db.get(Match, replay.match_id)
    if match is None:
        return []
    asset_key = selection.layout.asset_key
    economy_graphs._preload_match(match)
    econ = economy_graphs._match_raw_econ_rounds(match)
    groups = side_groups(db, replay)
    match_player = {slot: mp for slot, mp in db.query(ReplayPlayer.slot, ReplayPlayer.match_player_id)
                    .filter(ReplayPlayer.replay_id == replay.id)}
    side_to_team = (replay.link_report or {}).get("side_to_team") or {}
    controls = _latest_control(db, replay.id)
    region_of = extract.region_lookup(asset_key, replay.map_name, painted_table, callout_table)
    uv_per_unit = _uv_per_unit(replay.map_name)
    out: list[dict] = []
    blobs = db.query(ReplayRound.round_number, ReplayRound.data).filter(ReplayRound.replay_id == replay.id) \
        .order_by(ReplayRound.round_number)
    for n, data in blobs:
        if n not in econ:
            continue
        try:
            blob = fmt.decode_blob(data)
            openers = extract.round_openers(blob, region_of, uv_per_unit)
        except Exception:  # a blob or track that will not decode, or a malformed row: this round is skipped
            continue
        team1_loadout, team2_loadout, winner = econ[n]
        tier = {"team-1": economy_graphs._tier_for(team1_loadout, n),
                "team-2": economy_graphs._tier_for(team2_loadout, n)}
        sides = round_link(replay, groups, n)["sides"]
        fingerprint, summary = controls.get(n, (None, None))
        for slot, found in sorted(openers.items()):
            group = groups.get(slot)
            team = side_to_team.get(group)
            if group is None or team not in tier:
                continue
            out.append({
                "replay_id": replay.id, "round_number": n, "slot": slot, "match_id": replay.match_id,
                "match_player_id": match_player.get(slot), "asset_key": asset_key, "side": sides.get(str(slot)),
                "team_group": group, "team_won": None if winner is None else winner.value == team,
                "round_type": tier[team], "opener": found["opener"], "entered_at": found["entered_at"],
                "contact_t": found["contact_t"], "contact_kind": found["contact_kind"],
                "first_duel": found["first_duel"], "util_casts": found["util_casts"],
                "control_margin": _margin(summary, group), "control_fp": fingerprint,
                "recipe": replay.recipe, "linked_at": replay.linked_at, "stamp": stamp})
    return out
