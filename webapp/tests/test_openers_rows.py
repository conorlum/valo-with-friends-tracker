"""app.services.openers.replay_rows: one replay's opener rows from synthetic blobs on in-memory SQLite."""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.models import Match, MatchPlayer, Player, Round
from app.models.match import MatchSource, Team
from app.models.replay import Replay, ReplayPlayer, ReplayRound, ReplayRoundControl
from app.models.round import RoundPlayerStat
from app.replays import control_format as cf
from app.replays import format as fmt
from app.replays import layouts
from app.services import openers

HZ = 16
KEYS = {"replay_id", "round_number", "slot", "match_id", "match_player_id", "asset_key", "side", "team_group",
        "team_won", "round_type", "opener", "entered_at", "contact_t", "contact_kind", "first_duel",
        "util_casts", "control_margin", "control_fp", "recipe", "linked_at", "stamp"}
TABLES = [Player.__table__, Match.__table__, MatchPlayer.__table__, Round.__table__, RoundPlayerStat.__table__,
          Replay.__table__, ReplayRound.__table__, ReplayRoundControl.__table__, ReplayPlayer.__table__]


def fake_region(asset_key, map_name, painted, callouts):
    return lambda u, v, z=None: "A" if u < 3000 else "B"


def blob_for():
    n = 3 * HZ
    # one second at the start point (spawn), then out to a far region
    m = HZ
    tracks = {str(s): [fmt.encode_segment(0.0, [100] * m + [2000 if s < 5 else 4000] * (n - m), [500] * n, [0] * n)]
              for s in range(10)}
    return {"v": 1, "hz": HZ, "players": [{"slot": s, "agent": "X", "side": "A" if s < 5 else "B"}
                                          for s in range(10)],
            "tracks": tracks, "alive": {}, "kills": [], "util": []}


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(openers.extract, "region_lookup", fake_region)
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine, tables=TABLES)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()
    engine.dispose()


def build(db, status="linked", rounds=(1, 2), loadouts=None, with_match=True):
    loadouts = loadouts or {1: (800, 800), 2: (4500, 4000)}
    match = Match(external_id="m", source=MatchSource.SCRAPED, map_name="Ascent")
    db.add(match)
    db.flush()
    mps = []
    for s in range(10):
        player = Player(display_name=f"p{s}")
        db.add(player)
        db.flush()
        mp = MatchPlayer(match_id=match.id, player_id=player.id, agent="X",
                         team=Team.TEAM_1 if s < 5 else Team.TEAM_2)
        db.add(mp)
        db.flush()
        mps.append(mp)
    for n in (1, 2):
        rnd = Round(match_id=match.id, round_number=n, outcome="Team A Elimination Win")
        db.add(rnd)
        db.flush()
        for s, mp in enumerate(mps):
            db.add(RoundPlayerStat(round_id=rnd.id, match_player_id=mp.id, loadout=loadouts[n][0 if s < 5 else 1]))
    replay = Replay(match_uuid="11111111-1111-1111-1111-111111111111", match_id=match.id if with_match else None,
                    map_name="Ascent", round_count=2, format_version=1, recipe="rcp", game_branch="release-13.08",
                    source_sha256="s", source="upload", link_status=status, link_inputs={},
                    link_report={"side_to_team": {"A": "team-1", "B": "team-2"}})
    db.add(replay)
    db.flush()
    for s, mp in enumerate(mps):
        db.add(ReplayPlayer(replay_id=replay.id, slot=s, agent="X", side_group="A" if s < 5 else "B",
                            match_player_id=mp.id))
    for n in rounds:
        db.add(ReplayRound(replay_id=replay.id, round_number=n, data=fmt.encode_blob(blob_for())))
    db.commit()
    return replay, mps


def rows(db, replay):
    return openers.replay_rows(db, replay, {}, {}, "stamp1")


def test_rows_have_the_exact_keys_and_link_fields(db):
    replay, mps = build(db)
    out = rows(db, replay)
    assert len(out) == 20
    assert all(set(r) == KEYS for r in out)
    first = [r for r in out if r["round_number"] == 1]
    assert {r["team_group"] for r in first if r["slot"] < 5} == {"A"}
    assert {r["team_group"] for r in first if r["slot"] >= 5} == {"B"}
    assert {r["side"] for r in first if r["slot"] < 5} != {r["side"] for r in first if r["slot"] >= 5}
    assert {r["side"] for r in first} == {"attack", "defense"}
    assert all(r["team_won"] is (r["slot"] < 5) for r in out)
    assert all(r["asset_key"] == "Ascent" and r["stamp"] == "stamp1" and r["recipe"] == "rcp" for r in out)
    assert {r["match_player_id"] for r in out} == {mp.id for mp in mps}
    assert {r["opener"] for r in out} == {"A", "B"}


def _spy(monkeypatch):
    seen = []
    real = openers.extract.round_openers

    def spy(blob, region_of, uv_per_unit=None):
        seen.append(uv_per_unit)
        return real(blob, region_of, uv_per_unit)
    monkeypatch.setattr(openers.extract, "round_openers", spy)
    monkeypatch.setattr(openers, "_UV_PER_UNIT", None)
    return seen


def test_a_known_map_passes_its_uv_per_unit(db, monkeypatch):
    replay, _ = build(db)
    seen = _spy(monkeypatch)
    monkeypatch.setattr(openers, "load_maps", lambda: {"Ascent": type("M", (), {"x_mult": -0.0001})()})
    rows(db, replay)
    assert seen == [round(0.0001 * fmt.UV_SCALE, 5)] * 2


def test_an_unknown_map_passes_none(db, monkeypatch):
    replay, _ = build(db)
    seen = _spy(monkeypatch)
    monkeypatch.setattr(openers, "load_maps", lambda: {})
    rows(db, replay)
    assert seen == [None, None]


def test_the_map_table_is_read_once(db, monkeypatch):
    replay, _ = build(db)
    _spy(monkeypatch)
    calls = []
    monkeypatch.setattr(openers, "load_maps", lambda: calls.append(1) or {})
    rows(db, replay)
    assert len(calls) == 1


def test_round_type_follows_the_team_loadout(db):
    replay, _ = build(db)
    out = rows(db, replay)
    by = {(r["round_number"], r["team_group"]): r["round_type"] for r in out}
    assert by[(1, "A")] == by[(1, "B")] == "PISTOL"
    assert by[(2, "A")] == "FULL_BUY"
    assert by[(2, "B")] == "ECO"


def test_unlinked_or_unmatched_replay_has_no_rows(db):
    replay, _ = build(db, status="unlinked")
    assert rows(db, replay) == []


def test_a_layout_that_is_not_ok_has_no_rows(db, monkeypatch):
    replay, _ = build(db)
    monkeypatch.setattr(openers, "layout_of", lambda r: layouts.Selection("layout_pending", None))
    assert rows(db, replay) == []


def test_an_ok_control_row_gives_the_margin_and_fingerprint(db, monkeypatch):
    replay, _ = build(db)
    db.add(ReplayRoundControl(replay_id=replay.id, round_number=1, status="ok", fingerprint="fp1", data_version=1,
                              data=b"x", summary=cf.pack_summary({"cells": 1})))
    db.commit()
    monkeypatch.setattr(openers.extract, "control_margin", lambda summary, group: 0.25 if group == "A" else -0.25)
    out = rows(db, replay)
    r1 = [r for r in out if r["round_number"] == 1]
    assert {r["control_margin"] for r in r1 if r["team_group"] == "A"} == {0.25}
    assert {r["control_margin"] for r in r1 if r["team_group"] == "B"} == {-0.25}
    assert {r["control_fp"] for r in r1} == {"fp1"}
    r2 = [r for r in out if r["round_number"] == 2]
    assert {r["control_margin"] for r in r2} == {None} and {r["control_fp"] for r in r2} == {None}


def test_an_unreadable_summary_gives_no_margin(db):
    replay, _ = build(db)
    db.add(ReplayRoundControl(replay_id=replay.id, round_number=1, status="ok", fingerprint="fp1", data_version=1,
                              data=b"x", summary=b"junk"))
    db.commit()
    r1 = [r for r in rows(db, replay) if r["round_number"] == 1]
    assert {r["control_margin"] for r in r1} == {None} and {r["control_fp"] for r in r1} == {"fp1"}


def test_a_blob_that_fails_to_decode_is_skipped(db):
    replay, _ = build(db)
    db.get(ReplayRound, (replay.id, 1)).data = b"not gzip"
    db.commit()
    out = rows(db, replay)
    assert len(out) == 10 and {r["round_number"] for r in out} == {2}


def _replace_round_1(db, replay, blob):
    db.get(ReplayRound, (replay.id, 1)).data = fmt.encode_blob(blob)
    db.commit()


def test_a_round_whose_segment_arrays_differ_is_skipped_and_the_other_kept(db):
    replay, _ = build(db)
    blob = blob_for()
    blob["tracks"]["0"] = [{"t0": 0.0, "u": [100, 0], "v": [500, 0], "yaw": [0, 0], "z": [0]}]
    _replace_round_1(db, replay, blob)
    out = rows(db, replay)
    assert len(out) == 10 and {r["round_number"] for r in out} == {2}


def test_a_round_with_a_malformed_kills_row_is_skipped_and_the_other_kept(db):
    replay, _ = build(db)
    blob = blob_for()
    blob["kills"] = [{"killer": 0, "victim": 1}]  # no time
    _replace_round_1(db, replay, blob)
    out = rows(db, replay)
    assert len(out) == 10 and {r["round_number"] for r in out} == {2}


def test_a_round_with_a_malformed_player_is_skipped_and_the_other_kept(db):
    replay, _ = build(db)
    blob = blob_for()
    blob["players"][0] = {"agent": "X", "side": "A"}  # no slot
    _replace_round_1(db, replay, blob)
    out = rows(db, replay)
    assert len(out) == 10 and {r["round_number"] for r in out} == {2}


def test_the_stamp_changes_with_the_revision_and_the_layouts_file(monkeypatch):
    base = openers.paint_and_stamp()[2]
    assert openers.paint_and_stamp()[2] == base
    monkeypatch.setattr(openers.extract, "OPENER_REVISION", openers.extract.OPENER_REVISION + 1)
    revised = openers.paint_and_stamp()[2]
    assert revised != base
    monkeypatch.setattr(openers, "_layouts_bytes", lambda: b"{}")
    assert openers.paint_and_stamp()[2] not in (base, revised)
