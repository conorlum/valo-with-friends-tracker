"""The site's control value loop (R16, R17, D15, D20).

Every 30 s, after a 60 s delay, condense up to two linked replays into per-round records, then give the first map
layout whose values are due (its corpus key moved and the records are quiet) one rebuild. Deploy drain is checked
before each unit of work. Failures are Site health `loop_failed` rows under the loop's own keys (a replay with some
failed rounds records one too, with the count, and clears only when a later condense has none); a failed replay
cools down in memory for six hours, and a layout's build gets three tries per corpus key. Requests never condense or
build. Off unless CONTROL_VALUE_AUTO, and never in demo mode.
"""

from __future__ import annotations

import logging
import re
import threading
import time

from app.config import settings
from app.services import control_value_store as store
from app.services import deploy_drain, site_health, util_model

log = logging.getLogger(__name__)

LOOP_NAME = "control-value"
CYCLE_S = 30
FIRST_DELAY_S = 60
PER_PASS = 2
RETRY_AFTER_S = 6 * 3600
BUILD_TRIES = 3
ALLOWED_S = 900          # a pass with a long build is not "quiet" (F14)


_PARTIAL = re.compile(r"ok:(?P<ok>\d+):failed=(?P<failed>\d+):(?P<why>.*)\Z", re.S)   # condense_replay's partial form


def _reason(status: str) -> str:
    return status.split(":", 1)[1] if ":" in status else status


def _corpus_of(db, asset_key) -> str:
    return store.corpus_key(store.current_rounds(db, asset_key, with_data=False), util_model.load(db))


def _release(db) -> None:
    try:
        db.rollback()
    finally:
        db.close()


def _condense_all(session_factory, stop, failed_until, now, counts, select, condense, paused) -> bool:
    """Returns False when the pass should end (paused or stopped)."""
    db = session_factory()
    try:
        replay_ids = select(db, PER_PASS, skip=set(failed_until))
    finally:
        _release(db)
    for replay_id in replay_ids:
        if stop.is_set():
            return False
        if paused():
            counts["paused"] = 1
            return False
        key = f"{LOOP_NAME}:condense:{replay_id}"
        try:
            status = condense(session_factory, replay_id)
        except Exception as exc:  # noqa: BLE001 - one replay never takes the pass down
            log.exception("control value condense failed (replay %s)", replay_id)
            status = f"failed:{type(exc).__name__}: {exc}"
        if status.startswith("failed"):
            failed_until[replay_id] = now + RETRY_AFTER_S
            site_health.record("loop_failed", key, _reason(status))
        elif status.startswith("ok"):
            partial = _PARTIAL.match(status)
            if partial:     # some rounds failed: their rows are stored, not retried; the replay stays on the page
                site_health.record("loop_failed", key,
                                   f"{partial['failed']} rounds failed ({partial['ok']} ok): {partial['why']}")
            else:
                site_health.resolve("loop_failed", key)
        name = status.split(":")[0]
        counts[name] = counts.get(name, 0) + 1
    return True


def _next_due(session_factory, asset_keys, due, corpus_of, build_tries):
    """The first due layout that still has tries left for its current corpus key, with that key."""
    db = session_factory()
    try:
        for asset_key in asset_keys(db):
            # the corpus key is only worked out for a layout with a failure on record, or one about to build
            if any(k[0] == asset_key for k in build_tries):
                ckey = corpus_of(db, asset_key)
                for stale in [k for k in build_tries if k[0] == asset_key and k[1] != ckey]:
                    del build_tries[stale]
                if build_tries.get((asset_key, ckey), 0) >= BUILD_TRIES:
                    continue
            if due(db, asset_key):
                return asset_key, corpus_of(db, asset_key)
    finally:
        _release(db)
    return None


def run_pass(session_factory, stop, failed_until: dict[int, float], now: float, *,
             select=None, condense=None, rebuild=None, paused=None,
             asset_keys=None, due=None, corpus_of=None, build_tries=None) -> dict[str, int]:
    """Condense up to PER_PASS replays, then at most one due rebuild. The keyword hooks are for tests."""
    paused = deploy_drain.paused_now if paused is None else paused
    if paused():
        return {"paused": 1}
    select = store.pending_replay_ids if select is None else select
    condense = store.condense_replay if condense is None else condense
    rebuild = store.rebuild if rebuild is None else rebuild
    asset_keys = store.asset_keys if asset_keys is None else asset_keys
    due = store.rebuild_due if due is None else due
    corpus_of = _corpus_of if corpus_of is None else corpus_of
    build_tries = {} if build_tries is None else build_tries
    for replay_id, until in list(failed_until.items()):
        if until <= now:
            del failed_until[replay_id]

    counts: dict[str, int] = {}
    if not _condense_all(session_factory, stop, failed_until, now, counts, select, condense, paused):
        return counts
    if stop.is_set():
        return counts
    if paused():
        counts["paused"] = 1
        return counts
    found = _next_due(session_factory, asset_keys, due, corpus_of, build_tries)
    if found is None:
        return counts
    asset_key, ckey = found
    if paused():
        counts["paused"] = 1
        return counts
    key = f"{LOOP_NAME}:build:{asset_key}"
    try:
        status = rebuild(session_factory, asset_key)
    except Exception as exc:  # noqa: BLE001 - a failed build is recorded, never fatal
        log.exception("control value build failed (%s)", asset_key)
        status = f"failed:{exc}"
    if status.startswith("failed"):
        build_tries[(asset_key, ckey)] = build_tries.get((asset_key, ckey), 0) + 1
        site_health.record("loop_failed", key, _reason(status))
    elif status.startswith("ok"):
        build_tries.pop((asset_key, ckey), None)
        site_health.resolve("loop_failed", key)
    name = "build_" + status.split(":")[0]
    counts[name] = counts.get(name, 0) + 1
    return counts


def run_forever(session_factory, stop, every_s=CYCLE_S, first_delay_s=FIRST_DELAY_S):
    """Keep cooldowns and build tries across passes; report failures without killing the loop."""
    site_health.register(LOOP_NAME, every_s, allowed_s=ALLOWED_S)
    failed_until: dict[int, float] = {}
    build_tries: dict[tuple, int] = {}
    try:
        if stop.wait(first_delay_s):
            return
        while True:
            site_health.beat(LOOP_NAME, "start")
            try:
                counts = run_pass(session_factory, stop, failed_until, time.monotonic(), build_tries=build_tries)
                if any(counts.values()):
                    log.info("control value sweep: %s", counts)
            except Exception as exc:  # noqa: BLE001 - a failed pass must never take the site down
                log.exception("control value sweep failed")
                site_health.loop_failed(LOOP_NAME, exc)
            else:
                site_health.loop_ok(LOOP_NAME)
            site_health.beat(LOOP_NAME, "end")
            if stop.wait(every_s):
                return
    finally:
        if stop.is_set():  # a thread that died on its own stays registered, so it shows as quiet
            site_health.unregister(LOOP_NAME)


def start(session_factory) -> threading.Event | None:
    """Start the loop when CONTROL_VALUE_AUTO is on and not in demo mode; return its shutdown signal."""
    if settings.demo_mode or not settings.control_value_auto:
        return None
    stop = threading.Event()
    threading.Thread(target=run_forever, args=(session_factory, stop), name=LOOP_NAME, daemon=True).start()
    log.info("control value sweep on: every %ss after %ss", CYCLE_S, FIRST_DELAY_S)
    return stop
