"""W5: the control-value DB layer (condense, current records, corpus key, build, usage), on SQLite."""
import base64
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.coach import areas
from app.control import encode
from app.controlvalue import record, values
from app.db import Base
from app.models import AccountGroup, AccountGroupMember, Friendship, Match, MatchPlayer, Player, Round
from app.models.control_value import ControlValueBuild, ControlValueBuildCells, ReplayRoundControlValue
from app.models.match import MatchSource, Team
from app.models.replay import Replay, ReplayPlayer, ReplayRound, ReplayRoundControl, UtilModel
from app.replays import control_format as cf
from app.replays import format as fmt
from app.replays import layouts
from app.services import control_value_store as store
from app.services import replay_control, replay_view, util_model

TABLES = [Player, Match, MatchPlayer, Round, Replay, ReplayPlayer, ReplayRound, ReplayRoundControl, UtilModel,
          Friendship, AccountGroup, AccountGroupMember, ReplayRoundControlValue, ControlValueBuild,
          ControlValueBuildCells]
KEY = layouts.layout_for("Ascent", "release-13.08").layout.asset_key
SIDES = {"A": "defense", "B": "attack"}
V = 0.5 / 128 * fmt.UV_SCALE


def _u(cell):
    return (cell + 0.5) / 128 * fmt.UV_SCALE


CALLOUTS = {KEY: [{"name": "X", "u": _u(4), "v": V, "super": "A"}, {"name": "Y", "u": _u(15), "v": V, "super": "A"},
                  {"name": "Z", "u": _u(25), "v": V, "super": "A"}]}
WALK = list(range(30))
FRAMES = np.zeros((13, 30), dtype=np.uint8)
FRAMES[:, 0:10] = 3
FRAMES[:, 10:20] = 6
FRAMES[:, 20:30] = 8
UNK = np.zeros((13, 30), dtype=bool)
BLOB = {"v": 1, "t_start": 0.0,
        "alive": {str(s): [[0.0, 8.0 if s == 0 else None]] for s in range(10)}}
SLOT_TEAM = {s: "team-1" if s < 5 else "team-2" for s in range(10)}
CFP = {}


def control_blob(unknown=True):
    ticks = np.arange(13, dtype=float)
    cps = encode.checkpoint_ticks(ticks)
    states, _ = encode.encode_states(FRAMES, cps)
    walk = np.zeros(cf.GRID * cf.GRID, bool)
    walk[WALK] = True
    header = {"hz": 16, "walk": base64.b64encode(np.packbits(walk).tobytes()).decode("ascii"),
              "ticks": [int(t * 16) for t in ticks], "t_start": 0.0, "t_decided": 12.0, "t_end": 12.0,
              "group_side": SIDES}
    streams = {"states": states, "coverage": b"", "control": b""}
    if unknown:
        unk, offsets = encode.encode_masks(UNK[:, None, :], cps)
        streams["unknown_a"] = streams["unknown_b"] = unk
        header["unknown_checkpoints"] = [[t, o, o] for t, o in zip(cps, offsets)]
    return cf.pack_data(header, streams)


@pytest.fixture
def env(tmp_path, monkeypatch):
    eng = create_engine("sqlite:///" + str(tmp_path / "cv.sqlite"))
    Base.metadata.create_all(eng, tables=[t.__table__ for t in TABLES])
    CFP.clear()
    monkeypatch.setattr(areas, "load_painted", lambda key, *a, **k: None)
    monkeypatch.setattr(areas, "_table", lambda: CALLOUTS)
    monkeypatch.setattr(replay_control, "round_fingerprint",
                        lambda replay, groups, n, heights=None, *, context=None:
                        CFP.get((replay.id, n), f"cfp-{replay.id}-{n}"))
    monkeypatch.setattr(replay_control, "resolve_current_geometry", lambda db, key: object())
    monkeypatch.setattr(util_model, "p_side", lambda *a, **k: 0.5)
    real_layout_for = layouts.layout_for

    def layout_for(map_name, branch, **kw):               # no map has a second layout yet: 14.00 stands in
        if branch == "release-14.00":
            return layouts.Selection("layout_pending", layouts.Layout("x", f"{map_name}_14_0", (14, 0), None, None))
        return real_layout_for(map_name, branch, **kw)

    monkeypatch.setattr(layouts, "layout_for", layout_for)
    factory = sessionmaker(bind=eng)
    with factory() as session:
        yield SimpleNamespace(db=session, factory=factory)
    eng.dispose()


def seed(db, i=1, rounds=(1,), plant_time=None, offset=2.0, branch="release-13.08", unknown=True,
         outcome="Team A Won", planted=None):
    players = [Player(display_name=f"P{i}-{s}#1") for s in range(10)]
    db.add_all(players)
    match = Match(external_id=f"m-{i}", source=MatchSource.SCRAPED, map_name="Ascent",
                  played_at=datetime(2026, 10, 1, tzinfo=timezone.utc))
    db.add(match)
    db.flush()
    replay = Replay(match_uuid=f"00000000-0000-0000-0000-{i:012d}", match_id=match.id, map_name="Ascent",
                    round_count=len(rounds), format_version=1, recipe="r", game_branch=branch, source_sha256="x",
                    source="upload", link_status="linked", link_inputs={}, clock_offset=offset,
                    linked_at=datetime(2026, 10, 2, tzinfo=timezone.utc))
    db.add(replay)
    db.flush()
    for slot in range(10):
        mp = MatchPlayer(match_id=match.id, player_id=players[slot].id, agent="Jett",
                         team=Team.TEAM_1 if slot < 5 else Team.TEAM_2)
        db.add(mp)
        db.flush()
        db.add(ReplayPlayer(replay_id=replay.id, slot=slot, agent="Jett", match_player_id=mp.id,
                            side_group="A" if slot < 5 else "B"))
    for n in rounds:
        db.add(Round(match_id=match.id, round_number=n, outcome=outcome, plant_time=plant_time,
                     planted=(plant_time is not None) if planted is None else planted))
        db.add(ReplayRound(replay_id=replay.id, round_number=n, data=fmt.encode_blob(BLOB)))
    db.flush()
    for n in rounds:
        db.add(ReplayRoundControl(replay_id=replay.id, round_number=n, status="ok", fingerprint=f"cfp-{replay.id}-{n}",
                                  data_version=cf.DATA_VERSION, data=control_blob(unknown), summary=b"s"))
    db.commit()
    return SimpleNamespace(replay=replay, match=match, players=players)


def side_players(s, attack="team-1"):
    t1 = sorted(p.id for p in s.players[:5])
    t2 = sorted(p.id for p in s.players[5:])
    return {"attack": t1, "defense": t2} if attack == "team-1" else {"attack": t2, "defense": t1}


def add_model(db, match_ids=()):
    db.merge(UtilModel(name="win", version=util_model.VERSION, key="model-1",
                       data={"key": "model-1", "excluded": list(match_ids)}))
    db.commit()


def records(env, replay_id):
    env.db.expire_all()
    return {r.round_number: r for r in env.db.scalars(
        select(ReplayRoundControlValue).where(ReplayRoundControlValue.replay_id == replay_id))}


# ---- fingerprint ----------------------------------------------------------

def test_record_fingerprint_sorts_players_and_reads_every_input():
    base = ("c", "a", "Team A Won", 10.0, 2.0, 7, {"attack": [3, 1], "defense": [2, 4]})
    fp = store.record_fingerprint(*base)
    assert len(fp) == 16
    assert fp == store.record_fingerprint("c", "a", "Team A Won", 10.0, 2.0, 7, {"attack": [1, 3], "defense": [4, 2]})
    for k, other in enumerate(("d", "b", "Team B Won", 11.0, 3.0, 8, {"attack": [1], "defense": [2, 4]})):
        changed = list(base)
        changed[k] = other
        assert store.record_fingerprint(*changed) != fp, k
    assert store.record_fingerprint("c", "a", "Team A Won", None, 2.0, 7, base[6]) != fp


# ---- record_for_round -----------------------------------------------------

def test_record_for_round_matches_the_record_w2_builds(env):
    s = seed(env.db, plant_time=10.0)
    inputs = store.replay_inputs(env.db, s.replay)
    rec, fp = store.record_for_round(inputs, 1)
    ca = record.cell_areas(KEY, WALK)
    expected = record.build_record(
        frames=FRAMES, unknown_a=UNK, unknown_b=UNK, times=[float(t) for t in range(13)], walk=WALK,
        t_decided=12.0, t_end=12.0, group_side=SIDES, cell_areas=ca,
        alive_steps=replay_view.alive_steps(BLOB, SLOT_TEAM, [], 2.0), attack_team="team-1", plant=8.0,
        winner_side="attack", side_players=side_players(s))
    assert rec == expected
    assert fp == store.record_fingerprint("cfp-1-1", ca.areas_hash, "Team A Won", 10.0, 2.0, s.match.id,
                                          side_players(s))


def test_blob_without_unknown_streams_is_stored_failed(env):
    s = seed(env.db, unknown=False)
    with pytest.raises(store.NoUnknown):
        store.record_for_round(store.replay_inputs(env.db, s.replay), 1)
    assert store.condense_replay(env.factory, s.replay.id) == "failed:no unknown streams"
    row = records(env, s.replay.id)[1]
    assert row.status == "failed" and row.error == "no unknown streams"
    assert row.data is None and row.area_states is None


# ---- condense -------------------------------------------------------------

def test_condense_writes_one_ok_record_per_round_and_a_second_run_writes_nothing(env, monkeypatch):
    s = seed(env.db, rounds=(1, 2, 13))
    assert store.condense_replay(env.factory, s.replay.id) == "ok:3"
    rows = records(env, s.replay.id)
    assert sorted(rows) == [1, 2, 13]
    for n, row in rows.items():
        assert row.status == "ok" and row.rules_version == record.RULES_VERSION
        assert row.control_fingerprint == f"cfp-{s.replay.id}-{n}"
        assert row.data and row.area_states
        rec = record.decode(row.data, row.area_states)
        assert rec["players"] == side_players(s, "team-1" if n <= 12 else "team-2")
    calls = []
    real = store.record_for_round
    monkeypatch.setattr(store, "record_for_round", lambda *a: calls.append(a) or real(*a))
    assert store.condense_replay(env.factory, s.replay.id) == "skipped:current"
    assert calls == []


def test_changed_control_fingerprint_or_plant_time_makes_the_replay_pending(env):
    s = seed(env.db)
    rid = s.replay.id
    assert store.pending_replay_ids(env.db, 5, set()) == [rid]
    assert store.pending_replay_ids(env.db, 5, {rid}) == []
    store.condense_replay(env.factory, rid)
    assert store.pending_replay_ids(env.db, 5, set()) == []
    env.db.execute(sa.update(ReplayRoundControl).values(fingerprint="changed"))
    env.db.commit()
    assert store.pending_replay_ids(env.db, 5, set()) == [rid]
    CFP[(rid, 1)] = "changed"
    assert store.condense_replay(env.factory, rid) == "ok:1"
    assert store.pending_replay_ids(env.db, 5, set()) == []
    env.db.execute(sa.update(Round).values(planted=True, plant_time=33.0))
    env.db.commit()
    assert store.pending_replay_ids(env.db, 5, set()) == [rid]
    assert store.condense_replay(env.factory, rid) == "ok:1"
    assert store.pending_replay_ids(env.db, 5, set()) == []


def test_pending_orders_newest_first_and_leaves_out_pending_layouts(env):
    a = seed(env.db, 1)
    b = seed(env.db, 2)
    c = seed(env.db, 3, branch="release-14.00")
    assert store.pending_replay_ids(env.db, 5, set()) == [b.replay.id, a.replay.id]
    assert store.pending_replay_ids(env.db, 1, set()) == [b.replay.id]
    assert store.condense_replay(env.factory, c.replay.id).startswith("skipped:")


def test_one_corrupt_blob_fails_that_round_only(env):
    s = seed(env.db, rounds=(1, 2, 3))
    env.db.execute(sa.update(ReplayRoundControl).where(ReplayRoundControl.round_number == 2).values(data=b"junk"))
    env.db.commit()
    status = store.condense_replay(env.factory, s.replay.id)
    assert status.startswith("ok:2:failed=1:")                 # R1 F12: the partial failure is in the status
    rows = records(env, s.replay.id)
    assert [rows[n].status for n in (1, 2, 3)] == ["ok", "failed", "ok"]
    assert rows[2].error and status.endswith(rows[2].error)
    assert store.pending_replay_ids(env.db, 5, set()) == []


def test_a_clean_condense_is_still_plain_ok_n_and_a_second_run_is_skipped(env):
    s = seed(env.db, rounds=(1, 2))
    assert store.condense_replay(env.factory, s.replay.id) == "ok:2"


# ---- R1 F6: one fingerprint read, written to both columns -----------------

def _interleave(env, monkeypatch, change):
    """Run `change(session)` after condense's own fingerprint read and before replay_inputs' read."""
    real = store.replay_inputs

    def wrapped(db, replay, rounds=None):
        with env.factory() as other:
            change(other)
            other.commit()
        return real(db, replay, rounds=rounds)

    monkeypatch.setattr(store, "replay_inputs", wrapped)
    return real


def test_control_row_rewritten_between_the_two_reads_leaves_a_current_record(env, monkeypatch):
    s = seed(env.db)
    rid = s.replay.id
    CFP[(rid, 1)] = "newer"
    real = _interleave(env, monkeypatch, lambda o: o.execute(
        sa.update(ReplayRoundControl).where(ReplayRoundControl.replay_id == rid).values(fingerprint="newer")))
    assert store.condense_replay(env.factory, rid) == "ok:1"
    row = records(env, rid)[1]
    assert row.control_fingerprint == "newer"                   # the one the blob was read with
    monkeypatch.setattr(store, "replay_inputs", real)
    assert store.pending_replay_ids(env.db, 5, set()) == []     # not flagged forever
    assert store.condense_replay(env.factory, rid) == "skipped:current"
    assert [(r.replay_id, r.round_number) for r, _ in store.current_rounds(env.db, KEY, with_data=False)] == [(rid, 1)]


def test_a_round_no_longer_ok_at_the_second_read_writes_no_stale_row(env, monkeypatch):
    s = seed(env.db, rounds=(1, 2))
    rid = s.replay.id
    real = _interleave(env, monkeypatch, lambda o: o.execute(
        sa.update(ReplayRoundControl).where(ReplayRoundControl.replay_id == rid,
                                            ReplayRoundControl.round_number == 2).values(status="failed")))
    assert store.condense_replay(env.factory, rid) == "ok:1"
    rows = records(env, rid)
    assert sorted(rows) == [1] and rows[1].status == "ok"
    monkeypatch.setattr(store, "replay_inputs", real)
    assert store.pending_replay_ids(env.db, 5, set()) == []     # the non-ok control row is not pending work


def test_every_round_gone_between_the_reads_is_skipped_not_an_error(env, monkeypatch):
    s = seed(env.db)
    rid = s.replay.id
    real = _interleave(env, monkeypatch, lambda o: o.execute(
        sa.update(ReplayRoundControl).where(ReplayRoundControl.replay_id == rid).values(status="failed")))
    assert store.condense_replay(env.factory, rid).startswith("skipped:")
    assert records(env, rid) == {}


def test_a_failed_round_stores_the_fingerprint_for_the_control_row_it_was_read_with(env, monkeypatch):
    s = seed(env.db, unknown=False)
    rid = s.replay.id
    CFP[(rid, 1)] = "newer"
    real = _interleave(env, monkeypatch, lambda o: o.execute(
        sa.update(ReplayRoundControl).where(ReplayRoundControl.replay_id == rid).values(fingerprint="newer")))
    assert store.condense_replay(env.factory, rid) == "failed:no unknown streams"
    row = records(env, rid)[1]
    assert row.control_fingerprint == "newer" and row.status == "failed"
    monkeypatch.setattr(store, "replay_inputs", real)
    assert store.pending_replay_ids(env.db, 5, set()) == []


# ---- R1 F4: the full check does not stop at the first pass ------------------

def test_a_change_only_python_can_see_reaches_every_replay_in_ceil_n_over_limit_passes(env, monkeypatch):
    limit = 2
    n = limit * store.PENDING_FACTOR + 3
    clock = [0.0]
    monkeypatch.setattr(store, "_clock", lambda: clock[0])
    for i in range(1, n + 1):
        store.condense_replay(env.factory, seed(env.db, i).replay.id)
    assert store.pending_replay_ids(env.db, limit, set()) == []
    table = {KEY: CALLOUTS[KEY] + [{"name": "W", "u": _u(28), "v": V, "super": "A"}]}
    monkeypatch.setattr(areas, "_table", lambda: table)         # the areas hash moves: SQL cannot see it
    clock[0] = store.FULL_CHECK_EVERY_S + 1                     # the hourly full check is due
    passes = 0
    while True:
        ids = store.pending_replay_ids(env.db, limit, set())
        if not ids:
            break
        passes += 1
        assert passes <= -(-n // limit), "more passes than ceil(N / limit)"
        for rid in ids:
            assert store.condense_replay(env.factory, rid).startswith("ok")
    assert passes == -(-n // limit)
    assert len(store.current_rounds(env.db, KEY, with_data=False)) == n


def test_the_full_check_runs_hourly_again_once_a_pass_has_found_nothing_left(env, monkeypatch):
    for i in range(1, 4):
        store.condense_replay(env.factory, seed(env.db, i).replay.id)
    calls = []
    real = store._moved_fingerprints
    monkeypatch.setattr(store, "_moved_fingerprints", lambda db, ids, cache: calls.append(len(ids)) or real(db, ids, cache))
    store.pending_replay_ids(env.db, 2, set())
    store.pending_replay_ids(env.db, 2, set())
    assert calls == [3, 3]                                      # 3 <= limit * 4 either way
    assert store._last_full is not None                         # the check completed with nothing over the limit


# ---- current rounds -------------------------------------------------------

def test_current_rounds_leaves_out_stale_control_and_pending_layouts(env):
    a = seed(env.db, 1)
    b = seed(env.db, 2)
    c = seed(env.db, 3)
    for s in (a, b, c):
        store.condense_replay(env.factory, s.replay.id)
    got = store.current_rounds(env.db, KEY, with_data=False)
    assert [(r.replay_id, r.round_number) for r, _ in got] == [(a.replay.id, 1), (b.replay.id, 1), (c.replay.id, 1)]
    assert [rep.id for _, rep in got] == [a.replay.id, b.replay.id, c.replay.id]
    assert "data" in sa.inspect(got[0][0]).unloaded and "area_states" in sa.inspect(got[0][0]).unloaded
    full = store.current_rounds(env.db, KEY, with_data=True)
    assert full[0][0].data and full[0][0].area_states
    CFP[(b.replay.id, 1)] = "newer"                       # b's control row is stale
    env.db.execute(sa.update(Replay).where(Replay.id == c.replay.id).values(game_branch="release-14.00"))
    env.db.commit()
    env.db.expire_all()
    got = store.current_rounds(env.db, KEY, with_data=False)
    assert [r.replay_id for r, _ in got] == [a.replay.id]
    env.db.execute(sa.update(Round).where(Round.match_id == a.match.id).values(outcome="Team B Won"))
    env.db.commit()
    assert store.current_rounds(env.db, KEY, with_data=False) == []      # the record fingerprint moved on


# ---- R2 ruling 3: a phantom plant is not a plant (scoring/plant_window.effective_plant_time) ----------------

def test_a_phantom_plant_is_no_plant_in_the_record_and_its_fingerprint(env):
    s = seed(env.db, plant_time=10.0, planted=True, outcome="Team A Time Win")
    inputs = store.replay_inputs(env.db, s.replay)
    rec, fp = store.record_for_round(inputs, 1)
    assert rec["plant"] is None
    assert fp == store.record_fingerprint("cfp-1-1", inputs.areas_hash, "Team A Time Win", None, 2.0, s.match.id,
                                          side_players(s))
    assert all(w["key"].startswith("pre:") for w in rec["windows"])          # no post-plant windows


def test_a_plant_time_without_the_planted_flag_is_no_plant(env):
    s = seed(env.db, plant_time=10.0, planted=False)
    assert store.record_for_round(store.replay_inputs(env.db, s.replay), 1)[0]["plant"] is None


def test_a_real_plant_still_reads_its_time_minus_the_offset(env):
    s = seed(env.db, plant_time=10.0, planted=True, outcome="Team A Won")
    assert store.record_for_round(store.replay_inputs(env.db, s.replay), 1)[0]["plant"] == 8.0


def test_the_expected_fingerprint_follows_the_effective_plant_time(env):
    s = seed(env.db, plant_time=10.0, planted=True, outcome="Team A Time Win")
    rid = s.replay.id
    assert store.condense_replay(env.factory, rid) == "ok:1"
    assert store.pending_replay_ids(env.db, 5, set()) == []
    env.db.execute(sa.update(Round).values(plant_time=44.0))                  # still phantom: nothing changed
    env.db.commit()
    assert store.pending_replay_ids(env.db, 5, set()) == []
    env.db.execute(sa.update(Round).values(outcome="Team A Won"))             # now a real plant: the record is stale
    env.db.commit()
    assert store.pending_replay_ids(env.db, 5, set()) == [rid]


# ---- R2 ruling 2: a layout is not rebuilt until it is complete ---------------------------------------------

def _held(env):
    env.db.expire_all()
    return store.incomplete_replays(env.db, KEY)


def test_a_layout_with_every_record_current_is_complete(env):
    for i in (1, 2):
        store.condense_replay(env.factory, seed(env.db, i).replay.id)
    assert _held(env) == []


def test_an_ok_control_row_stale_against_the_current_fingerprint_holds_the_layout(env):
    a, b = seed(env.db, 1), seed(env.db, 2)
    for s in (a, b):
        store.condense_replay(env.factory, s.replay.id)
    CFP[(b.replay.id, 1)] = "newer"                                  # a CONTROL_REVISION / geometry change
    assert _held(env) == [b.replay.id]


def test_a_failed_control_row_does_not_hold_the_layout(env):
    a, b = seed(env.db, 1), seed(env.db, 2)
    for s in (a, b):
        store.condense_replay(env.factory, s.replay.id)
    CFP[(b.replay.id, 1)] = "newer"
    env.db.execute(sa.update(ReplayRoundControl).where(ReplayRoundControl.replay_id == b.replay.id)
                   .values(status="failed"))
    env.db.commit()
    assert _held(env) == []


def test_a_round_with_no_control_row_yet_holds_but_a_replay_with_none_at_all_does_not(env):
    s = seed(env.db, 1, rounds=(1, 2))
    store.condense_replay(env.factory, s.replay.id)
    env.db.execute(sa.delete(ReplayRoundControl).where(ReplayRoundControl.round_number == 2))
    env.db.commit()
    assert _held(env) == [s.replay.id]                               # being processed: round 2 will get a row
    env.db.execute(sa.delete(ReplayRoundControl))
    env.db.commit()
    assert _held(env) == []                                          # control never touched it: not waited for


def test_an_ok_current_control_row_with_no_record_holds_until_condensed(env):
    s = seed(env.db, 1)
    assert _held(env) == [s.replay.id]
    store.condense_replay(env.factory, s.replay.id)
    assert _held(env) == []


def test_a_stale_record_holds_and_a_failed_record_does_not(env):
    s = seed(env.db, 1)
    store.condense_replay(env.factory, s.replay.id)
    env.db.execute(sa.update(Round).values(outcome="Team B Won"))    # the record's fingerprint moved
    env.db.commit()
    assert _held(env) == [s.replay.id]
    f = seed(env.db, 2, unknown=False)
    store.condense_replay(env.factory, f.replay.id)                  # stored failed
    assert f.replay.id not in _held(env)


def test_a_record_made_under_other_rules_holds(env):
    s = seed(env.db, 1)
    store.condense_replay(env.factory, s.replay.id)
    env.db.execute(sa.update(ReplayRoundControlValue).values(rules_version=record.RULES_VERSION - 1))
    env.db.commit()
    assert _held(env) == [s.replay.id]


def test_pending_layouts_are_not_waited_for(env):
    seed(env.db, 1, branch="release-14.00")
    assert _held(env) == []


def test_rebuild_due_and_rebuild_hold_while_a_control_recompute_is_under_way(env):
    shapes = _build_corpus(env)
    assert store.rebuild(env.factory, KEY).startswith("ok:")
    c = shapes[2]
    CFP[(c.replay.id, 1)] = "newer"                                  # c's control row goes stale
    CFP[(c.replay.id, 13)] = "newer"
    for s in shapes:
        _age(env, s.replay.id, 500)
    assert store.rebuild_due(env.db, KEY) is False                   # the key moved (c dropped out) but it is held
    assert store.rebuild(env.factory, KEY) == "skipped:incomplete"
    env.db.expire_all()
    meta, stale = store.read_meta(env.db, KEY)
    assert meta["rounds"] == 6 and stale is True                     # the stored build stays, with the note
    env.db.execute(sa.update(ReplayRoundControl).where(ReplayRoundControl.replay_id == c.replay.id)
                   .values(fingerprint="newer"))
    env.db.commit()
    assert store.condense_replay(env.factory, c.replay.id) == "ok:2"
    for s in shapes:
        _age(env, s.replay.id, 500)
    assert store.rebuild_due(env.db, KEY) is True                    # complete again
    assert store.rebuild(env.factory, KEY).startswith("ok:")


def test_a_build_is_stale_while_held_even_when_the_keys_agree_only_because_rounds_dropped_out(env):
    a = seed(env.db, 1)
    add_model(env.db, [a.match.id])
    store.condense_replay(env.factory, a.replay.id)
    assert store.rebuild(env.factory, KEY).startswith("ok:")
    seed(env.db, 2)                                                  # a second replay: control ok, record not made yet
    store.clear_cache()
    env.db.expire_all()
    meta, stale = store.read_meta(env.db, KEY)
    assert meta is not None and stale is True


def test_asset_keys_lists_linked_ok_layouts(env):
    seed(env.db, 1)
    seed(env.db, 2, branch="release-14.00")
    assert store.asset_keys(env.db) == [KEY]


# ---- corpus key, rebuild_due, build, meta and cells -----------------------

def _age(env, replay_id, seconds):
    env.db.execute(sa.update(ReplayRoundControlValue).where(ReplayRoundControlValue.replay_id == replay_id)
                   .values(computed_at=datetime.now(timezone.utc) - timedelta(seconds=seconds)))
    env.db.commit()
    store.clear_cache()


def test_corpus_key_changes_with_rows_and_model(env):
    a = seed(env.db, 1)
    store.condense_replay(env.factory, a.replay.id)
    rows = store.current_rounds(env.db, KEY, with_data=False)
    m1, m2 = {"key": "m1"}, {"key": "m2"}
    k = store.corpus_key(rows, m1)
    assert k == store.corpus_key(rows, m1) and k != store.corpus_key(rows, m2) and k != store.corpus_key(rows, None)
    assert k != store.corpus_key([], m1)


def test_rebuild_due_waits_for_quiet_records_and_a_moved_key(env):
    s = seed(env.db)
    add_model(env.db, [s.match.id])
    store.condense_replay(env.factory, s.replay.id)
    _age(env, s.replay.id, 30)
    assert store.rebuild_due(env.db, KEY) is False
    _age(env, s.replay.id, 130)
    assert store.rebuild_due(env.db, KEY) is True
    assert store.rebuild(env.factory, KEY).startswith("ok:")
    env.db.expire_all()
    _age(env, s.replay.id, 500)
    assert store.rebuild_due(env.db, KEY) is False        # unchanged key


def _build_corpus(env, n=3):
    shapes = [seed(env.db, i, rounds=(1, 13), outcome="Team A Won" if i % 2 else "Team B Won")
              for i in range(1, n + 1)]
    add_model(env.db, [s.match.id for s in shapes])
    for s in shapes:
        store.condense_replay(env.factory, s.replay.id)
    return shapes


def test_rebuild_stores_meta_and_slices_and_never_builds_on_read(env, monkeypatch):
    shapes = _build_corpus(env)
    assert store.read_meta(env.db, KEY) == (None, True)
    assert store.read_cells(env.db, KEY, "attack", "pre:0") is None
    assert store.rebuild(env.factory, KEY) == "ok:6"
    env.db.expire_all()
    meta, stale = store.read_meta(env.db, KEY)
    assert stale is False and meta["rounds"] == 6 and meta["matches"] == 3
    sl = store.read_cells(env.db, KEY, "attack", "pre:0")
    assert set(sl) >= {"value", "lo", "hi", "label"} and len(sl["value"]) == len(meta["walk"])
    assert store.read_cells(env.db, KEY, "attack", "nope") is None
    assert store.rebuild(env.factory, KEY) == "skipped:current"
    # a new record moves the corpus key: stale, and the read path builds nothing
    built = {"n": 0}
    monkeypatch.setattr(values, "build", lambda *a, **k: built.__setitem__("n", built["n"] + 1))
    extra = seed(env.db, 9, rounds=(1, 13))
    store.condense_replay(env.factory, extra.replay.id)
    store.clear_cache()
    env.db.expire_all()
    meta2, stale2 = store.read_meta(env.db, KEY)
    assert stale2 is True and meta2 == meta
    assert built["n"] == 0


def test_read_cells_caches_what_it_decoded(env, monkeypatch):
    _build_corpus(env)
    store.rebuild(env.factory, KEY)
    env.db.expire_all()
    count = {"n": 0}
    real = values.unpack_slice
    monkeypatch.setattr(values, "unpack_slice", lambda data: count.__setitem__("n", count["n"] + 1) or real(data))
    first = store.read_cells(env.db, KEY, "defense", "pre:0")
    second = store.read_cells(env.db, KEY, "defense", "pre:0")
    assert count["n"] == 1 and first is second
    store.clear_cache()
    store.read_cells(env.db, KEY, "defense", "pre:0")
    assert count["n"] == 2


def test_slice_cache_holds_at_most_64(env):
    for i in range(70):
        store._remember_slice((KEY, "k", "attack", f"w{i}"), {"i": i})
    assert len(store._slices) == 64 and (KEY, "k", "attack", "w0") not in store._slices


# ---- usage ----------------------------------------------------------------

def test_usage_counts_only_rounds_with_a_circle_player_on_that_side(env):
    s = seed(env.db, rounds=(1, 13))
    store.condense_replay(env.factory, s.replay.id)
    me = s.players[0]                                       # team-1: attacks round 1, defends round 13
    got = store.usage(env.db, KEY, me.id)
    assert got["attack"]["pre:0"]["X"] == {"held": 0, "n": 1}       # X is held by the defense side
    assert got["defense"]["pre:0"]["X"] == {"held": 1, "n": 1}
    friend = s.players[5]                                   # team-2
    env.db.add(Friendship(owner_player_id=me.id, friend_player_id=friend.id))
    env.db.commit()
    store.clear_cache()
    both = store.usage(env.db, KEY, me.id)
    assert both["attack"]["pre:0"]["X"] == {"held": 0, "n": 2}
    assert both["defense"]["pre:0"]["X"] == {"held": 2, "n": 2}


def test_usage_any_counts_distinct_circle_rounds_held_in_at_least_one_window(env, monkeypatch):
    """R1 F8: "any" is a share of rounds (R18), not of (round, window) pairs; per-window figures are unchanged."""
    s = seed(env.db, rounds=(1, 13))
    store.condense_replay(env.factory, s.replay.id)
    me = s.players[0].id
    holders = [["defense", "defense"], ["attack", "attack", "defense"]]       # 2 windows, then 3
    calls = []

    def fake(data, states):
        windows = holders[len(calls)]
        calls.append(1)
        return {"players": {"attack": [me], "defense": [me]},
                "windows": [{"key": f"pre:{i}", "areas": {"X": h}} for i, h in enumerate(windows)]}

    monkeypatch.setattr(record, "decode", fake)
    got = store.usage(env.db, KEY, me)
    assert got["attack"]["any"]["X"] == {"held": 1, "n": 2}       # held in round 2 only; 2 rounds, not 5 windows
    assert got["defense"]["any"]["X"] == {"held": 2, "n": 2}
    assert got["attack"]["pre:0"]["X"] == {"held": 1, "n": 2}     # per-window figures as before
    assert got["attack"]["pre:2"]["X"] == {"held": 0, "n": 1}
    assert got["defense"]["pre:2"]["X"] == {"held": 1, "n": 1}


def test_usage_for_a_viewer_with_no_rounds_is_zeros(env):
    s = seed(env.db, rounds=(1, 13))
    store.condense_replay(env.factory, s.replay.id)
    nobody = Player(display_name="Nobody#1")
    env.db.add(nobody)
    env.db.commit()
    got = store.usage(env.db, KEY, nobody.id)
    for side in ("attack", "defense"):
        assert got[side]["pre:0"]["X"] == {"held": 0, "n": 0}
        assert all(v == {"held": 0, "n": 0} for w in got[side].values() for v in w.values())


def test_usage_never_reads_the_cell_data(env):
    s = seed(env.db, rounds=(1, 13))
    store.condense_replay(env.factory, s.replay.id)
    env.db.execute(sa.update(ReplayRoundControlValue).values(data=b"garbage"))
    env.db.commit()
    got = store.usage(env.db, KEY, s.players[0].id)
    assert got["defense"]["pre:0"]["X"] == {"held": 1, "n": 1}
