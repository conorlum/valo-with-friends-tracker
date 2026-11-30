from datetime import timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from app.models.coach import CoachFeedback, CoachPoint, CoachReport, CoachReportMatch
from app.models.replay import Replay
from app.services import coach
from test_gap_patterns import T0, make_replay, players


def build(db, n=5, ids=None):
    """n linked replays of the same ten players, one per day, each with a match report for ids[0]."""
    ids = ids or players(db)
    replays = []
    for i in range(n):
        replay = make_replay(db, rounds=3, player_ids=ids, played=T0 + timedelta(days=i))
        coach.store_report(db, replay.match_id, ids[0], {
            "playbook_version": "1", "model": "m",
            "points": [{"polarity": "improve", "theme": "trading", "title": f"Title {i}", "body": "Body.",
                        "instances": [{"round": 1, "t": 10.0, "caption": "c"}, {"round": 2, "t": 20.0}]}]})
        replays.append(replay)
    return ids, replays


def trend_payload(replays, **over):
    uuids = [str(r.match_uuid) for r in replays]
    base = {"playbook_version": "1", "model": "m", "matches": uuids, "points": [
        {"polarity": "good", "theme": "trading", "title": "Good trend", "body": "A body with no count phrase.",
         "instances": [{"round": 1, "t": 10.0, "caption": "c1", "match_uuid": uuids[0]},
                       {"round": 2, "match_uuid": uuids[0]},
                       {"round": 3, "t": 5.5, "caption": "c3", "match_uuid": uuids[2]}]},
        {"polarity": "changed", "direction": "better", "measure": "trade_rate", "measure_values": [1] * len(uuids),
         "theme": "trading", "title": "Changed", "body": "Body.",
         "instances": [{"round": 1, "match_uuid": uuids[1]}]},
    ]}
    return {**base, **over}


def test_two_stores_give_versions_one_and_two_and_match_report_is_untouched(db):
    ids, replays = build(db)
    a = coach.store_trend_report(db, ids[0], [r.match_id for r in replays], trend_payload(replays))
    b = coach.store_trend_report(db, ids[0], [r.match_id for r in replays], trend_payload(replays))
    assert (a.version, b.version) == (1, 2)
    assert a.match_id is None and a.kind == "cross_match"
    assert coach.trend_versions(db, ids[0]) == [1, 2]
    assert coach.get_trend_report(db, ids[0], 1).id == a.id
    assert coach.get_trend_report(db, ids[0], 99).id == b.id
    assert coach.get_trend_report(db, ids[0]).id == b.id
    assert coach.versions(db, replays[0].match_id, ids[0]) == [1]
    assert coach.coached_players(db, replays[0].match_id) == [(ids[0], coach_name(db, ids[0]))]


def coach_name(db, pid):
    from app.models import Player
    return db.get(Player, pid).display_name


def test_a_duplicate_cross_match_version_is_refused(db):
    ids, replays = build(db, 5)
    coach.store_trend_report(db, ids[0], [r.match_id for r in replays], trend_payload(replays))
    db.add(CoachReport(match_id=None, player_id=ids[0], kind="cross_match", version=1, playbook_version="1", model="m"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_covered_matches_are_stored_in_the_given_order(db):
    ids, replays = build(db, 5)
    order = [replays[3], replays[0], replays[4], replays[1], replays[2]]
    report = coach.store_trend_report(db, ids[0], [r.match_id for r in order], trend_payload(order))
    rows = (db.query(CoachReportMatch).filter_by(report_id=report.id).order_by(CoachReportMatch.position).all())
    assert [(r.position, r.match_id) for r in rows] == [(i + 1, r.match_id) for i, r in enumerate(order)]


def test_validation_of_direction(db):
    ids, replays = build(db, 5)
    bad = trend_payload(replays)
    del bad["points"][1]["direction"]
    with pytest.raises(coach.ReportError):
        coach.validate_trend_payload(bad)
    bad = trend_payload(replays)
    bad["points"][0]["direction"] = "better"
    with pytest.raises(coach.ReportError):
        coach.validate_trend_payload(bad)
    coach.validate_trend_payload(trend_payload(replays))


def test_validation_of_matches_and_measure_values(db):
    ids, replays = build(db, 5)
    with pytest.raises(coach.ReportError):
        coach.validate_trend_payload(trend_payload(replays, matches=[]))
    bad = trend_payload(replays)
    bad["points"][0]["instances"][0]["match_uuid"] = "not-covered"
    with pytest.raises(coach.ReportError):
        coach.validate_trend_payload(bad)
    bad = trend_payload(replays)
    del bad["points"][0]["instances"][0]["match_uuid"]
    with pytest.raises(coach.ReportError):
        coach.validate_trend_payload(bad)
    bad = trend_payload(replays)
    bad["points"][1]["measure_values"] = [1, 2]
    with pytest.raises(coach.ReportError):
        coach.validate_trend_payload(bad)


def test_the_database_refuses_a_changed_point_without_a_direction(db):
    ids, replays = build(db, 5)
    report = coach.store_trend_report(db, ids[0], [r.match_id for r in replays], trend_payload(replays))
    db.add(CoachPoint(report_id=report.id, polarity="changed", direction=None, ordinal=9, theme="t", title="t",
                      body="b", instances=[]))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.add(CoachPoint(report_id=report.id, polarity="good", direction="better", ordinal=9, theme="t", title="t",
                      body="b", instances=[]))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_coached_replays_filters_orders_and_limits(db):
    ids, replays = build(db, 4)
    unreported = make_replay(db, rounds=3, player_ids=ids, played=T0 + timedelta(days=10))
    unlinked = make_replay(db, rounds=3, player_ids=ids, linked=False, played=T0 + timedelta(days=11))
    assert unreported and unlinked
    found = coach.coached_replays(db, ids[0])
    assert [f["match_id"] for f in found] == [r.match_id for r in reversed(replays)]
    assert set(found[0]) == {"match_id", "uuid", "played_at", "map"}
    assert found[0]["uuid"] == str(replays[3].match_uuid)
    assert len(coach.coached_replays(db, ids[0], 2)) == 2
    assert coach.coached_replays(db, ids[1]) == []


def test_trend_hints_marks_wrong_moments(db):
    ids, replays = build(db, 5)
    mid = replays[0].match_id
    point = db.query(CoachPoint).join(CoachReport).filter(CoachReport.match_id == mid).one()
    db.add(CoachFeedback(point_id=point.id, author_player_id=ids[1], instance_index=1, verdict="wrong"))
    db.commit()
    hints = coach.trend_hints(db, ids[0], [r.match_id for r in replays])
    mine = hints[mid][0]
    assert mine["judged_wrong"] is True and mine["wrong_moments"] == [1]
    assert mine["moments"] == [{"round": 1, "t": 10.0}, {"round": 2, "t": 20.0}]
    assert mine["title"] == "Title 0" and mine["polarity"] == "improve"
    other = hints[replays[1].match_id][0]
    assert other["judged_wrong"] is False and other["wrong_moments"] == []


def test_trend_hints_reads_only_columns_that_exist_before_migration_0042(db):
    from sqlalchemy import event
    ids, replays = build(db, 1)
    mid = replays[0].match_id
    point = db.query(CoachPoint).join(CoachReport).filter(CoachReport.match_id == mid).one()
    db.add(CoachFeedback(point_id=point.id, author_player_id=ids[1], instance_index=0, verdict="wrong"))
    db.commit()
    new = ("coach_points.direction", "coach_points.measure", "coach_points.measure_values")

    def refuse(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and any(n in statement for n in new):
            raise RuntimeError("UndefinedColumn: " + statement[:60])

    bind = db.get_bind()
    event.listen(bind, "before_cursor_execute", refuse)
    try:
        hints = coach.trend_hints(db, ids[0], [mid])
    finally:
        event.remove(bind, "before_cursor_execute", refuse)
    assert hints[mid][0]["title"] == "Title 0" and hints[mid][0]["judged_wrong"] is True


def test_changed_trend_round_trips_and_seen_counts(db):
    ids, replays = build(db, 5)
    payload = trend_payload(replays)
    payload["points"][1]["measure_values"] = [0.1, 0.2, 0.3, 0.4, 0.5]
    report = coach.store_trend_report(db, ids[0], [r.match_id for r in replays], payload)
    data = coach.trend_page_data(db, db.get(coach_player(), ids[0]), None)
    shown = data["report"]
    assert shown["id"] == report.id and shown["version"] == 1 and shown["versions"] == [1]
    changed = shown["changed"][0]
    assert (changed["direction"], changed["measure"]) == ("better", "trade_rate")
    assert changed["measure_values"] == [0.1, 0.2, 0.3, 0.4, 0.5]
    assert changed["seen"] == {"matches": 1, "of": 5, "moments": 1}
    good = shown["good"][0]
    assert good["seen"] == {"matches": 2, "of": 5, "moments": 3}
    assert shown["improve"] == []
    assert [m["position"] for m in shown["matches"]] == [1, 2, 3, 4, 5]
    assert shown["matches"][0]["uuid"] == str(replays[0].match_uuid)


def coach_player():
    from app.models import Player
    return Player


def test_hrefs_out_of_date_and_enemy_names(db):
    ids, replays = build(db, 5)
    from app.models import MatchPlayer, Player
    mp =[m for m in db.query(MatchPlayer).filter_by(match_id=replays[0].match_id).all()
          if m.player_id == ids[7]][0]
    name = db.get(Player, ids[7]).display_name
    payload = trend_payload(replays)
    payload["points"][0]["instances"][0]["caption"] = f"{name} was there"
    coach.store_trend_report(db, ids[0], [r.match_id for r in replays], payload)
    player = db.get(Player, ids[0])
    shown = coach.trend_page_data(db, player, None)["report"]
    inst = shown["good"][0]["instances"]
    assert inst[0]["href"] == f"/replays/{replays[0].match_uuid}/coach?player={ids[0]}&round=1&t=10.0"
    assert inst[1]["href"] == f"/replays/{replays[0].match_uuid}/coach?player={ids[0]}&round=2"
    assert inst[0]["match_uuid"] == str(replays[0].match_uuid) and inst[0]["map"]
    assert inst[0]["caption"] == f"The enemy {mp.agent} was there"
    assert shown["out_of_date"] is False
    make_replay(db, rounds=3, player_ids=ids, played=T0 + timedelta(days=30))
    newest = db.query(Replay).order_by(Replay.id.desc()).first()
    coach.store_report(db, newest.match_id, ids[0], {"playbook_version": "1", "model": "m", "points": []})
    assert coach.trend_page_data(db, player, None)["report"]["out_of_date"] is True
    assert coach.has_trend_report(db, ids[0]) is True
    assert coach.has_trend_report(db, ids[1]) is False


def _named_caption_report(db, unlink):
    """A trend over five matches whose first moment's caption names an enemy of the first match; then the replays
    at `unlink` (indexes) lose their link. Returns (ids, replays, the enemy's name)."""
    ids, replays = build(db, 5)
    from app.models import Player
    name = db.get(Player, ids[7]).display_name
    payload = trend_payload(replays)
    payload["points"][0]["instances"][0]["caption"] = f"{name} was there"
    payload["points"][0]["instances"][2]["caption"] = f"{name} again"
    coach.store_trend_report(db, ids[0], [r.match_id for r in replays], payload)
    for i in unlink:
        replays[i].match_id = None
    db.commit()
    return ids, replays, name


def test_an_unlinked_covered_match_keeps_its_scrub_and_its_map(db):
    from app.models import Player
    ids, replays, name = _named_caption_report(db, unlink=[0])
    shown = coach.trend_page_data(db, db.get(Player, ids[0]), None)["report"]
    first = shown["good"][0]["instances"][0]
    assert first["caption"] == "The enemy Jett was there" and name not in first["caption"]
    assert first["map"]
    assert shown["good"][0]["instances"][2]["caption"] == "The enemy Jett again"
    assert shown["matches"][0]["uuid"] == str(replays[0].match_uuid)       # the page still links it


def test_two_unlinked_covered_matches_still_never_show_a_real_name(db):
    from app.models import Player
    ids, replays, name = _named_caption_report(db, unlink=[0, 2])
    shown = coach.trend_page_data(db, db.get(Player, ids[0]), None)["report"]
    for inst in shown["good"][0]["instances"]:
        assert name not in inst["caption"]
    assert shown["good"][0]["instances"][0]["caption"] == "The enemy Jett was there"


def test_a_deleted_replay_row_also_keeps_the_scrub(db):
    from app.models import Player
    ids, replays, name = _named_caption_report(db, unlink=[0])
    db.delete(replays[0])
    db.commit()
    shown = coach.trend_page_data(db, db.get(Player, ids[0]), None)["report"]
    assert shown["good"][0]["instances"][0]["caption"] == "The enemy Jett was there"


def test_trend_prompt_data_scrubs_after_an_unlink(db):
    from app.models import Player
    ids, replays, name = _named_caption_report(db, unlink=[0])
    report = coach.get_trend_report(db, ids[0])
    data = coach.trend_prompt_data(db, report.id)
    assert name not in data["report"]["good"][0]["instances"][0]["caption"]


def test_page_data_without_a_report_is_none(db):
    ids, replays = build(db, 5)
    from app.models import Player
    data = coach.trend_page_data(db, db.get(Player, ids[0]), None)
    assert data["report"] is None and data["player"]["id"] == ids[0]


def test_trend_feedback_round_trips_and_is_checked(db):
    ids, replays = build(db, 5)
    from app.models import Player
    report = coach.store_trend_report(db, ids[0], [r.match_id for r in replays], trend_payload(replays))
    point = db.query(CoachPoint).filter_by(report_id=report.id, polarity="good").one()
    coach.save_trend_feedback(db, ids[0], point.id, ids[1], {0: ("wrong", "no", None, None)}, "overall note")
    shown = coach.trend_page_data(db, db.get(Player, ids[0]), None, ids[1])["report"]["good"][0]
    assert shown["disputed"] is True
    assert shown["instances"][0]["feedback"][0]["verdict"] == "wrong"
    assert shown["feedback"][0]["note"] == "overall note"
    assert shown["mine"][0]["note"] == "no" and shown["mine"][None]["note"] == "overall note"
    with pytest.raises(coach.ReportError):
        coach.save_trend_feedback(db, ids[0], point.id, ids[1], {0: (None, None, "Market", None)}, None)
    with pytest.raises(LookupError):
        coach.save_trend_feedback(db, ids[2], point.id, ids[1], {}, None)
    prompt = coach.trend_prompt_data(db, report.id)
    assert prompt["report"]["id"] == report.id
    match_report = db.query(CoachReport).filter_by(kind="match").first()
    assert coach.trend_prompt_data(db, match_report.id) is None
