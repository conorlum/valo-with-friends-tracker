"""Page data for the Openings sections on the player page and /squad.

Reads the stored opener rows (`replay_round_openers`) with each row's replay uuid, player and Impact, and hands
them to `app.openings.cells`. Team output carries labels and counts only: no player name or id is returned.
"""
from __future__ import annotations

from collections import defaultdict

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.models.impact_score import ImpactScore
from app.models.match import MatchPlayer
from app.models.replay import Replay
from app.models.replay_opener import ReplayRoundOpener as Opener
from app.models.round import Round
from app.openings import cells
from app.replays import layouts

_COLUMNS = ("replay_id", "round_number", "slot", "match_id", "match_player_id", "asset_key", "side", "team_group",
            "team_won", "round_type", "opener", "entered_at", "contact_t", "contact_kind", "first_duel",
            "util_casts", "control_margin")


def _query():
    return (select(*(getattr(Opener, c) for c in _COLUMNS), Replay.match_uuid, MatchPlayer.player_id,
                   ImpactScore.impact)
            .join(Replay, and_(Replay.id == Opener.replay_id, Replay.link_status == "linked",
                               Replay.match_id == Opener.match_id))
            .outerjoin(MatchPlayer, MatchPlayer.id == Opener.match_player_id)
            .outerjoin(Round, and_(Round.match_id == Opener.match_id, Round.round_number == Opener.round_number))
            .outerjoin(ImpactScore, and_(ImpactScore.round_id == Round.id,
                                         ImpactScore.match_player_id == Opener.match_player_id)))


def _dict(row) -> dict:
    out = dict(zip(_COLUMNS, row))
    out["replay_uuid"] = row[len(_COLUMNS)]
    out["player_id"] = row[len(_COLUMNS) + 1]
    impact = row[len(_COLUMNS) + 2]
    out["impact"] = None if impact is None else float(impact)
    return out


def load_rows(db: Session, *, player_ids=None, replay_round_keys=None) -> list[dict]:
    """Opener rows of linked replays whose link still points at the row's match.

    `player_ids` keeps those players' rows; a (match, round) two of them both have keeps the lowest player id's
    row, like `player_data.one_row_per_match`. `replay_round_keys` is a set of (replay_id, round_number): only
    those rounds' rows, every player's.
    """
    stmt = _query()
    if player_ids is not None:
        ids = sorted(set(player_ids))
        if not ids:
            return []
        stmt = stmt.where(MatchPlayer.player_id.in_(ids))
    keys = None if replay_round_keys is None else {(int(a), int(b)) for a, b in replay_round_keys}
    if keys is not None:
        if not keys:
            return []
        stmt = stmt.where(Opener.replay_id.in_(sorted({k[0] for k in keys})))
    rows = [_dict(r) for r in db.execute(stmt.order_by(Opener.replay_id, Opener.round_number, Opener.slot))]
    if keys is not None:
        rows = [r for r in rows if (r["replay_id"], r["round_number"]) in keys]
    if player_ids is not None:
        lowest: dict = {}
        for r in rows:
            k = (r["match_id"], r["round_number"])
            if k not in lowest or r["player_id"] < lowest[k]:
                lowest[k] = r["player_id"]
        rows = [r for r in rows if r["player_id"] == lowest[(r["match_id"], r["round_number"])]]
    return rows


def _layout_label(asset_key: str) -> str:
    for layout in layouts.layouts_of(layouts.map_of(asset_key)):
        if layout.asset_key == asset_key:
            return "Original layout" if layout.start is None else f"Layout from {layouts.patch_text(layout.start)}"
    return "Original layout" if asset_key == layouts.map_of(asset_key) else "Later layout"


def person_payload(db: Session, player_ids) -> dict:
    """One person's cells (an account, or an account group's ids), each with its map name and layout label."""
    out = cells.person_cells(load_rows(db, player_ids=player_ids))
    for cell in out:
        cell["map"] = layouts.map_of(cell["asset_key"])
        cell["layout"] = _layout_label(cell["asset_key"])
    return {"cells": out}


def team_payload(db: Session, viewer_ids, circle_ids) -> dict:
    """The viewer's team cells: their own rows first, then every row of those (replay, round) pairs."""
    mine = load_rows(db, player_ids=viewer_ids)
    keys = {(r["replay_id"], r["round_number"]) for r in mine}
    rows = load_rows(db, replay_round_keys=keys) if keys else []
    out = cells.team_cells(rows, set(viewer_ids), set(circle_ids))
    for cell in out:
        cell["map"] = layouts.map_of(cell["asset_key"])
        cell["layout"] = _layout_label(cell["asset_key"])
    return {"cells": out}
