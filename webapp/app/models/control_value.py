"""Map control value: per-round records and the per-map values build, outside the scoring model files."""
from datetime import datetime

from sqlalchemy import (
    CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Integer, LargeBinary, SmallInteger, String, Text, func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class ReplayRoundControlValue(Base):
    """One round's record: the cells part (data) and the areas part (area_states)."""

    __tablename__ = "replay_round_control_value"
    __table_args__ = (
        CheckConstraint("status IN ('ok', 'failed')", name="ck_replay_round_control_value_status"),
        ForeignKeyConstraint(["replay_id", "round_number"], ["replay_rounds.replay_id", "replay_rounds.round_number"],
                             ondelete="CASCADE", name="fk_replay_round_control_value_round"),
    )

    replay_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    round_number: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    status: Mapped[str] = mapped_column(String(8), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(16), nullable=False)
    control_fingerprint: Mapped[str] = mapped_column(String(16), nullable=False)
    rules_version: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    data: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    area_states: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ControlValueBuild(Base):
    """One row per asset key: its corpus key and the zlib JSON of everything but the cell slices."""

    __tablename__ = "control_value_builds"

    asset_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    meta: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ControlValueBuildCells(Base):
    """One slice of a build, one zlib blob per (side, window)."""

    __tablename__ = "control_value_build_cells"

    asset_key: Mapped[str] = mapped_column(
        String(64), ForeignKey("control_value_builds.asset_key", ondelete="CASCADE",
                               name="fk_control_value_build_cells_build"), primary_key=True)
    side: Mapped[str] = mapped_column(String(8), primary_key=True)
    window_key: Mapped[str] = mapped_column(String(16), primary_key=True)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
