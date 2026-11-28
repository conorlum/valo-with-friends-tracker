"""Fill the stored openers (`replay_round_openers`) for linked replays on the site.

Same shape as kill_impact_sweep: after 90 s, take up to ten newest replays whose rows are missing or out of date
every 60 s. A replay's rows are stale when the stamp (opener revision, area paint, layout registry), its match,
recipe or link time, or a round's stored control fingerprint differs from what the rows were built from. Each
replay is rebuilt in its own session and transaction (nothing is held across replays); a replay that gives no rows
(layout not ok) or fails cools down in memory for six hours; a failure keeps its Site health row until that replay
is rebuilt or gone. Deploy drain pauses new work. Never in demo mode.

Limit: staleness is judged only on rows that exist, so a round that was skipped (no economy rows, a blob that will
not decode) is not looked at again unless something else about the replay changes. A restamp (an
`OPENER_REVISION` bump) rebuilds every replay.
"""

from __future__ import annotations

import logging
import threading
import time

from sqlalchemy import and_, delete, exists, or_, select

from app.config import settings
from app.models.replay import Replay, ReplayRoundControl
from app.models.replay_opener import ReplayRoundOpener as Opener
from app.services import deploy_drain, openers, site_health

log = logging.getLogger(__name__)

LOOP_NAME = "openers"
CYCLE_S = 60
FIRST_DELAY_S = 90
PER_PASS = 10
RETRY_AFTER_S = 6 * 3600


def pending_replay_ids(db, stamp: str, limit: int, skip: set[int]) -> list[int]:
    """Newest linked replays with a match whose opener rows are missing or stale and not cooling down."""
    latest_ok_fp = (
        select(ReplayRoundControl.fingerprint)
        .where(ReplayRoundControl.replay_id == Opener.replay_id,
               ReplayRoundControl.round_number == Opener.round_number, ReplayRoundControl.status == "ok")
        .order_by(ReplayRoundControl.computed_at.desc()).limit(1).correlate(Opener).scalar_subquery()
    )
    stale = exists().where(and_(Opener.replay_id == Replay.id, or_(
        Opener.stamp != stamp, Opener.match_id.is_distinct_from(Replay.match_id), Opener.recipe != Replay.recipe,
        Opener.linked_at.is_distinct_from(Replay.linked_at), Opener.control_fp.is_distinct_from(latest_ok_fp))))
    missing = ~exists().where(Opener.replay_id == Replay.id)
    query = select(Replay.id).where(Replay.link_status == "linked", Replay.match_id.is_not(None),
                                    or_(missing, stale))
    if skip:
        query = query.where(Replay.id.not_in(skip))
    return list(db.scalars(query.order_by(Replay.id.desc()).limit(limit)))


def _rebuild(session_factory, replay_id: int, painted, callouts, stamp: str) -> str:
    """Replace one replay's rows in one transaction: "written", "skipped" (no rows) or "gone"."""
    db = session_factory()
    try:
        replay = db.get(Replay, replay_id)
        if replay is None:
            return "gone"
        rows = openers.replay_rows(db, replay, painted, callouts, stamp)
        db.execute(delete(Opener).where(Opener.replay_id == replay_id))
        db.add_all([Opener(**row) for row in rows])
        db.commit()
        return "written" if rows else "skipped"
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def run_pass(session_factory, stop, failed_until: dict[int, float], now: float, *,
             paused=None, limit=PER_PASS) -> dict:
    """Select once, release the selection session, then rebuild each replay independently."""
    paused = deploy_drain.paused_now if paused is None else paused
    if paused():
        return {"paused": 1}
    for replay_id, until in list(failed_until.items()):
        if until <= now:
            del failed_until[replay_id]

    painted, callouts, stamp = openers.paint_and_stamp()
    db = session_factory()
    try:
        replay_ids = pending_replay_ids(db, stamp, limit, set(failed_until))
    finally:
        try:
            db.rollback()
        finally:
            db.close()

    counts: dict = {}
    for replay_id in replay_ids:
        if stop.is_set():
            break
        if paused():
            counts["paused"] = 1
            break
        try:
            status = _rebuild(session_factory, replay_id, painted, callouts, stamp)
        except Exception:  # noqa: BLE001 - one replay's failure must not stop the pass
            log.exception("opener sweep failed for replay %s", replay_id)
            failed_until[replay_id] = now + RETRY_AFTER_S
            counts["failed"] = counts.get("failed", 0) + 1
            counts.setdefault("failed_ids", []).append(replay_id)
            continue
        if status == "skipped":
            failed_until[replay_id] = now + RETRY_AFTER_S
        counts[status] = counts.get(status, 0) + 1
    return counts


def run_forever(session_factory, stop, every_s=CYCLE_S, first_delay_s=FIRST_DELAY_S):
    """Keep cooldowns across passes; report failures without killing the loop."""
    site_health.register(LOOP_NAME, every_s)
    failed_until: dict[int, float] = {}
    failing: set[int] = set()  # replays that failed (not merely "skipped") and are still cooling down
    try:
        if stop.wait(first_delay_s):
            return
        while True:
            site_health.beat(LOOP_NAME, "start")
            try:
                counts = run_pass(session_factory, stop, failed_until, time.monotonic())
                if any(counts.values()):
                    log.info("opener sweep: %s", counts)
            except Exception as exc:  # noqa: BLE001 - a failed pass must never take the site down
                log.exception("opener sweep failed")
                site_health.loop_failed(LOOP_NAME, exc)
            else:
                # A failed replay keeps the row until it is rebuilt or gone: its cooldown hides it from the pass.
                failing = set(counts.get("failed_ids") or []) | (failing & set(failed_until))
                if failing:
                    site_health.loop_failed(
                        LOOP_NAME, RuntimeError(f"openers failed for replays {sorted(failing)}"))
                else:
                    site_health.loop_ok(LOOP_NAME)
            site_health.beat(LOOP_NAME, "end")
            if stop.wait(every_s):
                return
    finally:
        if stop.is_set():  # a thread that died on its own stays registered, so it shows as quiet
            site_health.unregister(LOOP_NAME)


def start(session_factory) -> threading.Event | None:
    """Start the site's sweep outside demo mode and return its shutdown signal."""
    if settings.demo_mode:
        return None
    stop = threading.Event()
    threading.Thread(target=run_forever, args=(session_factory, stop), name=LOOP_NAME, daemon=True).start()
    log.info("opener sweep on: every %ss after %ss", CYCLE_S, FIRST_DELAY_S)
    return stop
