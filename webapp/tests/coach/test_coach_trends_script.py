"""scripts/coach_trends.py: refusals before any work, the run order, storing, and the model call it makes."""

import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.coach import playbook, runner, snapshot, trends
from app.models import Player
from app.services import coach
from scripts import coach_feedback, coach_report
from scripts import coach_trends as script
from test_gap_patterns import T0, make_replay, players

BOOK = playbook.Playbook(version="3", themes=("trading",),
                         text="# Principles\nplay well\n\n# What you are doing\nold task\n\n# Rules\nr\n")


def make_matches(db, ids, reports):
    """One linked replay a day; reports[i] lists the players with a match report for replay i."""
    out = []
    for i, who in enumerate(reports):
        replay = make_replay(db, rounds=3, player_ids=ids, played=T0 + timedelta(days=i))
        for pid in who:
            coach.store_report(db, replay.match_id, pid, {"playbook_version": "1", "model": "m", "points": []})
        out.append(replay)
    return out


def fake_digest(k, uuid):
    names = ("rounds", "rounds_won", "kills", "deaths", "util_casts", "fights", "fights_won", "no_gun_deaths")
    counts = {name: 1 for name in names}
    counts["flags"] = {kind: 0 for kind in trends.FLAG_KINDS}
    return {"match": k, "uuid": uuid, "map": "Ascent", "counts": counts, "counts_id": f"m{k}-c"}


class FakeCall:
    def __init__(self):
        self.usage = coach_report.new_usage()
        self.usage["calls"] = 1
        self.models = set()
        self.denials = 0


@pytest.fixture
def rig(db, monkeypatch, tmp_path):
    ids = players(db)
    for pid, name in ((ids[0], "Alpha#1"), (ids[1], "Beta#2")):
        db.get(Player, pid).display_name = name
    db.commit()
    roster = tmp_path / "roster.json"
    roster.write_text(json.dumps(["Alpha#1", "Beta#2"]), encoding="utf-8")
    monkeypatch.setattr("scripts.coach_store_report.ROSTER", roster)

    events = []
    state = SimpleNamespace(db=db, ids=ids, events=events, fail_for=set(), call=FakeCall(), calls_used=[])

    class Shared:
        def __enter__(self):
            events.append(("session",))
            return db

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr("app.db.SessionLocal", Shared)
    monkeypatch.setattr(coach_report, "find_claude", lambda: "claude")
    monkeypatch.setattr(coach_report, "USAGE_LOG", tmp_path / "usage.jsonl")
    monkeypatch.setattr(script.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    monkeypatch.setattr(playbook, "load", lambda: BOOK)

    def fake_read(session, uuid, **kw):
        events.append(("read", uuid))
        return {"uuid": uuid}

    def fake_prepare(run_dir, k, data, player_id, player_name):
        events.append(("prepare", k, data["uuid"]))
        run = SimpleNamespace(k=k, uuid=data["uuid"], directory=Path(run_dir) / "matches" / str(k))
        return run, fake_digest(k, data["uuid"])

    def fake_generate(runs, run_dir, book, call_model, model_name, brief):
        events.append(("model", brief["player"]))
        state.calls_used.append(call_model)
        if brief["player"] in state.fail_for:
            raise runner.RunError("the model returned no trends")
        uuids = [r.uuid for r in runs]
        return {"kind": "cross_match", "playbook_version": book.version, "model": model_name, "matches": uuids,
                "data_gaps": {}, "dropped_points": 1, "dropped": [{"title": "Weak one", "problems": ["no moment"]}],
                "points": [{"polarity": "good", "theme": "trading", "title": "Good trend", "body": "Body.",
                            "instances": [{"round": 1, "match_uuid": uuids[0]}]}]}

    monkeypatch.setattr(snapshot, "read", fake_read)
    monkeypatch.setattr(trends, "prepare_match", fake_prepare)
    monkeypatch.setattr(runner, "generate_trends", fake_generate)
    monkeypatch.setattr(coach_report, "claude_call", lambda run_dir: state.call)
    state.tmp = tmp_path
    return state


def untouched(rig, capsys, code):
    """Refused before any read, model call or store."""
    assert code == 2
    assert not [e for e in rig.events if e[0] in ("read", "prepare", "model")]
    assert coach.trend_versions(rig.db, rig.ids[0]) == [] and coach.trend_versions(rig.db, rig.ids[1]) == []
    return capsys.readouterr().err


def test_off_roster_refuses_before_any_database_call(rig, capsys):
    make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 5)
    rig.events.clear()
    assert script.main(["Alpha#1", "Stranger#9"]) == 2
    assert rig.events == []
    err = capsys.readouterr().err
    assert "not on the roster" in err and "Stranger#9" in err


def test_matches_outside_five_to_ten_refuse(rig, capsys):
    for bad in ("4", "11", "0"):
        rig.events.clear()
        assert script.main(["Alpha#1", "--matches", bad]) == 2
        assert rig.events == []
    assert "5" in capsys.readouterr().err


def test_four_coached_replays_with_the_default_refuse_and_name_the_count(rig, capsys):
    make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 4)
    err = untouched(rig, capsys, script.main(["Alpha#1"]))
    assert "refused: Alpha#1 has 4 coached replays; a trend needs at least 5" in err


def test_a_second_player_with_four_refuses_the_whole_batch(rig, capsys):
    a, b = rig.ids[0], rig.ids[1]
    make_matches(rig.db, rig.ids, [[a, b]] * 4 + [[a]])
    err = untouched(rig, capsys, script.main(["Alpha#1", "Beta#2"]))
    assert "Beta#2 has 4 coached replays" in err and "Alpha#1 has" not in err


def test_a_duplicate_player_refuses(rig, capsys):
    make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 5)
    untouched(rig, capsys, script.main(["Alpha#1", "alpha#1"]))


@pytest.mark.parametrize("message", ["the playbook's front block needs a version 0", "the playbook has no principles"])
def test_a_refused_playbook_refuses(rig, capsys, monkeypatch, message):
    make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 5)

    def refuse():
        raise playbook.PlaybookError(message)

    monkeypatch.setattr(playbook, "load", refuse)
    assert message in untouched(rig, capsys, script.main(["Alpha#1"]))


def test_an_unknown_name_off_the_database_refuses(rig, capsys, tmp_path, monkeypatch):
    (tmp_path / "roster.json").write_text(json.dumps(["Alpha#1", "Gamma#3"]), encoding="utf-8")
    make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 5)
    untouched(rig, capsys, script.main(["Alpha#1", "Gamma#3"]))


def test_prompt_only_writes_the_prompt_and_calls_no_model(rig, capsys):
    make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 5)
    assert script.main(["Alpha#1", "--prompt-only"]) == 0
    out = capsys.readouterr().out
    run_dir = rig.tmp / "tmp" / "valo-coach" / f"trends-p{rig.ids[0]}"
    text = (run_dir / "prompt.txt").read_text(encoding="utf-8")
    assert "The trend task" in text and (run_dir / "brief.json").exists()
    assert str(run_dir / "prompt.txt") in out and f"{len(text)} characters" in out and f"{len(text) // 4} tokens" in out
    assert not [e for e in rig.events if e[0] == "model"] and rig.calls_used == []
    assert coach.trend_versions(rig.db, rig.ids[0]) == []


def test_matches_are_read_oldest_first_and_numbered_from_one(rig):
    replays = make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 6)
    assert script.main(["Alpha#1", "--prompt-only"]) == 0
    reads = [e[1] for e in rig.events if e[0] == "read"]
    assert reads == [str(r.match_uuid) for r in replays[1:]]      # the five newest, oldest first
    assert [e[1] for e in rig.events if e[0] == "prepare"] == [1, 2, 3, 4, 5]


def test_dry_run_prints_the_payload_and_stores_nothing(rig, capsys):
    make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 5)
    assert script.main(["Alpha#1", "--dry-run"]) == 0
    out = capsys.readouterr()
    assert '"kind": "cross_match"' in out.out and "Weak one" in out.err and "no moment" in out.err
    assert coach.trend_versions(rig.db, rig.ids[0]) == []


def test_a_full_run_stores_version_one_then_two(rig, capsys):
    replays = make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 5)
    assert script.main(["Alpha#1"]) == 0
    assert "published version 1: /players/Alpha%231/coach" in capsys.readouterr().out
    assert script.main(["Alpha#1"]) == 0
    assert "published version 2: /players/Alpha%231/coach" in capsys.readouterr().out
    assert coach.trend_versions(rig.db, rig.ids[0]) == [1, 2]
    from app.models.coach import CoachReportMatch
    stored = coach.get_trend_report(rig.db, rig.ids[0], 2)
    covered = rig.db.query(CoachReportMatch).filter_by(report_id=stored.id).order_by(CoachReportMatch.position).all()
    assert [m.match_id for m in covered] == [r.match_id for r in replays]
    run_dir = rig.tmp / "tmp" / "valo-coach" / f"trends-p{rig.ids[0]}"
    assert (run_dir / "payload.json").exists() and (run_dir / "usage.json").exists()
    assert (rig.tmp / "usage.jsonl").exists()
    assert list((rig.tmp / "tmp" / "valo-coach").glob(f"trends-p{rig.ids[0]}-payload-*.json"))      # moved aside


def test_two_players_run_in_sequence_and_a_failure_leaves_the_other(rig, capsys):
    a, b = rig.ids[0], rig.ids[1]
    make_matches(rig.db, rig.ids, [[a, b]] * 5)
    rig.fail_for = {"Alpha#1"}
    assert script.main(["Alpha#1", "Beta#2"]) == 1
    assert [e[1] for e in rig.events if e[0] == "model"] == ["Alpha#1", "Beta#2"]
    assert coach.trend_versions(rig.db, a) == [] and coach.trend_versions(rig.db, b) == [1]
    reads = [e for e in rig.events if e[0] in ("read", "model")]
    assert [e[0] for e in reads] == ["read"] * 5 + ["model"] + ["read"] * 5 + ["model"]      # never interleaved


def test_the_model_call_is_coach_reports_with_its_pinned_model(rig):
    make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 5)
    assert script.main(["Alpha#1", "--dry-run"]) == 0
    assert rig.calls_used == [rig.call]      # what coach_report.claude_call returned
    assert (coach_report.MODEL, coach_report.EFFORT) == ("claude-opus-5-5", "medium")
    assert not hasattr(script, "MODEL") and not hasattr(script, "EFFORT")
    source = Path(script.__file__).read_text(encoding="utf-8")
    assert "coach_report.claude_call" in source and "claude-opus" not in source
    assert "skip" not in source.lower().replace("skipped", "")


def test_the_models_folder_holds_only_q(rig):
    make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 5)
    assert script.main(["Alpha#1", "--dry-run"]) == 0
    model = rig.tmp / "tmp" / "valo-coach" / f"trends-p{rig.ids[0]}" / "model"
    assert [p.name for p in model.iterdir()] == ["q"]
    assert "--trend" in (model / "q").read_text(encoding="utf-8")


def test_a_missing_claude_refuses_before_the_database_unless_prompt_only(rig, monkeypatch):
    make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 5)
    monkeypatch.setattr(coach_report, "find_claude", lambda: None)
    rig.events.clear()
    assert script.main(["Alpha#1"]) == 2 and rig.events == []
    assert script.main(["Alpha#1", "--prompt-only"]) == 0


def stored_payload(rig, tmp_path, replays, **over):
    uuids = [str(r.match_uuid) for r in replays]
    payload = {"kind": "cross_match", "playbook_version": "3", "model": "m", "matches": uuids,
               "points": [{"polarity": "good", "theme": "trading", "title": "Good trend", "body": "Body.",
                           "instances": [{"round": 1, "match_uuid": uuids[0]}]}], **over}
    path = tmp_path / "earlier-payload.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path, payload


def nothing_called(rig):
    return not [e for e in rig.events if e[0] in ("read", "prepare", "model")] and rig.calls_used == []


def test_store_payload_stores_version_one_in_the_payloads_order(rig, capsys, tmp_path, monkeypatch):
    replays = make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 5)
    path, _ = stored_payload(rig, tmp_path, list(reversed(replays)))
    monkeypatch.setattr(coach_report, "find_claude", lambda: None)      # no model is needed
    assert script.main(["Alpha#1", "--store-payload", str(path)]) == 0
    assert "published version 1: /players/Alpha%231/coach" in capsys.readouterr().out
    assert nothing_called(rig)
    from app.models.coach import CoachReportMatch
    stored = coach.get_trend_report(rig.db, rig.ids[0], 1)
    covered = rig.db.query(CoachReportMatch).filter_by(report_id=stored.id).order_by(CoachReportMatch.position).all()
    assert [m.match_id for m in covered] == [r.match_id for r in reversed(replays)]
    assert [m.position for m in covered] == [1, 2, 3, 4, 5]


def test_store_payload_is_exclusive_with_the_other_modes(rig, tmp_path):
    replays = make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 5)
    path, _ = stored_payload(rig, tmp_path, replays)
    for other in ("--dry-run", "--prompt-only"):
        with pytest.raises(SystemExit) as stop:
            script.main(["Alpha#1", "--store-payload", str(path), other])
        assert stop.value.code == 2
    assert coach.trend_versions(rig.db, rig.ids[0]) == [] and nothing_called(rig)


def refused_store(rig, capsys, argv):
    assert script.main(argv) == 2
    assert coach.trend_versions(rig.db, rig.ids[0]) == [] and coach.trend_versions(rig.db, rig.ids[1]) == []
    assert nothing_called(rig)
    return capsys.readouterr().err


def test_store_payload_refuses_a_player_off_the_roster_and_more_than_one_name(rig, capsys, tmp_path):
    replays = make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 5)
    path, _ = stored_payload(rig, tmp_path, replays)
    assert "not on the roster" in refused_store(rig, capsys, ["Stranger#9", "--store-payload", str(path)])
    assert "exactly one" in refused_store(rig, capsys, ["Alpha#1", "Beta#2", "--store-payload", str(path)])


def test_store_payload_refuses_a_missing_or_unreadable_file_and_a_match_report(rig, capsys, tmp_path):
    replays = make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 5)
    refused_store(rig, capsys, ["Alpha#1", "--store-payload", str(tmp_path / "nope.json")])
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    refused_store(rig, capsys, ["Alpha#1", "--store-payload", str(bad)])
    path, _ = stored_payload(rig, tmp_path, replays, kind="single_match")
    assert "cross_match" in refused_store(rig, capsys, ["Alpha#1", "--store-payload", str(path)])
    path, payload = stored_payload(rig, tmp_path, replays)
    del payload["kind"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    refused_store(rig, capsys, ["Alpha#1", "--store-payload", str(path)])


def test_store_payload_refuses_matches_that_do_not_resolve(rig, capsys, tmp_path):
    from app.models import MatchPlayer, ReplayPlayer
    replays = make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 5)
    uuids = [str(r.match_uuid) for r in replays]
    unknown = [*uuids[:4], "00000000-0000-4000-8000-000000000000"]
    for matches in (unknown, [*uuids[:4], "not-a-uuid"], [*uuids[:4], uuids[0]]):
        path, _ = stored_payload(rig, tmp_path, replays, matches=matches)
        refused_store(rig, capsys, ["Alpha#1", "--store-payload", str(path)])
    # a replay that is no longer linked
    replays[4].match_id = None
    rig.db.commit()
    path, _ = stored_payload(rig, tmp_path, replays)
    assert "linked replay" in refused_store(rig, capsys, ["Alpha#1", "--store-payload", str(path)])
    # a linked match the player did not play in
    replays = make_matches(rig.db, rig.ids, [[rig.ids[0]]])
    mine = [m.id for m in rig.db.query(MatchPlayer).filter_by(match_id=replays[0].match_id, player_id=rig.ids[0])]
    rig.db.query(ReplayPlayer).filter(ReplayPlayer.match_player_id.in_(mine)).update(
        {ReplayPlayer.match_player_id: None}, synchronize_session=False)
    rig.db.query(MatchPlayer).filter(MatchPlayer.id.in_(mine)).delete(synchronize_session=False)
    rig.db.commit()
    path, _ = stored_payload(rig, tmp_path, replays)
    assert "did not play" in refused_store(rig, capsys, ["Alpha#1", "--store-payload", str(path)])


def test_store_payload_refuses_what_validate_refuses(rig, capsys, tmp_path):
    replays = make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 5)
    path, payload = stored_payload(rig, tmp_path, replays)
    payload["points"][0]["instances"][0]["match_uuid"] = "00000000-0000-4000-8000-000000000001"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert "covered matches" in refused_store(rig, capsys, ["Alpha#1", "--store-payload", str(path)])
    path, _ = stored_payload(rig, tmp_path, replays, playbook_version="")
    refused_store(rig, capsys, ["Alpha#1", "--store-payload", str(path)])


def test_the_store_failure_and_the_dry_run_name_the_command(rig, capsys, monkeypatch):
    make_matches(rig.db, rig.ids, [[rig.ids[0]]] * 5)
    run_dir = rig.tmp / "tmp" / "valo-coach" / f"trends-p{rig.ids[0]}"
    assert script.main(["Alpha#1", "--dry-run"]) == 0
    out = capsys.readouterr()
    command = f'coach-trends "Alpha#1" --store-payload "{run_dir / "payload.json"}"'
    assert command in out.err and '"kind": "cross_match"' in out.out
    monkeypatch.setattr(coach, "store_trend_report", lambda *a: (_ for _ in ()).throw(RuntimeError("db down")))
    assert script.main(["Alpha#1"]) == 1
    err = capsys.readouterr().err
    assert "not stored: db down" in err and command in err


def test_open_feedback_returns_the_kind_and_the_list_prints_a_players_page(rig, capsys, monkeypatch):
    a, b = rig.ids[0], rig.ids[1]
    replays = make_matches(rig.db, rig.ids, [[a]] * 5)
    payload = {"playbook_version": "1", "model": "m", "matches": [str(r.match_uuid) for r in replays], "points": [
        {"polarity": "good", "theme": "trading", "title": "T", "body": "B",
         "instances": [{"round": 1, "match_uuid": str(replays[0].match_uuid)}]}]}
    report = coach.store_trend_report(rig.db, a, [r.match_id for r in replays], payload)
    from app.models.coach import CoachPoint
    point = rig.db.query(CoachPoint).filter_by(report_id=report.id).one()
    coach.save_trend_feedback(rig.db, a, point.id, b, {0: ("wrong", "no", None, None)}, "a note")
    rows = coach.open_feedback(rig.db)
    assert [(r["kind"], r["match_uuid"]) for r in rows] == [("cross_match", None)]
    monkeypatch.setattr(sys, "argv", ["coach_feedback.py", "list"])
    assert coach_feedback.main() == 0
    assert "/players/Alpha%231/coach" in capsys.readouterr().out
