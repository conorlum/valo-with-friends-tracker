"""Postgres migration lifecycle; requires a disposable scratch database."""
import pytest
from sqlalchemy import create_engine, inspect

from tests.support.postgres import command

pytestmark = pytest.mark.postgres

TABLE = "replay_round_openers"
INDEXES = {"ix_replay_round_openers_match_id", "ix_replay_round_openers_match_player_id",
           "ix_replay_round_openers_asset_key"}


def _indexes(engine):
    with engine.connect() as conn:
        return {i["name"] for i in inspect(conn).get_indexes(TABLE)}


def test_openers_migration_upgrades_downgrades_and_reupgrades(scratch_database):
    command(scratch_database, "-m", "alembic", "upgrade", "0038")
    engine = create_engine(scratch_database)
    try:
        with engine.connect() as conn:
            assert TABLE not in inspect(conn).get_table_names()
        command(scratch_database, "-m", "alembic", "upgrade", "0039")
        with engine.connect() as conn:
            assert TABLE in inspect(conn).get_table_names()
        assert INDEXES <= _indexes(engine)
        command(scratch_database, "-m", "alembic", "downgrade", "0038")
        with engine.connect() as conn:
            assert TABLE not in inspect(conn).get_table_names()
        command(scratch_database, "-m", "alembic", "upgrade", "0039")
        with engine.connect() as conn:
            assert TABLE in inspect(conn).get_table_names()
        assert INDEXES <= _indexes(engine)
    finally:
        engine.dispose()
