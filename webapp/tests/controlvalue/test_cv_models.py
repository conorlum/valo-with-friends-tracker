"""Offline schema contract for the control-value tables (SQLite)."""
import pytest
from sqlalchemy import LargeBinary, SmallInteger, create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import Base


@pytest.fixture()
def engine():
    from app.models.control_value import ControlValueBuild, ControlValueBuildCells, ReplayRoundControlValue
    eng = create_engine("sqlite:///:memory:")

    @event.listens_for(eng, "connect")
    def _fk_on(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    with eng.begin() as conn:  # stand-in parent: the real one carries Postgres-only types
        conn.execute(text("CREATE TABLE replay_rounds (replay_id INTEGER, round_number SMALLINT, "
                          "PRIMARY KEY (replay_id, round_number))"))
    Base.metadata.create_all(eng, tables=[ReplayRoundControlValue.__table__, ControlValueBuild.__table__,
                                          ControlValueBuildCells.__table__])
    try:
        yield eng
    finally:
        eng.dispose()


def test_columns_and_constraints(engine):
    schema = inspect(engine)
    cols = {c["name"]: c for c in schema.get_columns("replay_round_control_value")}
    assert set(cols) == {"replay_id", "round_number", "status", "fingerprint", "control_fingerprint",
                         "rules_version", "data", "area_states", "error", "computed_at"}
    assert schema.get_pk_constraint("replay_round_control_value")["constrained_columns"] == ["replay_id", "round_number"]
    assert cols["status"]["type"].length == 8
    assert cols["fingerprint"]["type"].length == 16 and cols["control_fingerprint"]["type"].length == 16
    assert isinstance(cols["rules_version"]["type"], SmallInteger)
    assert isinstance(cols["data"]["type"], LargeBinary) and cols["data"]["nullable"]
    assert isinstance(cols["area_states"]["type"], LargeBinary) and cols["area_states"]["nullable"]
    assert cols["error"]["nullable"] and cols["computed_at"]["default"] is not None
    [fk] = schema.get_foreign_keys("replay_round_control_value")
    assert fk["referred_table"] == "replay_rounds" and fk["options"]["ondelete"] == "CASCADE"
    assert fk["constrained_columns"] == ["replay_id", "round_number"]
    builds = {c["name"]: c for c in schema.get_columns("control_value_builds")}
    assert set(builds) == {"asset_key", "key", "version", "meta", "computed_at"}
    assert builds["asset_key"]["type"].length == 64 and builds["key"]["type"].length == 64
    assert schema.get_pk_constraint("control_value_builds")["constrained_columns"] == ["asset_key"]
    cells = {c["name"]: c for c in schema.get_columns("control_value_build_cells")}
    assert set(cells) == {"asset_key", "side", "window_key", "data"}
    assert cells["side"]["type"].length == 8 and cells["window_key"]["type"].length == 16
    assert schema.get_pk_constraint("control_value_build_cells")["constrained_columns"] == [
        "asset_key", "side", "window_key"]


def _row(**kw):
    from app.models.control_value import ReplayRoundControlValue
    base = dict(replay_id=1, round_number=3, status="ok", fingerprint="f" * 16, control_fingerprint="c" * 16,
                rules_version=1, data=b"cells", area_states=b"areas")
    base.update(kw)
    return ReplayRoundControlValue(**base)


def test_insert_read_and_reject_other_status(engine):
    from app.models.control_value import ReplayRoundControlValue
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO replay_rounds VALUES (1, 3)"))
    with Session(engine) as s:
        s.add(_row())
        s.commit()
        got = s.get(ReplayRoundControlValue, (1, 3))
        assert got.status == "ok" and got.data == b"cells" and got.area_states == b"areas"
        assert got.computed_at is not None and got.error is None
    with Session(engine) as s:
        s.add(_row(round_number=3, status="other"))
        with pytest.raises(IntegrityError):
            s.commit()


def test_cascade_from_replay_round(engine):
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO replay_rounds VALUES (1, 3)"))
    with Session(engine) as s:
        s.add(_row())
        s.commit()
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM replay_rounds WHERE replay_id=1 AND round_number=3"))
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM replay_round_control_value")).scalar() == 0


def test_cascade_from_build_to_slices(engine):
    from app.models.control_value import ControlValueBuild, ControlValueBuildCells
    with Session(engine) as s:
        s.add(ControlValueBuild(asset_key="Ascent", key="k" * 64, version=1, meta=b"m"))
        s.add_all([ControlValueBuildCells(asset_key="Ascent", side="atk", window_key="w1", data=b"1"),
                   ControlValueBuildCells(asset_key="Ascent", side="def", window_key="w1", data=b"2")])
        s.commit()
        assert s.get(ControlValueBuild, "Ascent").computed_at is not None
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM control_value_builds WHERE asset_key='Ascent'"))
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM control_value_build_cells")).scalar() == 0
