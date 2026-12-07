"""Stored replay errors: SQLite and synthetic identities only, no worker or network."""

import importlib
import inspect
import io
import json
import re
import sys
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import numpy as np
import pytest
from sqlalchemy import event

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_control_store import db, factory, linked, put_row  # noqa: E402,F401
from test_gaps_task import _gap_run  # noqa: E402
from test_replay_store import condensed  # noqa: E402,F401

from app.config import settings
from app.models import Player
from app.models.replay import (ControlHeight, Replay, ReplayPlayer, ReplayRound, ReplayRoundControl, ReplayRoundGapRun,
                               ReplayRoundMoments, ReplayRoundUtil, ReplayUpload)
from app.models.replay_postplant import ReplayRoundPostplant
from app.models.site_events import SiteEvent
from app.replays import contract
from app.services import control_heights as ch, replay_progress as progress
from app.services.replay_progress import uploads, cf, replay_control, replay_gaps, STEPS, _LABELS
from app.services.replay_util import Freshness

STAMP = datetime(2026, 10, 30, 12, tzinfo=timezone.utc)
KEYS = ["page_error", "slow_page", "loop_failed", "loop_quiet", "forced_deploy", "util_build_failed", "util_build_stale",
        "worker_overrun", "worker_refused", "warm_vanished", "search_index_failed", "unscored_match", "kill_impact_missing", "map_pool_note", "map_layout_walls", "agent_unsupported",
        "held_ability_unnamed",
        "cache_fallback", "box_conflict", "control_unsupported", "control_failed", "gaps_failed", "moments_failed", "util_failed", "postplant_failed",
        "heights_rejected", "heights_out_of_tries", "given_up", "held", "upload_failed", "upload_held",
        "store_failed", "ack_missing", "stuck", "unlinked", "needs_a_person", "feature_failed", "trip_too_long"]
FIELDS = {"map", "match", "round", "t", "agent", "figures", "link", "error", "revision", "reproduce"}
RECORD = {"match": "0a9ab548-718b-41ee-94ce-db25fd430bf8", "round": 1, "slot": 5,
          "t0": 1.648, "t1": 5.528, "z": 2.0, "px": [774, 414],
          "candidates": [[15, [2.4], 0.58], [16, []]]}


@pytest.fixture
def errors(db, monkeypatch):
    ReplayUpload.__table__.create(db.get_bind(), checkfirst=True)
    module = importlib.import_module("app.services.replay_errors")
    loader = module.retired_upload_ids
    loader.cache_clear()
    monkeypatch.setattr(module, "now", lambda: STAMP)
    monkeypatch.setattr(module, "_cached", None)
    monkeypatch.setattr(module, "_verification_results", {}, raising=False)
    monkeypatch.setattr(module, "_verification_started", False, raising=False)
    monkeypatch.setattr(module, "_verification_running", False, raising=False)
    monkeypatch.setattr(module, "_verification_pending", False, raising=False)
    monkeypatch.setattr(module, "_verification_progress", (0, 0), raising=False)
    monkeypatch.setattr(module, "_digests", {}, raising=False)
    monkeypatch.setattr(module, "_kill_impact_results", {}, raising=False)
    monkeypatch.setattr(module, "_kill_impact_checked_at", None, raising=False)
    monkeypatch.setattr(module, "_util_values_current", None, raising=False)
    monkeypatch.setattr(module, "_util_checked_at", None, raising=False)
    monkeypatch.setattr(module, "_util_oldest_current", None, raising=False)
    monkeypatch.setattr(module, "_real_start_verification", getattr(module, "_start_verification", None), raising=False)
    # Ordinary inventory tests never start a real verifier/child.
    monkeypatch.setattr(module, "_start_verification", lambda: None, raising=False)
    ch._BOX_CONFLICTS.clear()
    yield module
    loader.cache_clear()
    ch._BOX_CONFLICTS.clear()


def kind(errors, db, key):
    body = errors.compute(db)
    assert [k["key"] for k in body["kinds"]] == KEYS
    assert datetime.fromisoformat(body["checked_at"]).tzinfo is not None
    return next(k for k in body["kinds"] if k["key"] == key)


def one(errors, db, key):
    found = kind(errors, db, key)
    assert found["count"] == 1
    [row] = found["rows"]
    assert set(row) == FIELDS
    assert row["reproduce"] and isinstance(row["figures"], dict)
    assert row["link"].startswith("https://valowithfriendstracker.onrender.com/replays/")
    return row


@pytest.fixture
def event_kind(errors, monkeypatch):
    # test_event stands in for page events, so these tests see one synthetic Pages kind.
    monkeypatch.setattr(errors, "KINDS", tuple(k for k in errors.KINDS if k[0] not in {"page_error", "slow_page"})
                        + (("test_event", "Test events"),))
    monkeypatch.setattr(errors, "GROUPS", {**{k: v for k, v in errors.GROUPS.items()
                                             if k not in {"page_error", "slow_page"}},
                                           "test_event": "Pages"})
    monkeypatch.setattr(errors, "EVENT_KINDS", (errors.EVENT_KINDS - {"page_error", "slow_page"}) | {"test_event"})
    return errors


@pytest.fixture
def stored_events(event_kind, db):
    db.add_all([
        SiteEvent(kind="test_event", key="GET /players/{player_id}",
                  error="Traceback (most recent call last):\n  ...\nValueError: synthetic",
                  context={"path": "/players/12", "status": 500}, count=3,
                  first_seen=STAMP - timedelta(hours=5), last_seen=STAMP - timedelta(minutes=2)),
        SiteEvent(kind="test_event", key="older", error="synthetic older", context=None, count=1,
                  first_seen=STAMP - timedelta(days=1), last_seen=STAMP - timedelta(hours=1)),
        SiteEvent(kind="unknown", key="ignored", error="unknown synthetic", context={}, count=1,
                  first_seen=STAMP, last_seen=STAMP),
    ])
    db.commit()
    return event_kind


def test_kind_groups_are_complete(errors):
    assert errors.GROUP_ORDER == ("Pages", "Background work", "Data", "Replays")
    assert set(dict(errors.KINDS)) <= errors.GROUPS.keys()
    assert set(errors.GROUPS.values()) <= set(errors.GROUP_ORDER)
    assert errors.EVENT_KINDS <= set(dict(errors.KINDS))


def test_every_recorded_kind_has_a_card_entry(errors):
    from app.services import site_health

    assert set(dict(errors.KINDS)) == site_health.KNOWN_KINDS
    assert "control_unsupported" not in site_health.RECORDED_KINDS | errors.EVENT_KINDS | errors.LIVE_KINDS


@pytest.mark.parametrize(("key", "group"), [
    ("cache_fallback", "Data"), ("worker_overrun", "Background work"),
    ("worker_refused", "Background work"), ("slow_page", "Pages"),
    ("warm_vanished", "Background work"),
    ("map_layout_walls", "Data"), ("agent_unsupported", "Data"),
])
def test_recorded_kind_groups(errors, key, group):
    assert errors.GROUPS[key] == group


@pytest.mark.parametrize("event_kind", ["worker_refused", "worker_overrun", "cache_fallback", "slow_page", "map_layout_walls", "agent_unsupported"])
def test_recorded_worker_cache_and_page_events_reach_collect(errors, db, event_kind):
    db.add(SiteEvent(kind=event_kind, key="synthetic", error="synthetic failure", context={"times": 2},
                     count=2, first_seen=STAMP - timedelta(hours=1), last_seen=STAMP))
    db.commit()
    [row] = errors.collect(db)[event_kind]
    assert row["kind"] == event_kind and row["key"] == "synthetic" and row["count"] == 2
    assert row["first_seen"] == (STAMP - timedelta(hours=1)).isoformat()
    assert row["last_seen"] == STAMP.isoformat() and row["context"] == {"times": 2}


@pytest.mark.parametrize("live_identity", [None, "Bind:h:|", "Ascent:h:|"])
def test_stored_warm_cache_history_is_listed_beside_the_live_row(errors, db, live_identity):
    # B18: the live row (this worker process's count) and the stored history (first and last seen) both show.
    from app.services.replay_control_remote import Live

    identity = "Ascent:h:|"
    db.add(SiteEvent(kind="warm_vanished", key=identity, error="synthetic loss",
                     context={"times": 3, "map": "Ascent"}, count=2,
                     first_seen=STAMP - timedelta(hours=1), last_seen=STAMP))
    db.commit()
    live = None if live_identity is None else Live(100, (), (), (), (), warm_vanished=((live_identity, 4),))
    rows = errors.collect(db, live)["warm_vanished"]
    assert len(rows) == (1 if live_identity is None else 2)
    [row] = [row for row in rows if row.get("context") == {"times": 3, "map": "Ascent"}]
    assert row["kind"] == "warm_vanished" and row["count"] == 2 and row["key"] == identity
    assert row["context"] == {"times": 3, "map": "Ascent"}
    assert row["first_seen"] == (STAMP - timedelta(hours=1)).isoformat()
    assert row["last_seen"] == STAMP.isoformat()
    if live_identity is not None:
        [live_row] = [row for row in rows if row.get("context") != {"times": 3, "map": "Ascent"}]
        assert live_row["figures"] == {"identity": live_identity, "times": 4}
    result = errors.compute(db, live)
    assert identity in errors.prompt(result, "warm_vanished")


def _quiet_loop(name="control-dispatch", registered=None):
    from app.services import site_health

    site_health.register(name, 300)
    site_health._loops[name]["registered"] = registered or STAMP - timedelta(hours=3)


def test_loop_events_are_listed_under_background_work(errors, db):
    db.add(SiteEvent(kind="loop_failed", key="reparse_pass", error="Boom: x", context={"traceback": ["a"]},
                     count=3, first_seen=STAMP - timedelta(hours=2), last_seen=STAMP - timedelta(minutes=1)))
    db.commit()
    _quiet_loop()
    body = errors.compute(db)
    failed = next(k for k in body["kinds"] if k["key"] == "loop_failed")
    quiet = next(k for k in body["kinds"] if k["key"] == "loop_quiet")
    assert (failed["group"], failed["shape"], failed["count"]) == ("Background work", "event", 1)
    assert (quiet["group"], quiet["shape"], quiet["count"]) == ("Background work", "event", 1)
    [row] = quiet["rows"]
    assert row["key"] == "control-dispatch" and row["count"] == 1
    assert row["error"].startswith("never finished a pass since ")
    assert row["last_seen"] == STAMP.isoformat()
    text = errors.prompt(body, "loop_quiet")
    assert "control-dispatch" in text and "site_events" not in text


def test_loop_quiet_with_a_finished_pass_and_in_pass(errors, db):
    from app.services import site_health

    _quiet_loop()
    site_health._loops["control-dispatch"]["beats"] = {"end": STAMP - timedelta(hours=2),
                                                       "start": STAMP - timedelta(hours=1)}
    [row] = next(k for k in errors.compute(db)["kinds"] if k["key"] == "loop_quiet")["rows"]
    assert row["error"].startswith("last finished a pass at ") and "; in a pass since " in row["error"]
    assert row["first_seen"] == (STAMP - timedelta(hours=2)).isoformat()


def test_loop_quiet_not_listed_in_demo(errors, db, monkeypatch):
    _quiet_loop()
    monkeypatch.setattr(settings, "demo_mode", True)
    body = errors.compute(db)
    assert next(k for k in body["kinds"] if k["key"] == "loop_quiet")["rows"] == []


def _stale_util(db):
    from app.models.replay import UtilModel

    UtilModel.__table__.create(db.get_bind(), checkfirst=True)
    db.add(UtilModel(name="values", version=1, key="k", data={}, computed_at=STAMP - timedelta(hours=9)))
    db.add(ReplayRoundUtil(replay_id=1, round_number=1, status="ok", fingerprint="f",
                           gaps_revision=replay_gaps.GAPS_REVISION, computed_at=STAMP - timedelta(hours=8)))
    db.commit()


def test_util_build_events_are_listed_under_background_work(errors, db):
    _stale_util(db)
    db.add(SiteEvent(kind="util_build_failed", key="build", error="RuntimeError: boom", context=None, count=1,
                     first_seen=STAMP - timedelta(hours=1), last_seen=STAMP - timedelta(hours=1)))
    db.commit()
    body = errors.compute(db)
    failed = next(k for k in body["kinds"] if k["key"] == "util_build_failed")
    stale = next(k for k in body["kinds"] if k["key"] == "util_build_stale")
    assert (failed["group"], failed["count"]) == ("Background work", 1)
    assert (stale["group"], stale["count"]) == ("Background work", 1)
    [row] = stale["rows"]
    assert row["key"] == "values" and row["reproduce"].startswith("live: ")
    assert row["last_seen"] == STAMP.isoformat()


def test_util_build_events_not_listed_in_demo(errors, db, monkeypatch):
    _stale_util(db)
    db.add(SiteEvent(kind="util_build_failed", key="build", error="x", context=None, count=1,
                     first_seen=STAMP, last_seen=STAMP))
    db.commit()
    monkeypatch.setattr(settings, "demo_mode", True)
    body = errors.compute(db)
    for key in ("util_build_failed", "util_build_stale"):
        assert next(k for k in body["kinds"] if k["key"] == key)["rows"] == []


def test_page_error_events_are_listed_under_pages(errors, db):
    db.add(SiteEvent(kind="page_error", key="GET /players/{display_name}", error="ValueError: synthetic",
                     context={"type": "ValueError", "traceback": "Traceback ...\nValueError: synthetic",
                              "path": "/players/x", "logged_in": False}, count=2,
                     first_seen=STAMP - timedelta(hours=2), last_seen=STAMP - timedelta(minutes=1)))
    db.commit()
    body = errors.compute(db)
    found = next(k for k in body["kinds"] if k["key"] == "page_error")
    assert found["label"] == "Pages that crashed" and found["count"] == 1
    assert errors.GROUPS["page_error"] == "Pages" and "page_error" in errors.EVENT_KINDS
    assert (found["group"], found["shape"]) == ("Pages", "event")
    [row] = found["rows"]
    assert (row["key"], row["count"], row["error"]) == ("GET /players/{display_name}", 2, "ValueError: synthetic")
    assert row["context"]["type"] == "ValueError"


def test_slow_page_events_are_listed_under_pages(errors, db):
    context = {"slowest_s": 8, "slowest_path": "/matches/2", "n": 2,
               "last": [{"s": 6, "path": "/matches/1"}, {"s": 8, "path": "/matches/2"}]}
    db.add(SiteEvent(kind="slow_page", key="/matches/{external_id}", context=context, count=2,
                     first_seen=STAMP - timedelta(hours=2), last_seen=STAMP - timedelta(minutes=1)))
    db.commit()
    found = kind(errors, db, "slow_page")
    assert (found["label"], found["group"], found["shape"], found["count"]) == (
        "Slow page loads", "Pages", "event", 1)
    [row] = found["rows"]
    assert (row["key"], row["count"], row["context"]) == ("/matches/{external_id}", 2, context)


def test_held_ability_events_the_table_now_names_are_not_listed(errors, db):
    # Each stored replay keeps its event until it is condensed again; once the table names everything an event
    # lists, the card stops showing it (2026-12-06: Chamber's "gun Tour de Force" and Deadlock's items).
    for key, names in [("a", ["gun Tour de Force"]), ("b", ["Cable C/NetToss", "Cable X/FishingHook"]),
                       ("c", ["gun Tour de Force", "Wraith C/Unheard"])]:
        db.add(SiteEvent(kind="held_ability_unnamed", key=key, count=1, error=f"{len(names)} held abilities",
                         context={"names": names, "replay_id": 1}, first_seen=STAMP, last_seen=STAMP))
    db.commit()
    found = kind(errors, db, "held_ability_unnamed")
    assert [row["key"] for row in found["rows"]] == ["c"]


def test_event_rows_are_grouped_sorted_and_read_once(stored_events, db):
    errors = stored_events
    queries = []
    def record(conn, cursor, statement, parameters, context, many):
        if "site_events" in statement.lower():
            queries.append(statement.lower())
    event.listen(db.get_bind(), "before_cursor_execute", record)
    try:
        body = errors.compute(db)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", record)
    entry = body["kinds"][0]
    assert (entry["key"], entry["group"], entry["shape"], entry["count"]) == (
        "test_event", "Pages", "event", 2)
    assert [row["key"] for row in entry["rows"]] == ["GET /players/{player_id}", "older"]
    newest, older = entry["rows"]
    assert set(newest) == {"kind", "key", "count", "first_seen", "last_seen", "error", "context",
                           "link", "reproduce"}
    assert newest["count"] == 3
    assert newest["first_seen"] == (STAMP - timedelta(hours=5)).isoformat()
    assert newest["last_seen"] == (STAMP - timedelta(minutes=2)).isoformat()
    assert newest["context"] == {"path": "/players/12", "status": 500}
    assert newest["link"] == f"{errors.SITE}/replays/upload"
    assert newest["reproduce"] == errors._inventory_command()
    assert older["context"] == {}
    assert [entry["key"] for entry in body["kinds"][1:]] == [
        key for key in KEYS if key not in {"page_error", "slow_page"}]
    background = ("loop_", "util_build_", "worker_", "warm_", "forced_", "search_index_")
    data = ("unscored_", "kill_impact_", "map_pool_", "map_layout_", "cache_", "agent_", "held_ability_")
    assert all(entry["shape"] == "replay" and entry["group"] == "Replays"
               for entry in body["kinds"][1:] if not entry["key"].startswith(background + data + ("trip_",)))
    trip = next(entry for entry in body["kinds"][1:] if entry["key"] == "trip_too_long")
    assert (trip["shape"], trip["group"]) == ("event", "Replays")
    assert all(entry["shape"] == "event" and entry["group"] == "Background work"
               for entry in body["kinds"][1:] if entry["key"].startswith(background))
    assert all(entry["shape"] == "event" and entry["group"] == "Data"
               for entry in body["kinds"][1:] if entry["key"].startswith(data))
    assert "unknown" not in json.dumps(body) and "ignored" not in json.dumps(body)
    event_queries = [q for q in queries if "site_events" in q]
    assert len(event_queries) == 1 and event_queries[0].startswith("select ")
    selected = event_queries[0].replace('"', "")      # SQLite quotes the reserved word key
    assert all(f"site_events.{column}" in selected for column in (
        "kind", "key", "count", "first_seen", "last_seen", "error", "context"))


def test_event_row_copies_nested_context_and_accepts_overrides(errors):
    context = {"nested": {"items": ["synthetic"]}}
    row = errors._event_row(kind="test_event", key="synthetic", count=1, first_seen=STAMP,
                            last_seen=STAMP, error="synthetic", context=context,
                            link="/synthetic", reproduce="synthetic command")
    context["nested"]["items"].append("changed")
    assert row["context"] == {"nested": {"items": ["synthetic"]}}
    assert row["link"] == "/synthetic" and row["reproduce"] == "synthetic command"


def test_event_prompt_and_remaining_query_share_budget(stored_events, db):
    errors = stored_events
    db.add_all([SiteEvent(kind="test_event", key=f"rest-{i:03}", count=1, error="synthetic",
                          context={}, first_seen=STAMP, last_seen=STAMP - timedelta(days=2))
                for i in reversed(range(199))])
    db.commit()
    body = errors.compute(db, limit=None)
    text = errors.prompt(body)
    assert text.startswith("Investigate site health problems that need a human.\n")
    for line in ("kind: test_event", "key: GET /players/{player_id}", "count: 3",
                 f"first_seen: {(STAMP - timedelta(hours=5)).isoformat()}",
                 f"last_seen: {(STAMP - timedelta(minutes=2)).isoformat()}",
                 'context: {"path": "/players/12", "status": 500}',
                 "error: Traceback (most recent call last):\n  ...\nValueError: synthetic",
                 f"link: {errors.SITE}/replays/upload", f"reproduce: {errors._inventory_command()}"):
        assert line in text
    assert text.count("\nkind: test_event") == 200
    assert "1 more. List the rest read-only:" in text
    assert ("SELECT kind, key, count, first_seen, last_seen, error, context FROM site_events "
            "WHERE kind = 'test_event' AND key IN ('rest-198') ORDER BY last_seen DESC;") in text
    assert "\nmap:" not in text and "\nrevision:" not in text
    assert errors.prompt(body, "test_event") == text


def test_event_rest_query_quotes_values(event_kind):
    assert event_kind._rest_query("test_event", [{"key": "synthetic's key"}]) == (
        "SELECT kind, key, count, first_seen, last_seen, error, context FROM site_events "
        "WHERE kind = 'test_event' AND key IN ('synthetic''s key') ORDER BY last_seen DESC;")


@pytest.mark.parametrize("kind, table", [("unscored_match", "FROM matches"), ("kill_impact_missing", "FROM replays"),
                                         ("map_pool_note", "FROM map_pool_patch_notes"),
                                         ("util_build_stale", "FROM util_model")])
def test_checked_kinds_rest_query_reads_their_own_tables(errors, kind, table):
    # B19: checked kinds are never in site_events, so their "rest" query reads the table the check reads.
    query = errors._rest_query(kind, [{"key": "1"}])
    assert table in query and "FROM site_events" not in query and query.startswith("(checked live")


def test_demo_event_kind_never_reads_db_even_with_warm_cache(stored_events, db, monkeypatch):
    errors = stored_events
    errors.cached(db, now=100)
    monkeypatch.setattr(settings, "demo_mode", True)
    class NoDB:
        def execute(self, *args):
            pytest.fail("demo execute")
        def query(self, *args):
            pytest.fail("demo query")
    for body in (errors.compute(NoDB()), errors.cached(NoDB(), now=101)):
        assert body["kinds"][0]["key"] == "test_event"
        assert len(body["kinds"]) == len(errors.KINDS)
        assert all(entry["count"] == 0 and entry["rows"] == [] for entry in body["kinds"])


def test_missing_event_table_keeps_replay_evidence(event_kind, db, monkeypatch, caplog):
    upload(db, status="failed", error="synthetic replay failure")
    SiteEvent.__table__.drop(db.get_bind())
    rollbacks = []
    original = db.rollback
    def rollback():
        rollbacks.append(True)
        original()
    monkeypatch.setattr(db, "rollback", rollback)
    body = event_kind.compute(db)
    assert body["kinds"][0]["count"] == 0
    entry = next(entry for entry in body["kinds"] if entry["key"] == "upload_failed")
    assert entry["count"] == 1 and entry["rows"][0]["error"] == "synthetic replay failure"
    assert rollbacks == [True]
    assert any(record.levelname == "WARNING" and "site_events" in record.message for record in caplog.records)


def upload(db, i=1, **kwargs):
    row = ReplayUpload(id=str(UUID(int=i)), status="failed", created_at=STAMP - timedelta(hours=2),
                       error="Synthetic upload error", size_bytes=123, worker_job_id="synthetic-job")
    for key, value in kwargs.items():
        setattr(row, key, value)
    db.add(row)
    db.commit()
    return row


def asset(records):
    out = io.BytesIO()
    np.savez(out, meta=np.frombuffer(json.dumps({"box_conflicts": records}).encode(), np.uint8))
    return out.getvalue()


def height(db, map_name="Ascent", **kwargs):
    row = ControlHeight(map_name=map_name, digest="synthetic", asset=asset([]),
                        report={"ready": False, "not_ready": ["synthetic reason"],
                                "supported_cells": 0, "walkable_cells": 1,
                                "kill_lines": {"passes": True}, "must_block": {"passes": True}},
                        match_uuids=[], rules={"revision": 9}, inputs={}, inputs_sha="synthetic",
                        status="rejected", built_at=STAMP)
    for key, value in kwargs.items():
        setattr(row, key, value)
    db.add(row)
    db.commit()
    return row


def test_real_shaped_box_conflict_and_shared_copy_cache(errors, db, linked, monkeypatch):
    linked.match_uuid = RECORD["match"]
    db.commit()
    height(db, linked.map_name, asset=asset([RECORD]), status="active")
    wanted_agent = db.get(ReplayPlayer, (linked.id, 5)).agent
    row = one(errors, db, "box_conflict")
    assert row["match"] == RECORD["match"] and row["agent"] == wanted_agent
    assert row["round"] == 1 and row["t"] == 1.648
    assert row["figures"] == {"z": 2.0, "px": [774, 414], "slot": 5, "t1": 5.528,
                              "candidates": [{"piece": 15, "tops": [2.4], "dist_m": 0.58},
                                             {"piece": 16, "tops": [], "dist_m": None}]}
    assert row["link"].endswith(f'{RECORD["match"]}?round=1&t=1.648')
    assert row["revision"] == {"heights_revision": 9, "built_at": STAMP.isoformat()}
    assert row["reproduce"].endswith(
        f'control_heights.py export --map {linked.map_name} --out "$TEMP/{linked.map_name}_heights.npz"')
    assert [(map_name, record) for map_name, _, _, record in ch.all_box_conflicts(db)] == [(linked.map_name, RECORD)]
    monkeypatch.setattr(ch, "asset_bytes", lambda *args: pytest.fail("cached asset reread"))
    all_rows = ch.all_box_conflicts(db)
    all_rows[0][1]["revision"] = 99
    all_rows[0][3]["z"] = 99
    assert ch.all_box_conflicts(db)[0][1]["revision"] == 9
    assert ch.all_box_conflicts(db)[0][3] == RECORD


@pytest.mark.parametrize("suffix", ["", "; reparse this recording"])
def test_unsupported_failure_is_listed_once_without_manual_work_or_staleness(errors, db, linked, suffix):
    put_row(db, linked, 1, status="failed")
    stored = db.get(ReplayRoundControl, (linked.id, 1))
    stored.error = "features_source_unavailable: unverified opening/default state in active feature timeline" + suffix
    db.commit()
    row = one(errors, db, "control_unsupported")
    assert row["error"] == stored.error and row["round"] == 1
    assert row["revision"]["control_revision"] == stored.control_revision
    assert kind(errors, db, "control_unsupported")["note"] is None
    assert kind(errors, db, "control_failed")["count"] == 0
    assert kind(errors, db, "control_failed")["note"] is None
    assert kind(errors, db, "needs_a_person")["count"] == 0
    assert "replay_round_control" in errors._rest_query("control_unsupported", [row])


@pytest.mark.parametrize("key,model", [("control_failed", ReplayRoundControl), ("gaps_failed", ReplayRoundGapRun)])
def test_current_and_stale_round_failures(errors, factory, db, linked, key, model):
    if key == "control_failed":
        put_row(db, linked, 1, status="failed")
        put_row(db, linked, 2, status="failed", fingerprint="old")
    else:
        put_row(db, linked, 1)
        put_row(db, linked, 2)
        _gap_run(factory, linked, 1, status="failed")
        _gap_run(factory, linked, 2, status="failed", fingerprint="old")
    db.expire_all()
    stored = db.get(model, (linked.id, 1))
    row = one(errors, db, key)
    assert row["round"] == 1 and row["error"] == stored.error
    revision = "control_revision" if key == "control_failed" else "gaps_revision"
    assert row["revision"][revision] == getattr(stored, revision)
    assert row["revision"]["computed_at"]
    assert kind(errors, db, key)["note"] == "1 failed rows from older rules: the worker will retry them"


@pytest.mark.parametrize("key", ["control_failed", "gaps_failed"])
def test_failures_behind_an_earlier_step_are_counted_not_listed(errors, factory, db, linked, key):
    # Probe W9a: 21 live failed control rows sat behind a re-parse, neither listed nor counted.
    put_row(db, linked, 1, status="failed" if key == "control_failed" else "ok")
    if key == "gaps_failed":
        _gap_run(factory, linked, 1, status="failed")
    linked.recipe, linked.source = "000000000000.c9.f1.000000000", "upload"
    db.commit()
    found = kind(errors, db, key)
    assert found["count"] == 0
    assert found["note"] == "1 failed rows from older rules: the worker will retry them"


@pytest.mark.parametrize("key", ["control_unsupported", "control_failed", "gaps_failed"])
def test_failures_behind_a_local_reingest_promise_no_worker_retry(errors, factory, db, linked, key):
    # Branch review B4: a local replay on an older condenser waits for its owner, not for the worker.
    put_row(db, linked, 1, status="ok" if key == "gaps_failed" else "failed")
    if key == "gaps_failed":
        _gap_run(factory, linked, 1, status="failed")
    if key == "control_unsupported":
        stored = db.get(ReplayRoundControl, (linked.id, 1))
        stored.error = "features_source_unavailable: unverified opening/default state in active feature timeline"
    linked.recipe, linked.source = "000000000000.c9.f1.000000000", "local"
    db.commit()
    found = kind(errors, db, key)
    assert found["count"] == 0
    assert found["note"] == "1 failed rows wait behind an earlier step that needs a person"


def test_old_gap_failure_behind_an_unsupported_round_does_not_wait_on_a_person(errors, factory, db, linked):
    # Round two R2-4: control replaced by an unsupported failure, an older failed gap run still stored.
    put_row(db, linked, 1, status="failed")
    _gap_run(factory, linked, 1, status="failed")
    stored = db.get(ReplayRoundControl, (linked.id, 1))
    stored.error = "features_source_unavailable: unverified opening/default state in active feature timeline"
    db.commit()
    assert kind(errors, db, "control_unsupported")["count"] == 1
    gaps = kind(errors, db, "gaps_failed")
    assert gaps["count"] == 0
    assert gaps["note"] == "1 older failed rows sit behind a round map control doesn't support"
    assert kind(errors, db, "needs_a_person")["count"] == 0


@pytest.mark.parametrize("key,model", [("moments_failed", ReplayRoundMoments), ("util_failed", ReplayRoundUtil),
                                         ("postplant_failed", ReplayRoundPostplant)])
def test_moments_and_util_behind_an_unsupported_round_promise_no_retry(errors, db, linked, key, model):
    # Round three R3-2: the gap planner needs a current successful control row, so nothing retries these.
    put_row(db, linked, 1, status="failed")
    stored = db.get(ReplayRoundControl, (linked.id, 1))
    stored.error = "features_source_unavailable: unverified opening/default state in active feature timeline"
    from app.services import replay_gaps
    db.add(model(replay_id=linked.id, round_number=1, status="failed", fingerprint="old",
                 gaps_revision=replay_gaps.GAPS_REVISION, error="Synthetic computation error", computed_at=STAMP))
    db.commit()
    found = kind(errors, db, key)
    assert found["count"] == 0
    assert found["note"] == "1 older failed rows sit behind a round map control doesn't support"


@pytest.mark.parametrize("key,model", [("moments_failed", ReplayRoundMoments), ("util_failed", ReplayRoundUtil),
                                         ("postplant_failed", ReplayRoundPostplant)])
def test_moments_and_util_use_util_freshness(errors, db, linked, key, model):
    from app.services import replay_gaps
    fresh = Freshness(db)
    for n, fingerprint, revision in [(1, fresh.expected(linked, 1), replay_gaps.GAPS_REVISION),
                                     (2, "old", replay_gaps.GAPS_REVISION),
                                     (3, fresh.expected(linked, 3), replay_gaps.GAPS_REVISION - 1)]:
        db.add(model(replay_id=linked.id, round_number=n, status="failed", fingerprint=fingerprint,
                     gaps_revision=revision, error="Synthetic computation error", computed_at=STAMP))
    db.commit()
    row = one(errors, db, key)
    assert row["round"] == 1 and row["error"] == "Synthetic computation error"
    assert row["revision"] == {"gaps_revision": replay_gaps.GAPS_REVISION, "computed_at": STAMP.isoformat()}
    assert kind(errors, db, key)["note"] == "2 failed rows from older rules: the worker will retry them"


def test_only_newest_height_rejection_counts(errors, db):
    height(db)
    row = one(errors, db, "heights_rejected")
    assert row["match"] is None and row["round"] is None and row["t"] is None
    assert row["figures"] == {"reasons": ["synthetic reason"], "digest": "synthetic", "inputs_sha": "synthetic"}
    height(db, status="superseded")  # same time: id breaks the tie
    assert kind(errors, db, "heights_rejected")["count"] == 0


@pytest.mark.parametrize("key,kwargs", [
    ("upload_failed", {}), ("upload_held", {"status": "held"}),
    ("store_failed", {"status": "stored", "store_outcome": "failed", "archive_ack": "ok"}),
    ("ack_missing", {"status": "stored"}), ("stuck", {"status": "queued"}),
    ("stuck", {"status": "parsing"})])
def test_upload_kinds(errors, db, linked, key, kwargs):
    stored = upload(db, replay_id=linked.id, **kwargs)
    row = one(errors, db, key)
    assert row["match"] == str(linked.match_uuid)
    assert row["map"] == linked.map_name
    assert row["error"] == stored.error
    assert row["figures"]["upload_id"] == stored.id
    assert row["figures"]["size_bytes"] == 123 and row["figures"]["worker_job_id"] == "synthetic-job"


def test_an_upload_too_old_for_the_parser_is_not_a_failure_for_a_person(errors, db):
    # Nothing anyone can do: no parser update reads a build older than the oldest one supported.
    upload(db, 1, error=contract.too_old_text("11.06", "13.06", deleted=True))
    kept = upload(db, 2, error="parse failed")
    found = kind(errors, db, "upload_failed")
    assert [row["figures"]["upload_id"] for row in found["rows"]] == [kept.id]


def test_agent_holds_are_grouped_by_code_with_all_ids_in_the_query(errors, db):
    newer = upload(db, 3, status="held", error=contract.waiting_agent_text("Paprika"),
                   created_at=STAMP - timedelta(hours=1))
    older = upload(db, 1, status="held", error=contract.waiting_agent_text("Paprika"),
                   created_at=STAMP - timedelta(hours=3))
    other = upload(db, 2, status="held", error=contract.waiting_agent_text("Foo"))
    game = upload(db, 4, status="held", error="recorded on game version 99.99, which is not supported yet")
    failed = upload(db, 5, error=contract.waiting_agent_text("Paprika"))

    found = kind(errors, db, "upload_held")
    assert found["count"] == len(found["rows"]) == 3
    game_row, foo_row, paprika_row = found["rows"]
    assert game_row["figures"]["upload_id"] == game.id and game_row["error"] == game.error
    assert foo_row["error"] == "Foo: 1 upload waiting"
    assert foo_row["figures"] == {"agent_code": "Foo", "uploads": 1, "upload_ids": [other.id]}
    assert paprika_row["error"] == "Paprika: 2 uploads waiting"
    assert paprika_row["figures"] == {"agent_code": "Paprika", "uploads": 2,
                                       "upload_ids": [older.id, newer.id]}
    assert paprika_row["revision"] == {"created_at": (STAMP - timedelta(hours=3)).isoformat()}
    assert all(set(row) == FIELDS for row in found["rows"])

    query = errors._rest_query("upload_held", found["rows"])
    for stored in (newer, older, other, game):
        assert stored.id in query
    assert failed.id not in query
    assert "WHERE u.status = 'held' AND u.id IN (" in query


@pytest.mark.parametrize("entries,problem", [
    ({}, "list"),
    ([1], "object"),
    ([{"upload_id": "x", "reason": "r", "fixed_by": "f"}], "UUID"),
    ([{"upload_id": 1, "reason": "r", "fixed_by": "f"}], "UUID"),
    ([{"upload_id": str(UUID(int=1)), "reason": "", "fixed_by": "f"}], "reason"),
    ([{"upload_id": str(UUID(int=1)), "fixed_by": "f"}], "reason"),
    ([{"upload_id": str(UUID(int=1)), "reason": "r"}], "fixed_by"),
    ([{"upload_id": str(UUID(int=1)), "reason": "r", "fixed_by": ""}], "fixed_by"),
    ([{"upload_id": value, "reason": "r", "fixed_by": "f"}
      for value in (str(UUID(int=0xABC)), str(UUID(int=0xABC)).upper())], "duplicate"),
    ([{"upload_id": value, "reason": "r", "fixed_by": "f"}
      for value in (str(UUID(int=0xABC)), UUID(int=0xABC).hex)], "duplicate"),
    ([{"upload_id": str(UUID(int=1)), "reason": "r", "fixed_by": "f"}], None),
])
def test_check_retired_reports_each_problem(errors, entries, problem):
    problems = errors.check_retired(entries)
    if problem is None:
        assert problems == []
    else:
        assert any(problem in message for message in problems)


def test_committed_retired_file_is_valid(errors):
    entries = json.loads(errors.RETIRED_FILE.read_text(encoding="utf-8"))
    assert errors.check_retired(entries) == []
    assert {entry["upload_id"] for entry in entries} == {
        "2c399b3a-a386-42d9-85d6-367959a3bc29",
        "c3c63dbd-9793-457d-8eef-844bd0954e86",
        "8094c097-5b1b-4614-b433-d71c1cc220c1",
        "99d06615-9b14-4dc5-b193-ed6c808a0edc",
        "89ad01f8-c44c-4aba-8963-7b5738958f25",
        "91799cba-4da4-459c-8d80-deaeda5dcc7d",
        "cde7e3f5-5c3a-4bfd-8a72-b119dc475cec",
    }


def test_retired_upload_is_left_out_of_failure_kinds(errors, db, monkeypatch):
    monkeypatch.setattr(errors, "retired_upload_ids", lambda: frozenset({str(UUID(int=1))}))
    retired = upload(db, 1, store_outcome="failed")
    shown = upload(db, 2, store_outcome="failed")
    for key in ("upload_failed", "store_failed"):
        found = kind(errors, db, key)
        assert found["count"] == len(found["rows"]) == 1
        assert found["rows"][0]["figures"]["upload_id"] == shown.id
        query = errors._rest_query(key, found["rows"])
        assert shown.id in query
        assert retired.id not in query


def test_retired_upload_matches_any_uuid_spelling(errors, db, monkeypatch, tmp_path):
    path = tmp_path / "retired_uploads.json"
    path.write_text(json.dumps([{"upload_id": UUID(int=1).hex.upper(),
                                 "reason": "Parse failed; no file was kept.", "fixed_by": "test"}]),
                    encoding="utf-8")
    monkeypatch.setattr(errors, "RETIRED_FILE", path)
    assert errors.retired_upload_ids() == frozenset({str(UUID(int=1))})
    upload(db, 1)
    assert kind(errors, db, "upload_failed")["count"] == 0


@pytest.mark.parametrize("key,kwargs", [
    ("upload_held", {"status": "held"}),
    ("stuck", {"status": "queued", "created_at": STAMP - timedelta(hours=2)}),
    ("stuck", {"status": "parsing", "created_at": STAMP - timedelta(hours=2)}),
    ("ack_missing", {"status": "stored", "archive_ack": None, "finished_at": STAMP - timedelta(hours=2)}),
])
def test_retired_upload_still_listed_in_other_kinds(errors, db, monkeypatch, key, kwargs):
    monkeypatch.setattr(errors, "retired_upload_ids", lambda: frozenset({str(UUID(int=1))}))
    stored = upload(db, 1, **kwargs)
    found = kind(errors, db, key)
    assert found["count"] == len(found["rows"]) == 1
    assert found["rows"][0]["figures"]["upload_id"] == stored.id


@pytest.mark.parametrize("content", [
    "not JSON",
    json.dumps([{"upload_id": "x", "reason": "r", "fixed_by": "f"}]),
    None,
])
def test_unusable_retired_file_retires_nothing(errors, db, monkeypatch, tmp_path, caplog, content):
    path = tmp_path / "retired_uploads.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(errors, "RETIRED_FILE", path)
    with caplog.at_level("WARNING", logger=errors.__name__):
        assert errors.retired_upload_ids() == frozenset()
        upload(db, 1)
        assert kind(errors, db, "upload_failed")["count"] == 1
    warnings = [record for record in caplog.records
                if record.name == errors.__name__ and record.levelname == "WARNING"]
    assert len(warnings) == 1


def test_later_success_supersedes_only_failures_with_sha(errors, db):
    upload(db, 1, source_sha256="a" * 64)
    no_sha = upload(db, 2)
    upload(db, 3, status="stored", source_sha256="a" * 64, created_at=STAMP, archive_ack="ok")
    assert one(errors, db, "upload_failed")["figures"]["upload_id"] == no_sha.id
    upload(db, 4, source_sha256="a" * 64, created_at=STAMP + timedelta(seconds=1))
    assert kind(errors, db, "upload_failed")["count"] == 2


def test_later_success_supersedes_store_failures_with_sha(errors, db):
    upload(db, 1, store_outcome="failed", source_sha256="b" * 64)
    no_sha = upload(db, 2, store_outcome="failed")
    upload(db, 3, status="stored", source_sha256="b" * 64, created_at=STAMP, archive_ack="ok")
    assert one(errors, db, "store_failed")["figures"]["upload_id"] == no_sha.id
    assert one(errors, db, "upload_failed")["figures"]["upload_id"] == no_sha.id

    later_failure = upload(db, 4, store_outcome="failed", source_sha256="b" * 64,
                           created_at=STAMP + timedelta(seconds=1))
    found = kind(errors, db, "store_failed")
    assert found["count"] == 2
    assert {row["figures"]["upload_id"] for row in found["rows"]} == {no_sha.id, later_failure.id}


def test_store_failed_rest_query_lists_only_shown_uploads(errors, db):
    superseded = upload(db, 1, store_outcome="failed", source_sha256="b" * 64)
    no_sha = upload(db, 2, store_outcome="failed")
    upload(db, 3, status="stored", source_sha256="b" * 64, created_at=STAMP, archive_ack="ok")
    query = errors._rest_query("store_failed", kind(errors, db, "store_failed")["rows"])
    assert no_sha.id in query
    assert superseded.id not in query


def test_upload_time_boundaries_and_finished_time(errors, db):
    cutoff = STAMP - timedelta(hours=1)
    upload(db, 1, status="queued", created_at=cutoff.replace(tzinfo=None))
    upload(db, 2, status="stored", finished_at=cutoff)
    upload(db, 3, status="stored", finished_at=STAMP)
    upload(db, 4, status="stored", archive_ack="ok")
    assert kind(errors, db, "stuck")["count"] == 0
    assert kind(errors, db, "ack_missing")["count"] == 0
    upload(db, 5, status="stored", finished_at=cutoff - timedelta(seconds=1))
    assert one(errors, db, "ack_missing")["figures"]["upload_id"] == str(UUID(int=5))


@pytest.mark.parametrize("status", ["unlinked", "refused"])
def test_unlinked(errors, db, linked, status):
    linked.link_status, linked.link_report = status, {"reason": "synthetic mismatch", "count": 2}
    db.commit()
    row = one(errors, db, "unlinked")
    assert row["figures"] == linked.link_report and row["round"] is None


def test_needs_a_person_groups_rounds_per_replay_step(errors, db, linked, monkeypatch):
    states = {(linked.id, n): step for n, step in enumerate(
        ["reparse_local", "reparse_local", "no_map", "control_failed", "gaps_failed", "reparse"], 1)}
    monkeypatch.setattr(progress, "round_states", lambda db: {"states": states, "replays": {linked.id: linked}})
    found = kind(errors, db, "needs_a_person")
    assert found["count"] == 2
    assert sorted(r["figures"]["rounds"] for r in found["rows"]) == [1, 2]
    assert {r["figures"]["step"] for r in found["rows"]} == {dict((k, label) for k, label, _ in progress.STEPS)[s]
                                                                        for s in ("reparse_local", "no_map")}
    assert all(r["round"] is None for r in found["rows"])


def test_all_rows_kept_sorted_then_first_fifty_shown(errors, db, monkeypatch):
    records = [dict(RECORD, match=str(UUID(int=i % 3 + 1)), round=i % 7 + 1, t0=i / 10)
               for i in reversed(range(53))]
    monkeypatch.setattr(ch, "all_box_conflicts", lambda db: [
        ("B" if i % 2 else "A", {}, STAMP, r) for i, r in enumerate(records)])
    all_rows = errors.collect(db)["box_conflict"]
    expected = sorted(all_rows, key=lambda r: (r["map"], r["match"], r["round"], r["t"]))
    assert all_rows == expected and len(all_rows) == 53
    found = kind(errors, db, "box_conflict")
    assert found["count"] == 53 and found["rows"] == expected[:50]
    full = errors.compute(db, limit=None)
    assert len(next(k for k in full["kinds"] if k["key"] == "box_conflict")["rows"]) == 53
    assert len(next(k for k in errors.cached(db)["kinds"] if k["key"] == "box_conflict")["rows"]) == 53


def test_demo_never_reads_db_even_with_warm_cache(errors, db, monkeypatch):
    errors.cached(db, now=100)
    monkeypatch.setattr(settings, "demo_mode", True)
    class NoDB:
        def query(self, *args):
            pytest.fail("demo query")
        def execute(self, *args):
            pytest.fail("demo execute")
    for body in (errors.compute(NoDB()), errors.cached(NoDB(), now=101)):
        assert [k["key"] for k in body["kinds"]] == KEYS
        assert all(k["count"] == 0 and k["rows"] == [] for k in body["kinds"])


def test_no_identity_or_private_upload_columns(errors, db, linked):
    db.query(Player).update({Player.display_name: "synthetic-private-name"})
    subject = "00000000-0000-0000-0000-000000000099"
    db.get(ReplayPlayer, (linked.id, 5)).subject = subject
    db.commit()
    upload(db)
    queries = []
    def record(conn, cursor, statement, parameters, context, many):
        queries.append(statement.lower())
    event.listen(db.get_bind(), "before_cursor_execute", record)
    try:
        body = json.dumps(errors.compute(db))
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", record)
    assert "synthetic-private-name" not in body and subject not in body
    source = inspect.getsource(errors)
    for forbidden in ("display_name", "session_key", "client_ip"):
        assert forbidden not in source
        assert all(forbidden not in q for q in queries)


def test_cached_shares_result_for_ttl(errors, db, monkeypatch):
    calls = []
    monkeypatch.setattr(errors, "compute", lambda db, **kw: calls.append(kw) or {"n": len(calls)})
    first = errors.cached(db, now=100)
    assert errors.cached(db, now=100 + errors.TTL_S - 1) is first
    assert errors.cached(db, now=100 + errors.TTL_S) == {"n": 2}
    assert calls[0]["limit"] is None


def test_all_box_conflicts_best_effort(errors, db, monkeypatch):
    height(db, status="active", asset=b"not an asset")
    assert ch.all_box_conflicts(db) == []
    def broken(db):
        raise RuntimeError("synthetic database error")
    monkeypatch.setattr(ch, "active_rows", broken)
    assert ch.all_box_conflicts(db) == []

def test_live_kinds_match_current_work_and_fingerprint(errors, db, linked, monkeypatch):
    from app.services.replay_control_remote import Live, MAX_TRIES
    states = {(linked.id, 1): "control_missing", (linked.id, 2): "gaps_stale",
              (linked.id, 3): "done", (linked.id, 4): "control_stale"}
    monkeypatch.setattr(progress, "round_states", lambda db: {
        "states": states, "replays": {linked.id: linked},
        "fingerprints": {key: "current" for key in states}})
    live = Live(at=10000, given_up=((linked.id, 1, "control", "current"),
                (linked.id, 2, "gaps", "current"), (linked.id, 3, "control", "current"),
                (linked.id, 4, "control", "old"), (linked.id, 4, "gaps", "current")),
                held=(linked.id, 99999), heights_out_of_tries=("Ascent",),
                in_flight=((linked.id, 2, 100, "gaps"), (linked.id, 1, 6400, "control")))
    found = {k["key"]: k for k in errors.compute(db, live)["kinds"]}
    assert found["given_up"]["count"] == 2
    assert found["given_up"]["note"] == "3 older give-ups no longer apply"
    assert found["given_up"]["rows"][0]["figures"] == {"kind": "control", "tries": MAX_TRIES}
    assert found["given_up"]["rows"][0]["revision"] == {"fingerprint": "current"}
    assert found["held"]["rows"][0]["figures"] == {"rounds": 4}
    assert found["held"]["count"] == 1
    assert found["heights_out_of_tries"]["rows"][0]["figures"] == {"map": "Ascent"}
    assert found["heights_out_of_tries"]["rows"][0]["link"].endswith("/upload")
    assert found["stuck"]["count"] == 1
    assert found["stuck"]["rows"][0]["figures"] == {"kind": "gaps", "minutes": 165}
    for key in ("held", "heights_out_of_tries", "warm_vanished", "given_up"):
        absent = kind(errors, db, key)
        assert absent["count"] == 0
        assert absent["note"] == "not known in this process (no dispatcher here)"


def test_a_warm_cache_file_deleted_before_use_is_listed_and_in_the_prompt(errors, db):
    # D3: the fallback bounds it; this row is the alarm that it happened.
    from app.services.replay_control_remote import Live
    live = Live(100, (), (), (), (), warm_vanished=(("Ascent:abc123def456:|stand", 2),))
    result = errors.compute(db, live)
    found = next(k for k in result["kinds"] if k["key"] == "warm_vanished")
    assert found["count"] == 1
    row = found["rows"][0]
    assert row["map"] == "Ascent"
    assert row["figures"] == {"identity": "Ascent:abc123def456:|stand", "times": 2}
    assert "left the replay worker's disk 2 time(s)" in row["error"]
    assert "--read-only" in row["reproduce"] and "--expect-database valowithfriendsdb" in row["reproduce"]
    text = errors.prompt(result, "warm_vanished")
    assert "Warm cache files deleted before use (1)" in text and "Ascent:abc123def456:|stand" in text


def test_cached_uses_dispatcher_snapshot(errors, db, monkeypatch):
    from app.services import replay_control_remote as remote
    live = remote.Live(100, (), (), ("Ascent",), ())
    monkeypatch.setattr(remote, "LIVE", live)
    body = errors.cached(db)
    assert next(k for k in body["kinds"] if k["key"] == "heights_out_of_tries")["count"] == 1


def test_every_kind_has_a_read_only_reproduction_command(errors, factory, db, linked, monkeypatch):
    linked.link_status = "unlinked"
    db.commit()
    height(db, linked.map_name, status="active", asset=asset([dict(RECORD, match=str(linked.match_uuid))]))
    height(db, linked.map_name, digest="rejected")
    put_row(db, linked, 1, status="failed")
    put_row(db, linked, 5, status="failed")
    db.get(ReplayRoundControl, (linked.id, 5)).error = "features_source_unavailable: reset unobserved"
    db.commit()
    put_row(db, linked, 2)
    _gap_run(factory, linked, 2, status="failed")
    db.expire_all()
    fresh = Freshness(db)
    for model in (ReplayRoundMoments, ReplayRoundUtil, ReplayRoundPostplant):
        db.merge(model(replay_id=linked.id, round_number=3, status="failed",
                       fingerprint=fresh.expected(linked, 3), gaps_revision=replay_gaps.GAPS_REVISION,
                       computed_at=STAMP, error="Synthetic evidence error"))
    db.commit()
    for i, kwargs in enumerate(({}, {"status": "held"}, {"store_outcome": "failed"},
                               {"status": "stored"}, {"status": "queued"}), 1):
        upload(db, i, replay_id=linked.id, **kwargs)

    original = progress.round_states

    def with_manual_step(db):
        collected = original(db)
        collected["states"][linked.id, 4] = "incomplete"
        return collected

    monkeypatch.setattr(progress, "round_states", with_manual_step)
    collected = errors.collect(db)
    assert set(collected) == set(KEYS)
    assert all(rows for key, rows in collected.items()
               if key not in {"heights_out_of_tries", "warm_vanished", "given_up", "held", "feature_failed", "page_error", "slow_page",
                          "loop_failed", "loop_quiet", "forced_deploy", "util_build_failed", "util_build_stale", "unscored_match",
                          "kill_impact_missing", "map_pool_note", "map_layout_walls", "agent_unsupported", "worker_overrun", "worker_refused", "cache_fallback", "trip_too_long",
                          "held_ability_unnamed", "search_index_failed"}), \
        "stored kinds"
    for key, rows in collected.items():
        for row in rows:
            command = row["reproduce"]
            assert "--read-only" in command, (key, command)
            assert "--expect-database valowithfriendsdb" in command, (key, command)
            assert "--force" not in command, (key, command)
            if key in ("control_unsupported", "control_failed", "gaps_failed", "moments_failed", "util_failed", "postplant_failed"):
                assert command.endswith("--retry-failed --dry-run"), command
            elif key in ("box_conflict", "heights_rejected"):
                assert command.endswith(f'--out "$TEMP/{row["map"]}_heights.npz"'), command


# Frozen copy of compute before extracting round_states: equivalence across mixed states.
def _before_split(db) -> dict:
    """Every stored round under one state: "done" or the key of its first stuck step."""
    recipe = uploads.site_recipe()
    replays = {r.id: r for r in db.query(Replay)}
    rounds = [(rid, n) for rid, n in db.query(ReplayRound.replay_id, ReplayRound.round_number)]

    every = {(p.replay_id, p.round_number): p for p in replay_control.plan(db, force=True)}
    control_todo = replay_control.plan(db, retry_failed=True)
    control = {(p.replay_id, p.round_number): p.reason for p in control_todo}
    gaps_todo = replay_gaps.plan_gaps(db, [p for p in control_todo if p.computable], list(every.values()),
                                      retry_failed=True)
    gaps = {(p.replay_id, p.round_number): p for p in gaps_todo}
    runs = {}
    if gaps:
        runs = {(r.replay_id, r.round_number): r for r in db.query(
            ReplayRoundGapRun.replay_id, ReplayRoundGapRun.round_number, ReplayRoundGapRun.status,
            ReplayRoundGapRun.fingerprint)}
    wanted: dict[tuple, str] = {}

    def gaps_state(key) -> str:
        p, run = gaps[key], runs.get(key)
        if run is None:
            return "gaps_missing"
        if (p.fingerprint, p.map_name) not in wanted:
            wanted[p.fingerprint, p.map_name] = replay_gaps.gap_fingerprint(p.fingerprint, p.map_name)
        if run.fingerprint == wanted[p.fingerprint, p.map_name]:
            return "gaps_failed" if run.status == "failed" else "gaps_stale"
        return "gaps_stale"

    def state(key) -> str:
        replay = replays[key[0]]
        if replay.recipe != recipe:
            return "reparse_local" if replay.source == "local" else "reparse"
        planned = every.get(key)
        if planned is None:
            return "incomplete"
        if not planned.computable:
            return planned.reason if planned.reason in _LABELS else "incomplete"
        reason = control.get(key)
        if reason is not None:
            return {"missing": "control_missing", "stale": "control_stale"}.get(reason, "control_failed")
        if key in gaps:
            return gaps_state(key)
        return "done"

    states = {key: state(key) for key in rounds}
    order = {key: i for i, (key, _, _) in enumerate(STEPS)}
    matches: dict[str, dict] = {}
    for (replay_id, _), found in states.items():
        row = matches.setdefault(str(replays[replay_id].match_uuid).lower(), {"done": 0, "total": 0, "first": None})
        row["total"] += 1
        if found == "done":
            row["done"] += 1
        elif row["first"] is None or order[found] < order[row["first"]]:
            row["first"] = found
    counts = Counter(states.values())
    total = len(rounds)
    done = counts.pop("done", 0)
    steps = [{"key": key, "label": label, "automatic": automatic, "rounds": counts[key]}
             for key, label, automatic in STEPS if counts.get(key)]
    return {
        "total_rounds": total,
        "total_replays": len(replays),
        "done": done,
        "needs_work": total - done,
        "worker_will_do": sum(s["rounds"] for s in steps if s["automatic"]),
        "needs_a_person": sum(s["rounds"] for s in steps if not s["automatic"]),
        "unsupported": 0,  # R4 adds this total; the frozen fixture has no unsupported rounds.
        "steps": steps,
        "matches": matches,
        "judged_against": {"recipe": recipe, "control_revision": cf.CONTROL_REVISION,
                           "gaps_revision": replay_gaps.GAPS_REVISION},
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def test_progress_split_preserves_mixed_fixture_output(errors, factory, db, linked):
    for n in range(1, linked.round_count + 1):
        put_row(db, linked, n)
    put_row(db, linked, 2, fingerprint="old")
    put_row(db, linked, 3, status="failed")
    _gap_run(factory, linked, 1)
    _gap_run(factory, linked, 4, status="failed")
    _gap_run(factory, linked, 5, fingerprint="old")
    db.expire_all()
    expected, actual = _before_split(db), progress.compute(db)
    expected.pop("checked_at")
    actual.pop("checked_at")
    assert expected == actual
    states = progress.round_states(db)["states"]
    assert [states[linked.id, n] for n in range(1, 6)] == [
        "done", "control_stale", "control_failed", "gaps_failed", "gaps_stale"]


def feature_rows(db, linked):
    for n, digest in [(1, "digest-a"), (2, "digest-a"), (3, "digest-b")]:
        put_row(db, linked, n)
        row = db.get(ReplayRoundControl, (linked.id, n))
        row.summary = cf.pack_summary({"provenance": {"inputs": {"geometry": {"features": digest}}}})
    put_row(db, linked, 4)  # no provenance
    db.commit()


def test_feature_verification_groups_current_rounds_and_keeps_results(errors, db, factory, linked, monkeypatch):
    from app.services.control_feature_verification import VerificationResult
    feature_rows(db, linked)
    calls = []
    def verify(session, row):
        calls.append((row.replay_id, row.round_number))
        return VerificationResult("verified", "failed" if row.round_number == 1 else "verified", "current",
                                  ("stored reason", "second reason"))
    assert kind(errors, db, "feature_failed")["note"] == "not checked yet"
    errors._verify_features(factory, verify)
    found = kind(errors, db, "feature_failed")
    assert calls == [(linked.id, 1), (linked.id, 3)]
    assert found["count"] == 1
    row = found["rows"][0]
    assert row["round"] == 1 and row["match"] == str(linked.match_uuid)
    assert row["figures"] == {"digest": "digest-a", "integrity": "verified", "recompilation": "failed",
                              "freshness": "current", "rounds": 2}
    assert row["error"] == "stored reason; second reason"
    assert "verify_stored_round" in row["reproduce"] and "--read-only python -c" in row["reproduce"]
    assert found["note"] == "2 verified, 1 unavailable or unsupported"
    monkeypatch.setattr(errors, "_start_verification", errors._real_start_verification)
    errors.cached(db, now=100)
    errors.cached(db, now=200)
    errors._verify_features(factory, verify)
    assert len(calls) == 2
    put_row(db, linked, 1, fingerprint="old")
    assert kind(errors, db, "feature_failed")["rows"][0]["round"] == 2
    assert kind(errors, db, "feature_failed")["rows"][0]["figures"]["rounds"] == 1


def test_verification_reports_progress_during_serial_run(errors, db, factory, linked, monkeypatch):
    from app.services.control_feature_verification import VerificationResult
    feature_rows(db, linked)
    representatives, missing = errors._feature_representatives(db)
    monkeypatch.setattr(errors, "_feature_representatives", lambda session, collected=None: (representatives, missing))
    # The in-memory SQLite connection is per thread: the worker thread can't read the fixture's rows back.
    monkeypatch.setattr(errors, "_load_round", lambda session, row: row)
    entered, release = threading.Event(), threading.Event()
    calls = []
    def verify(session, row):
        calls.append(row.round_number)
        if len(calls) == 2:
            entered.set()
            assert release.wait(10)
        return VerificationResult("verified", "verified", "current")
    worker = threading.Thread(target=errors._verify_features, args=(factory, verify))
    worker.start()
    try:
        assert entered.wait(10)
        assert kind(errors, db, "feature_failed")["note"] == "checking 1 of 2"
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive() and calls == [1, 3]


def test_cached_starts_one_daemon_verifier_and_none_in_demo(errors, db, monkeypatch):
    # Restore the actual starter, suppressed by the ordinary inventory fixture.
    monkeypatch.setattr(errors, "_start_verification", errors._real_start_verification)
    workers = []
    entered, release = threading.Event(), threading.Event()
    def body():
        workers.append(threading.current_thread())
        entered.set()
        assert release.wait(10)
    monkeypatch.setattr(errors, "_verify_features", body)
    monkeypatch.setattr(settings, "demo_mode", True)
    errors.cached(None, now=100)
    errors.cached(None, now=101)
    assert workers == []
    monkeypatch.setattr(settings, "demo_mode", False)
    try:
        errors.cached(db, now=100)
        assert entered.wait(10)
        errors.cached(db, now=101)
        assert len(workers) == 1 and workers[0].daemon
    finally:
        release.set()
        for worker in workers:
            worker.join(10)
    assert all(not worker.is_alive() for worker in workers)


def test_artifacts_arriving_after_the_first_pass_get_a_new_pass(errors, db, factory, linked, monkeypatch):
    from app.services.control_feature_verification import VerificationResult

    def verify(session, row):
        return VerificationResult("verified", "verified", "current")
    errors._verify_features(factory, verify)    # nothing to check yet: the rounds are still recomputing
    assert errors._verification_started and not errors._verification_running
    real_pass = errors._verify_features
    spawned = []
    monkeypatch.setattr(errors, "_verify_features", lambda: spawned.append(threading.current_thread()))

    def start_and_wait():
        errors._real_start_verification()
        for worker in spawned:
            worker.join(10)
    start_and_wait()
    assert spawned == [], "nothing current is unchecked, so no new pass"
    feature_rows(db, linked)
    kind(errors, db, "feature_failed")    # the card's next refresh sees them
    start_and_wait()
    assert len(spawned) == 1, "the new artifacts get a pass"
    monkeypatch.setattr(errors, "_verification_running", False)
    real_pass(factory, verify)
    assert kind(errors, db, "feature_failed")["note"] == "2 verified, 1 unavailable or unsupported"
    start_and_wait()
    assert len(spawned) == 1, "all checked again: no third pass"


def _score(db, replay):
    from app.models.impact_score import ImpactScore
    from app.models.round import Round

    rnd = db.query(Round).filter_by(match_id=replay.match_id).first()
    if rnd is None:
        rnd = Round(match_id=replay.match_id, round_number=1)
        db.add(rnd)
        db.flush()
    db.add(ImpactScore(round_id=rnd.id, match_player_id=1, kill_impact=0, death_impact=0, impact=0))
    db.commit()


def _stub_util_compare(monkeypatch, value=True, rows=()):
    from app.services import replay_util

    monkeypatch.setattr(replay_util, "current_rows", lambda session, with_data=True: list(rows))
    monkeypatch.setattr(replay_util, "values_current", lambda session, rows=None: value)


def test_a_stale_kill_impact_fingerprint_shows_after_a_pass_and_goes_when_it_matches(
        errors, db, factory, linked, monkeypatch):
    from app.replays import db as replay_db

    _score(db, linked)
    linked.kill_impact = {"fingerprint": "old"}
    db.commit()
    current = {"v": "new"}
    monkeypatch.setattr(replay_db, "impact_fingerprint", lambda session, match_id: current["v"])
    _stub_util_compare(monkeypatch)
    verify = lambda session, row: None  # noqa: E731
    assert kind(errors, db, "kill_impact_missing")["rows"] == []
    errors._verify_features(factory, verify)
    [row] = kind(errors, db, "kill_impact_missing")["rows"]
    assert row["key"] == str(linked.id) and "fingerprint" in row["error"]
    current["v"] = "old"
    errors._verify_features(factory, verify)
    assert kind(errors, db, "kill_impact_missing")["rows"] == []


def test_a_failing_kill_impact_check_still_waits_its_recheck_time(errors, db, factory, monkeypatch):
    def broken(session):
        raise RuntimeError("no fingerprint today")

    monkeypatch.setattr(errors, "_verify_kill_impact", broken)
    _stub_util_compare(monkeypatch)
    monkeypatch.setattr(errors, "_kill_impact_checked_at", None)
    errors._verify_features(factory, lambda session, row: None)
    assert errors._kill_impact_checked_at is not None, "a failed attempt is stamped, else every card open restarts it"


def test_a_null_replay_that_also_mismatches_is_listed_once(errors, db, linked, monkeypatch):
    _score(db, linked)
    monkeypatch.setattr(errors, "_kill_impact_results", {linked.id: {
        "key": str(linked.id), "first_seen": STAMP, "error": "stale", "context": {}, "reproduce": "x"}})
    found = kind(errors, db, "kill_impact_missing")
    assert [row["key"] for row in found["rows"]] == [str(linked.id)]


def test_start_verification_also_runs_when_the_kill_impact_check_is_old(errors, monkeypatch):
    monkeypatch.setattr(errors, "_start_verification", errors._real_start_verification)
    spawned = []
    monkeypatch.setattr(errors, "_verify_features", lambda: spawned.append(1))
    monkeypatch.setattr(errors, "_verification_started", True)
    monkeypatch.setattr(errors, "_verification_pending", False)

    def start():
        monkeypatch.setattr(errors, "_verification_running", False)
        errors._real_start_verification()
        for worker in threading.enumerate():
            if worker.name == "replay-error-features":
                worker.join(10)

    monkeypatch.setattr(errors, "_kill_impact_checked_at", STAMP - timedelta(seconds=errors.KILL_IMPACT_RECHECK_S - 60))
    start()
    assert spawned == []
    monkeypatch.setattr(errors, "_kill_impact_checked_at", STAMP - timedelta(seconds=errors.KILL_IMPACT_RECHECK_S + 60))
    start()
    assert spawned == [1]
    monkeypatch.setattr(errors, "_kill_impact_checked_at", None)
    start()
    assert spawned == [1, 1]


@pytest.mark.parametrize("current, checked, dropped", [
    (True, STAMP, True), (False, STAMP, False), (True, STAMP - timedelta(hours=10), False), (None, None, False)])
def test_the_util_stale_row_is_dropped_only_when_a_later_pass_found_the_build_current(
        errors, db, monkeypatch, current, checked, dropped):
    _stale_util(db)    # the oldest newer row is STAMP - 8 h
    monkeypatch.setattr(errors, "_util_values_current", current)
    monkeypatch.setattr(errors, "_util_checked_at", checked)
    assert (kind(errors, db, "util_build_stale")["count"] == 0) is dropped


def test_the_background_pass_stores_the_util_compare(errors, db, factory, monkeypatch):
    _stub_util_compare(monkeypatch, True)
    errors._verify_features(factory, lambda session, row: None)
    assert errors._util_values_current is True and errors._util_checked_at == STAMP


def test_the_background_pass_stores_the_oldest_current_row_newer_than_the_build(errors, db, factory, monkeypatch):
    # R4-12: the age comes from the rows that are current (Freshness), read off the request path
    _stale_util(db)     # the build: key "k", STAMP - 9 h
    _stub_util_compare(monkeypatch, False, rows=[(1, 1, "f", STAMP - timedelta(hours=10)),
                                                 (1, 2, "f", STAMP - timedelta(hours=2)),
                                                 (1, 3, "f", STAMP - timedelta(hours=1))])
    errors._verify_features(factory, lambda session, row: None)
    assert errors._util_oldest_current == ("k", STAMP - timedelta(hours=2))


@pytest.mark.parametrize("oldest, shown", [
    (("k", STAMP - timedelta(hours=1)), False),     # the current rows are only an hour old: not overdue yet
    (("k", None), False),                           # nothing current is newer than the build
    (("k", STAMP - timedelta(hours=4)), True),
    (("other build", STAMP - timedelta(hours=1)), True),   # the pass read another build: the cheap age stands
    (None, True)])
def test_a_superseded_util_row_does_not_make_the_build_overdue(errors, db, monkeypatch, oldest, shown):
    # R4-12: the cheap query's oldest newer row (STAMP - 8 h) may be one a newer input superseded
    _stale_util(db)
    monkeypatch.setattr(errors, "_util_values_current", False)
    monkeypatch.setattr(errors, "_util_checked_at", STAMP)
    monkeypatch.setattr(errors, "_util_oldest_current", oldest)
    assert (kind(errors, db, "util_build_stale")["count"] == 1) is shown


def test_the_card_lists_the_checked_kinds_under_data_and_demo_lists_none(errors, db, linked, monkeypatch):
    from app.models.map_pool import MapPoolPatchNotes
    from app.models.match import Match, MatchSource

    _score(db, linked)
    db.add(Match(external_id="unscored-1", source=MatchSource.SCRAPED, map_name="Ascent",
                 created_at=STAMP - timedelta(hours=2)))
    db.add(MapPoolPatchNotes(url="https://example.test/n", patch="11.01", published_at=STAMP, first_seen_at=STAMP,
                             miss_count=2, last_error="no map section"))
    db.commit()
    body = errors.compute(db)
    for key in ("unscored_match", "kill_impact_missing", "map_pool_note"):
        found = next(k for k in body["kinds"] if k["key"] == key)
        assert (found["group"], found["count"]) == ("Data", 1), key
        assert found["rows"][0]["reproduce"]
    note = next(k for k in body["kinds"] if k["key"] == "map_pool_note")["rows"][0]
    assert note["count"] == 2 and note["link"] == "https://example.test/n"
    monkeypatch.setattr(settings, "demo_mode", True)

    class NoDB:
        def __getattr__(self, name):
            pytest.fail(f"demo used the database: {name}")

    errors._cached = None
    body = errors.compute(NoDB())
    for key in ("unscored_match", "kill_impact_missing", "map_pool_note"):
        assert next(k for k in body["kinds"] if k["key"] == key)["rows"] == []


def test_prompt_real_conflict_preserves_all_evidence_and_excludes_identity(errors, db, linked):
    linked.match_uuid = RECORD["match"]
    db.query(Player).update({Player.display_name: "synthetic-private-name"})
    db.commit()
    height(db, linked.map_name, asset=asset([RECORD]), status="active")
    body = errors.compute(db, limit=None)
    text = errors.prompt(body, "box_conflict")
    for value in ("conorlum/valo-with-friends-tracker", "webapp/", "read-only", "likely cause", "propose a fix",
                  "owner approves", "--expect-database valowithfriendsdb --read-only", "z: 2.0", '"piece": 15',
                  '"tops": [2.4]', '"dist_m": 0.58', '"dist_m": null', "heights_revision", STAMP.isoformat()):
        assert value in text
    row = next(k for k in body["kinds"] if k["key"] == "box_conflict")["rows"][0]
    for key in ("map", "match", "agent", "link", "reproduce"):
        assert str(row[key]) in text
    assert "synthetic-private-name" not in text
    with pytest.raises(KeyError):
        errors.prompt(body, "unknown")
    assert "nothing to fix" in errors.prompt(body, "control_failed")


def prompt_fixture(errors, counts):
    return {"kinds": [{"key": key, "label": dict(errors.KINDS)[key], "count": count, "note": "synthetic note",
                       "rows": [errors._row(map_name="Ascent", match=str(UUID(int=i + 1)), n=i + 1,
                                            error="stored error\nwith newline", revision={"revision": 9})
                                for i in range(count)]} for key, count in counts], "checked_at": STAMP.isoformat()}


def test_prompt_limit_and_page_keep_full_counts(errors):
    body = prompt_fixture(errors, [("control_failed", 201)])
    text = errors.prompt(body, "control_failed")
    assert text.count("\nmatch:") == 200
    assert "1 more" in text and "SELECT" in text and "replay_round_control" in text
    assert not re.search(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE)\b", text, re.I)
    assert "stored error\nwith newline" in text
    shown = errors.page(body)
    assert shown["kinds"][0]["count"] == 201 and len(shown["kinds"][0]["rows"]) == 50
    assert len(body["kinds"][0]["rows"]) == 201


def test_all_prompt_shares_200_in_kind_order(errors):
    body = prompt_fixture(errors, [("control_failed", 150), ("gaps_failed", 100)])
    text = errors.prompt(body)
    assert text.count("\nmatch:") == 200 and "50 more" in text
    assert text.index("Map control failed") < text.index("Timing gaps failed")
    assert "replay_round_gap_runs" in text


def test_feature_representatives_never_load_the_control_blob(errors, db, linked):
    from sqlalchemy import event

    feature_rows(db, linked)
    statements = []
    listen = lambda conn, cursor, sql, *rest: statements.append(sql)  # noqa: E731
    event.listen(db.get_bind(), "before_cursor_execute", listen)
    try:
        groups, missing = errors._feature_representatives(db)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", listen)
    assert set(groups) == {"digest-a", "digest-b"} and missing == 1
    chosen = [s for s in statements if "replay_round_control" in s and "summary" in s]
    assert chosen and not any("replay_round_control.data" in s for s in chosen)


def test_a_concurrent_reader_replacing_the_digest_cache_never_breaks_this_one(errors, db, linked):
    # Branch review 2, finding 4: the request reader and the background verifier share _digests. One replacing it
    # with its own snapshot mid-loop must not leave the other indexing a key it no longer holds.
    feature_rows(db, linked)
    collected = errors.replay_progress.round_states(db)

    class Replays(dict):
        def __getitem__(self, key):
            errors._digests = {}          # another reader's snapshot, without this one's keys
            return super().__getitem__(key)

    collected["replays"] = Replays(collected["replays"])
    groups, missing = errors._feature_representatives(db, collected)
    assert set(groups) == {"digest-a", "digest-b"} and missing == 1


def test_feature_summaries_are_read_once_per_fingerprint(errors, db, linked):
    from sqlalchemy import event

    feature_rows(db, linked)
    statements = []
    listen = lambda conn, cursor, sql, *rest: statements.append(sql)  # noqa: E731
    event.listen(db.get_bind(), "before_cursor_execute", listen)
    try:
        first = errors._feature_representatives(db)
        reads = sum("replay_round_control.summary" in s for s in statements)
        second = errors._feature_representatives(db)
        again = sum("replay_round_control.summary" in s for s in statements) - reads
        put_row(db, linked, 2, fingerprint="new")      # a recompute: its summary is read afresh
        row = db.get(ReplayRoundControl, (linked.id, 2))
        row.summary = cf.pack_summary({"provenance": {"inputs": {"geometry": {"features": "digest-c"}}}})
        db.commit()
        collected = errors.replay_progress.round_states(db)
        collected["states"][linked.id, 2] = "done"     # as if the new fingerprint were the planner's
        before = sum("replay_round_control.summary" in s for s in statements)
        third = errors._feature_representatives(db, collected)
        reread = sum("replay_round_control.summary" in s for s in statements) - before
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", listen)
    assert reads == 1 and again == 0
    assert {d: c for d, (_, _, c) in first[0].items()} == {d: c for d, (_, _, c) in second[0].items()}
    assert reread == 1
    assert {d: c for d, (_, _, c) in third[0].items()} == {"digest-a": 1, "digest-b": 1, "digest-c": 1}
    assert (linked.id, 2, "new") in errors._digests and len(errors._digests) == 4



def test_a_capped_checked_kind_says_it_was_cut(errors, db, monkeypatch):
    # R4-15: past the cap the count is not the total; the note says so and points at the rest query
    from app.models.match import Match, MatchSource
    from app.services import site_health_checks

    monkeypatch.setattr(site_health_checks, "UNSCORED_CAP", 2)
    for n in range(3):
        db.add(Match(external_id=f"unscored-{n}", source=MatchSource.SCRAPED, map_name="Ascent",
                     created_at=STAMP - timedelta(hours=2, minutes=n)))
    db.commit()
    entry = kind(errors, db, "unscored_match")
    assert entry["count"] == 2 and entry["note"].startswith("more than 2")
    monkeypatch.setattr(site_health_checks, "UNSCORED_CAP", 3)
    errors._verification_changed()
    entry = kind(errors, db, "unscored_match")
    assert entry["count"] == 3 and not entry["note"]


def test_postplant_failure_is_counted_and_has_read_only_investigation(errors, db, linked):
    assert dict(errors.KINDS).get("postplant_failed") == "Post-plant failed"
    assert errors.GROUPS["postplant_failed"] == errors.GROUPS["util_failed"]
    from app.models.replay_postplant import ReplayRoundPostplant
    from app.services import replay_gaps
    fresh = Freshness(db)
    db.add(ReplayRoundPostplant(replay_id=linked.id, round_number=1, status="failed",
                               fingerprint=fresh.expected(linked, 1), gaps_revision=replay_gaps.GAPS_REVISION,
                               error="ValueError: synthetic", computed_at=STAMP))
    db.commit()
    row = one(errors, db, "postplant_failed")
    assert row["error"] == "ValueError: synthetic"
    result = errors.compute(db)
    entry = next(k for k in result["kinds"] if k["key"] == "postplant_failed")
    # SQL lists evidence beyond the prompt's shared 200-row budget.
    entry["rows"] = entry["rows"] * 201
    entry["count"] = 201
    prompt = errors.prompt(result, "postplant_failed")
    assert "SELECT r.map_name" in prompt and "FROM replay_round_postplant e" in prompt
    assert "--read-only" in prompt
