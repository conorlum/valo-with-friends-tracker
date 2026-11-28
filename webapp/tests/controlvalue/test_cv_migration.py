"""Postgres migration lifecycle; requires a disposable scratch database."""
import pytest
from sqlalchemy import create_engine, inspect

from tests.support.postgres import command

pytestmark = pytest.mark.postgres

TABLES = {"replay_round_control_value", "control_value_builds", "control_value_build_cells"}


def test_control_value_migration_upgrades_downgrades_and_reupgrades(scratch_database):
    command(scratch_database, "-m", "alembic", "upgrade", "0038")
    engine = create_engine(scratch_database)
    try:
        with engine.connect() as conn:
            assert not TABLES.intersection(inspect(conn).get_table_names())
        command(scratch_database, "-m", "alembic", "upgrade", "0039")
        with engine.connect() as conn:
            assert TABLES <= set(inspect(conn).get_table_names())
        command(scratch_database, "-m", "alembic", "downgrade", "0038")
        with engine.connect() as conn:
            assert not TABLES.intersection(inspect(conn).get_table_names())
        command(scratch_database, "-m", "alembic", "upgrade", "0039")
        with engine.connect() as conn:
            assert TABLES <= set(inspect(conn).get_table_names())
    finally:
        engine.dispose()
