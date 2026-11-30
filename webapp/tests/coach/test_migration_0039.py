import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from tests.support.postgres import command

pytestmark = pytest.mark.postgres


def test_coach_trends_migration_upgrades_enforces_and_downgrades(scratch_database):
    command(scratch_database, "-m", "alembic", "upgrade", "0038")
    engine = create_engine(scratch_database)
    try:
        with engine.begin() as conn:
            subject = conn.execute(text(
                "INSERT INTO players (display_name, created_at) VALUES ('Migration subject', now()) RETURNING id"
            )).scalar_one()
            match = conn.execute(text(
                "INSERT INTO matches (external_id, source, map_name, team1_rounds_won, team2_rounds_won, created_at) "
                "VALUES ('migration-0039', 'SCRAPED', 'Sunset', 13, 8, now()) RETURNING id"
            )).scalar_one()
            report = conn.execute(text(
                "INSERT INTO coach_reports (match_id, player_id, kind, version, playbook_version, model) "
                "VALUES (:match, :subject, 'match', 1, '1', 'test') RETURNING id"
            ), {"match": match, "subject": subject}).scalar_one()
            conn.execute(text(
                "INSERT INTO coach_points (report_id, polarity, ordinal, theme, title, body, instances) "
                "VALUES (:report, 'good', 1, 'rotation', 'Rotate', 'Kept the lane', '[{\"round\": 1}]')"
            ), {"report": report})

        command(scratch_database, "-m", "alembic", "upgrade", "0039")
        with engine.begin() as conn:
            assert conn.execute(text("SELECT polarity, direction, measure, measure_values FROM coach_points")).all() == [
                ("good", None, None, None)]
            cross = conn.execute(text(
                "INSERT INTO coach_reports (match_id, player_id, kind, version, playbook_version, model) "
                "VALUES (NULL, :subject, 'cross_match', 1, '1', 'test') RETURNING id"
            ), {"subject": subject}).scalar_one()
            conn.execute(text("INSERT INTO coach_report_matches (report_id, match_id, position) "
                              "VALUES (:r, :m, 1)"), {"r": cross, "m": match})
            conn.execute(text(
                "INSERT INTO coach_points (report_id, polarity, direction, measure, measure_values, ordinal, theme, "
                "title, body, instances) VALUES (:r, 'changed', 'better', 'x', '[1, 2]', 1, 't', 't', 'b', '[]')"
            ), {"r": cross})

        for statement in (
            "INSERT INTO coach_reports (match_id, player_id, kind, version, playbook_version, model) "
            "VALUES (NULL, :subject, 'cross_match', 1, '1', 'test')",
        ):
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(text(statement), {"subject": subject})
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO coach_points (report_id, polarity, ordinal, theme, title, body, instances) "
                "VALUES (:r, 'changed', 2, 't', 't', 'b', '[]')"
            ), {"r": cross})

        command(scratch_database, "-m", "alembic", "downgrade", "0038")
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM coach_points")).scalar_one() == 1
            assert conn.execute(text("SELECT to_regclass('coach_report_matches')")).scalar_one() is None

        command(scratch_database, "-m", "alembic", "upgrade", "0039")
    finally:
        engine.dispose()
