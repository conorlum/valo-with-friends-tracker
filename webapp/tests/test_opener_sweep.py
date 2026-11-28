"""The stored-openers sweep: selection, writes, drain pause, failures and the demo switch. SQLite, no network."""

import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.db import Base
from app.models import ReplayRoundOpener
from app.models.replay import Replay, ReplayRound, ReplayRoundControl
from app.services import opener_sweep, openers, site_health
from tests.replays.test_replay_store import TABLES
from tests.test_site_health_checks import T, add_match, add_replay

STAMP = "S"


@pytest.fixture
def factory(monkeypatch):
    # test_site_health_checks registers the JSONB-as-JSON SQLite compiler.
    monkeypatch.setattr(settings, "demo_mode", False)
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_connection, _record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine, tables=[*TABLES, ReplayRoundOpener.__table__])
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False)
    finally:
        engine.dispose()


def opener_row(replay, round_number=1, slot=0, **over):
    row = {"replay_id": replay.id, "round_number": round_number, "slot": slot, "match_id": replay.match_id,
           "match_player_id": None, "asset_key": "Ascent", "side": "attack", "team_group": "A", "team_won": True,
           "round_type": "full", "opener": "mid", "entered_at": 1.0, "contact_t": 5.0, "contact_kind": "seen",
           "first_duel": None, "util_casts": 0, "control_margin": None, "control_fp": None,
           "recipe": replay.recipe, "linked_at": replay.linked_at, "stamp": STAMP}
    row.update(over)
    return row


def make_replay(db, name, **kw):
    return add_replay(db, add_match(db, name, T), **kw)


def add_control(db, replay, status="ok", fingerprint="fp1"):
    db.add(ReplayRound(replay_id=replay.id, round_number=1, data=b"x"))
    db.flush()
    ok = status == "ok"
    db.add(ReplayRoundControl(replay_id=replay.id, round_number=1, status=status, fingerprint=fingerprint,
                              data_version=1 if ok else None, data=b"x" if ok else None,
                              summary=b"x" if ok else None, error=None if ok else "x"))
    db.commit()


def store_rows(db, replay, **over):
    db.add(ReplayRoundOpener(**opener_row(replay, **over)))
    db.commit()


# ------------------------------------------------------------------------------------------------ selection
def test_a_replay_with_no_rows_is_pending(factory):
    with factory() as db:
        replay = make_replay(db, "a")
        assert opener_sweep.pending_replay_ids(db, STAMP, 10, set()) == [replay.id]


def test_a_current_replay_is_not_pending(factory):
    with factory() as db:
        replay = make_replay(db, "a")
        store_rows(db, replay)
        assert opener_sweep.pending_replay_ids(db, STAMP, 10, set()) == []


def test_a_current_replay_with_a_matching_control_fingerprint_is_not_pending(factory):
    with factory() as db:
        replay = make_replay(db, "a")
        add_control(db, replay, fingerprint="fp1")
        store_rows(db, replay, control_fp="fp1")
        assert opener_sweep.pending_replay_ids(db, STAMP, 10, set()) == []


def test_a_round_without_an_ok_control_row_has_no_fingerprint_on_either_side(factory):
    with factory() as db:
        replay = make_replay(db, "a")
        add_control(db, replay, status="failed", fingerprint="bad")
        store_rows(db, replay, control_fp=None)
        assert opener_sweep.pending_replay_ids(db, STAMP, 10, set()) == []


@pytest.mark.parametrize("change", ["stamp", "match", "recipe", "linked_at", "control_changed", "control_appeared",
                                    "control_gone"])
def test_each_change_makes_a_replay_pending(factory, change):
    with factory() as db:
        replay = make_replay(db, "a")
        other = add_match(db, "other", T)
        if change == "control_changed":
            add_control(db, replay, fingerprint="new")
            store_rows(db, replay, control_fp="old")
        elif change == "control_appeared":
            add_control(db, replay, fingerprint="new")
            store_rows(db, replay, control_fp=None)
        elif change == "control_gone":
            store_rows(db, replay, control_fp="old")
        else:
            over = {"stamp": {"stamp": "old"}, "match": {"match_id": other.id}, "recipe": {"recipe": "other"},
                    "linked_at": {"linked_at": T + timedelta(hours=1)}}[change]
            store_rows(db, replay, **over)
        assert opener_sweep.pending_replay_ids(db, STAMP, 10, set()) == [replay.id]


def test_one_stale_row_among_current_ones_is_enough(factory):
    with factory() as db:
        replay = make_replay(db, "a")
        store_rows(db, replay, slot=0)
        store_rows(db, replay, slot=1, stamp="old")
        assert opener_sweep.pending_replay_ids(db, STAMP, 10, set()) == [replay.id]


def test_unlinked_and_matchless_replays_are_never_pending(factory):
    with factory() as db:
        make_replay(db, "a", status="unlinked")
        add_replay(db, None)
        assert opener_sweep.pending_replay_ids(db, STAMP, 10, set()) == []


def test_selection_is_newest_first_honours_skip_and_limit(factory):
    with factory() as db:
        ids = [make_replay(db, name).id for name in "abc"]
        assert opener_sweep.pending_replay_ids(db, STAMP, 10, set()) == ids[::-1]
        assert opener_sweep.pending_replay_ids(db, STAMP, 10, {ids[2]}) == [ids[1], ids[0]]
        assert opener_sweep.pending_replay_ids(db, STAMP, 2, set()) == ids[:0:-1]


# ------------------------------------------------------------------------------------------------ run_pass
@pytest.fixture
def faked(monkeypatch):
    """paint_and_stamp and replay_rows replaced; `raises` holds replay ids whose rows fail, `empty` those with none."""
    state = {"raises": set(), "empty": set(), "calls": []}
    monkeypatch.setattr(openers, "paint_and_stamp", lambda: ({}, {}, STAMP))

    def replay_rows(db, replay, painted, callouts, stamp):
        state["calls"].append(replay.id)
        assert stamp == STAMP
        if replay.id in state["raises"]:
            raise RuntimeError("boom")
        if replay.id in state["empty"]:
            return []
        return [opener_row(replay, slot=0), opener_row(replay, slot=1)]

    monkeypatch.setattr(openers, "replay_rows", replay_rows)
    return state


def run(factory, failed_until=None, **kw):
    kw.setdefault("paused", lambda: False)
    return opener_sweep.run_pass(factory, threading.Event(), {} if failed_until is None else failed_until, 0.0, **kw)


def stored(factory):
    with factory() as db:
        return sorted((r.replay_id, r.round_number, r.slot) for r in db.scalars(select(ReplayRoundOpener)))


def test_a_pass_writes_rows_and_a_second_pass_finds_nothing(factory, faked):
    with factory() as db:
        replay = make_replay(db, "a")
    counts = run(factory)
    assert counts == {"written": 1}
    assert stored(factory) == [(replay.id, 1, 0), (replay.id, 1, 1)]
    assert run(factory) == {}


def test_a_pass_replaces_the_replays_earlier_rows(factory, faked):
    with factory() as db:
        replay = make_replay(db, "a")
        store_rows(db, replay, round_number=3, slot=4, stamp="old")
        store_rows(db, replay, round_number=1, slot=0, stamp="old")
    assert run(factory) == {"written": 1}
    assert stored(factory) == [(replay.id, 1, 0), (replay.id, 1, 1)]
    with factory() as db:
        assert {r.stamp for r in db.scalars(select(ReplayRoundOpener))} == {STAMP}


def test_a_paused_pass_writes_nothing(factory, faked):
    with factory() as db:
        make_replay(db, "a")
    assert run(factory, paused=lambda: True) == {"paused": 1}
    assert stored(factory) == [] and faked["calls"] == []


def test_a_pause_after_the_first_replay_stops_there(factory, faked):
    with factory() as db:
        first = make_replay(db, "a")
        newest = make_replay(db, "b")
    answers = iter([False, False, True])
    counts = run(factory, paused=lambda: next(answers))
    assert counts == {"written": 1, "paused": 1}
    assert {row[0] for row in stored(factory)} == {newest.id} and faked["calls"] == [newest.id]
    assert first.id not in faked["calls"]


def test_a_failing_replay_cools_down_and_the_next_one_is_written(factory, faked):
    with factory() as db:
        older = make_replay(db, "a")
        newer = make_replay(db, "b")
    faked["raises"].add(newer.id)
    failed_until = {}
    counts = run(factory, failed_until)
    assert counts == {"failed": 1, "written": 1, "failed_ids": [newer.id]}
    assert failed_until == {newer.id: opener_sweep.RETRY_AFTER_S}
    assert {row[0] for row in stored(factory)} == {older.id}
    # not reselected while cooling down, selected again after the cooldown
    faked["calls"].clear()
    assert run(factory, failed_until) == {}
    assert faked["calls"] == []
    later = opener_sweep.run_pass(factory, threading.Event(), failed_until, opener_sweep.RETRY_AFTER_S + 1,
                                  paused=lambda: False)
    assert later["failed"] == 1 and faked["calls"] == [newer.id]


def test_a_failure_halfway_through_the_write_leaves_the_old_rows(factory, faked, monkeypatch):
    with factory() as db:
        replay = make_replay(db, "a")
        store_rows(db, replay, round_number=1, slot=0, stamp="old")

    def half(db, replay, painted, callouts, stamp):
        return [opener_row(replay, slot=0), opener_row(replay, slot=0)]  # duplicate key: the insert fails

    monkeypatch.setattr(openers, "replay_rows", half)
    assert run(factory)["failed"] == 1
    with factory() as db:
        assert [r.stamp for r in db.scalars(select(ReplayRoundOpener))] == ["old"]


def test_no_rows_skips_with_cooldown(factory, faked):
    with factory() as db:
        replay = make_replay(db, "a")
    faked["empty"].add(replay.id)
    failed_until = {}
    assert run(factory, failed_until) == {"skipped": 1}
    assert failed_until == {replay.id: opener_sweep.RETRY_AFTER_S}
    assert stored(factory) == []
    assert run(factory, failed_until) == {}


def test_a_skipped_replay_loses_its_old_rows(factory, faked):
    with factory() as db:
        replay = make_replay(db, "a")
        store_rows(db, replay, stamp="old")
    faked["empty"].add(replay.id)
    assert run(factory) == {"skipped": 1}
    assert stored(factory) == []


def test_a_stop_signal_ends_the_pass(factory, faked):
    with factory() as db:
        make_replay(db, "a")
    stop = threading.Event()
    stop.set()
    assert opener_sweep.run_pass(factory, stop, {}, 0.0, paused=lambda: False) == {}
    assert faked["calls"] == []


# ------------------------------------------------------------------------------------------------ run_forever
@pytest.fixture
def health_calls(monkeypatch):
    calls = []
    for name in ("register", "beat", "loop_ok", "loop_failed", "unregister"):
        monkeypatch.setattr(site_health, name, lambda *a, _n=name, **k: calls.append((_n, a)))
    return calls


def drive_forever(monkeypatch, result):
    stop = threading.Event()

    def fake(*args, **kwargs):
        stop.set()
        return result

    monkeypatch.setattr(opener_sweep, "run_pass", fake)
    opener_sweep.run_forever(None, stop, every_s=0, first_delay_s=0)


def test_a_pass_with_a_failure_reports_the_replay_id(monkeypatch, health_calls):
    drive_forever(monkeypatch, {"failed": 1, "failed_ids": [41]})
    [(_, args)] = [c for c in health_calls if c[0] == "loop_failed"]
    assert args[0] == "openers" and "41" in str(args[1]) and "openers failed for replays" in str(args[1])
    assert not [c for c in health_calls if c[0] == "loop_ok"]


def drive_passes(monkeypatch, results):
    """run_forever over several passes; each result is a counts dict, or a callable(failed_until) -> counts."""
    stop = threading.Event()
    queue = list(results)
    seen = {}

    def fake(session_factory, stop_event, failed_until, now, **kwargs):
        seen["failed_until"] = failed_until
        step = queue.pop(0)
        if not queue:
            stop.set()
        return step(failed_until) if callable(step) else step

    monkeypatch.setattr(opener_sweep, "run_pass", fake)
    opener_sweep.run_forever(None, stop, every_s=0, first_delay_s=0)


def names(health_calls):
    return [c[0] for c in health_calls if c[0] in ("loop_ok", "loop_failed")]


def test_a_clean_pass_while_the_failed_replay_cools_down_does_not_resolve_the_row(monkeypatch, health_calls):
    def fail(failed_until):
        failed_until[41] = 10 ** 9
        return {"failed": 1, "failed_ids": [41]}

    def clean(failed_until):
        return {"written": 1}  # 41 is still cooling down, so it is not selected
    drive_passes(monkeypatch, [fail, clean, clean])
    assert names(health_calls) == ["loop_failed", "loop_failed", "loop_failed"]
    last = [c for c in health_calls if c[0] == "loop_failed"][-1]
    assert "41" in str(last[1][1])


def test_the_row_resolves_when_the_failed_replay_is_gone_from_the_cooldown(monkeypatch, health_calls):
    def fail(failed_until):
        failed_until[41] = 10 ** 9
        return {"failed": 1, "failed_ids": [41]}

    def rebuilt(failed_until):
        failed_until.pop(41, None)  # its cooldown ended and it then succeeded
        return {"written": 1}
    drive_passes(monkeypatch, [fail, rebuilt])
    assert names(health_calls) == ["loop_failed", "loop_ok"]


def test_a_skipped_replay_cooling_down_does_not_hold_the_failure_row(monkeypatch, health_calls):
    def fail(failed_until):
        failed_until[41] = 10 ** 9
        return {"failed": 1, "failed_ids": [41]}

    def skipped_other(failed_until):
        failed_until[42] = 10 ** 9  # "skipped" cooldown, not a failure
        failed_until.pop(41, None)
        return {"skipped": 1}
    drive_passes(monkeypatch, [fail, skipped_other])
    assert names(health_calls) == ["loop_failed", "loop_ok"]


def test_a_skipped_replay_alone_reports_ok(monkeypatch, health_calls):
    def skipped(failed_until):
        failed_until[42] = 10 ** 9
        return {"skipped": 1}
    drive_passes(monkeypatch, [skipped, {"written": 1}])
    assert names(health_calls) == ["loop_ok", "loop_ok"]


def test_a_clean_pass_reports_ok(monkeypatch, health_calls):
    drive_forever(monkeypatch, {"written": 2})
    assert [c for c in health_calls if c[0] == "loop_ok"] == [("loop_ok", ("openers",))]
    assert not [c for c in health_calls if c[0] == "loop_failed"]


# ------------------------------------------------------------------------------------------------ start, cascade
def test_demo_mode_starts_no_thread(monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", True)
    thread = Mock()
    monkeypatch.setattr(threading, "Thread", thread)
    assert opener_sweep.start(object()) is None
    thread.assert_not_called()


def test_constants():
    assert (opener_sweep.LOOP_NAME, opener_sweep.CYCLE_S, opener_sweep.FIRST_DELAY_S, opener_sweep.PER_PASS,
            opener_sweep.RETRY_AFTER_S) == ("openers", 60, 90, 10, 6 * 3600)


def test_deleting_a_replay_removes_its_rows(factory):
    with factory() as db:
        assert db.execute(text("PRAGMA foreign_keys")).scalar() == 1
        replay = make_replay(db, "a")
        store_rows(db, replay)
        db.delete(replay)
        db.commit()
        assert db.scalars(select(ReplayRoundOpener)).all() == []


def test_deleting_a_match_removes_its_rows(factory):
    with factory() as db:
        replay = make_replay(db, "a")
        store_rows(db, replay)
        db.execute(text("DELETE FROM rounds"))
        db.execute(text("DELETE FROM matches"))
        db.commit()
        assert db.scalars(select(ReplayRoundOpener)).all() == []
