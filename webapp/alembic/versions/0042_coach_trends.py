"""Coach trends: reports across several matches.

Revision ID: 0042
Revises: 0041
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

_JSON = sa.JSON(none_as_null=True).with_variant(postgresql.JSONB(none_as_null=True), "postgresql")

revision = "0042"
down_revision = "0041"
branch_labels = None
depends_on = None

_DIRECTION_CHECK = ("(polarity = 'changed' AND direction IS NOT NULL AND direction IN ('better', 'worse')) OR "
                    "(polarity <> 'changed' AND direction IS NULL)")


def upgrade() -> None:
    op.create_table(
        "coach_report_matches",
        sa.Column("report_id", sa.Integer(), sa.ForeignKey("coach_reports.id", ondelete="CASCADE"), nullable=False),
        sa.Column("match_id", sa.Integer(), sa.ForeignKey("matches.id", ondelete="CASCADE"), nullable=False),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.PrimaryKeyConstraint("report_id", "position"),
        sa.UniqueConstraint("report_id", "match_id", name="uq_coach_report_matches_match"),
    )
    op.add_column("coach_points", sa.Column("direction", sa.String(8), nullable=True))
    op.add_column("coach_points", sa.Column("measure", sa.String(48), nullable=True))
    op.add_column("coach_points", sa.Column("measure_values", _JSON, nullable=True))
    op.drop_constraint("ck_coach_points_polarity", "coach_points", type_="check")
    op.create_check_constraint("ck_coach_points_polarity", "coach_points",
                               "polarity IN ('good', 'improve', 'changed')")
    op.create_check_constraint("ck_coach_points_direction", "coach_points", _DIRECTION_CHECK)
    op.create_index("uq_coach_reports_cross_version", "coach_reports", ["player_id", "kind", "version"], unique=True,
                    postgresql_where=sa.text("match_id IS NULL"))


def downgrade() -> None:
    op.execute("DELETE FROM coach_points WHERE polarity = 'changed'")
    op.drop_index("uq_coach_reports_cross_version", table_name="coach_reports")
    op.drop_constraint("ck_coach_points_direction", "coach_points", type_="check")
    op.drop_constraint("ck_coach_points_polarity", "coach_points", type_="check")
    op.create_check_constraint("ck_coach_points_polarity", "coach_points", "polarity IN ('good', 'improve')")
    op.drop_column("coach_points", "measure_values")
    op.drop_column("coach_points", "measure")
    op.drop_column("coach_points", "direction")
    op.drop_table("coach_report_matches")
