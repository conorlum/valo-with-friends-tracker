"""Stored per-round openers.

Revision ID: 0039
Revises: 0038
"""
from alembic import op
import sqlalchemy as sa

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "replay_round_openers",
        sa.Column("replay_id", sa.Integer(), sa.ForeignKey("replays.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("round_number", sa.SmallInteger(), primary_key=True),
        sa.Column("slot", sa.SmallInteger(), primary_key=True),
        sa.Column("match_id", sa.Integer(), sa.ForeignKey("matches.id", ondelete="CASCADE"), nullable=False),
        sa.Column("match_player_id", sa.Integer(), sa.ForeignKey("match_players.id", ondelete="CASCADE"),
                  nullable=True),
        sa.Column("asset_key", sa.String(64), nullable=False),
        sa.Column("side", sa.String(8), nullable=False),
        sa.Column("team_group", sa.String(1), nullable=False),
        sa.Column("team_won", sa.Boolean(), nullable=True),
        sa.Column("round_type", sa.String(8), nullable=True),
        sa.Column("opener", sa.String(32), nullable=True),
        sa.Column("entered_at", sa.Float(), nullable=True),
        sa.Column("contact_t", sa.Float(), nullable=False),
        sa.Column("contact_kind", sa.String(8), nullable=False),
        sa.Column("first_duel", sa.String(5), nullable=True),
        sa.Column("util_casts", sa.SmallInteger(), nullable=False),
        sa.Column("control_margin", sa.Float(), nullable=True),
        sa.Column("control_fp", sa.String(16), nullable=True),
        sa.Column("recipe", sa.String(80), nullable=False),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("stamp", sa.String(64), nullable=False),
        sa.Column("computed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_replay_round_openers_match_id", "replay_round_openers", ["match_id"])
    op.create_index("ix_replay_round_openers_match_player_id", "replay_round_openers", ["match_player_id"])
    op.create_index("ix_replay_round_openers_asset_key", "replay_round_openers", ["asset_key"])


def downgrade() -> None:
    op.drop_index("ix_replay_round_openers_asset_key", table_name="replay_round_openers")
    op.drop_index("ix_replay_round_openers_match_player_id", table_name="replay_round_openers")
    op.drop_index("ix_replay_round_openers_match_id", table_name="replay_round_openers")
    op.drop_table("replay_round_openers")
