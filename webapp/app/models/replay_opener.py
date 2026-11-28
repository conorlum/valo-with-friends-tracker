"""Stored opening-predictability rows, outside the scoring model files. Filled by app/services/opener_sweep.py."""
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, SmallInteger, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class ReplayRoundOpener(Base):
    """One player's opener in one round of one replay, under the stamp and the control it was computed from."""

    __tablename__ = "replay_round_openers"

    replay_id: Mapped[int] = mapped_column(Integer, ForeignKey("replays.id", ondelete="CASCADE"), primary_key=True)
    round_number: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    slot: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    match_id: Mapped[int] = mapped_column(Integer, ForeignKey("matches.id", ondelete="CASCADE"), nullable=False,
                                          index=True)
    match_player_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("match_players.id", ondelete="CASCADE"),
                                                        nullable=True, index=True)
    asset_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    team_group: Mapped[str] = mapped_column(String(1), nullable=False)
    team_won: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    round_type: Mapped[str | None] = mapped_column(String(8), nullable=True)
    opener: Mapped[str | None] = mapped_column(String(32), nullable=True)
    entered_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    contact_t: Mapped[float] = mapped_column(Float, nullable=False)
    contact_kind: Mapped[str] = mapped_column(String(8), nullable=False)
    first_duel: Mapped[str | None] = mapped_column(String(5), nullable=True)
    util_casts: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    control_margin: Mapped[float | None] = mapped_column(Float, nullable=True)
    control_fp: Mapped[str | None] = mapped_column(String(16), nullable=True)
    recipe: Mapped[str] = mapped_column(String(80), nullable=False)
    linked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stamp: Mapped[str] = mapped_column(String(64), nullable=False)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
