"""Page data for the Openings sections: the row load and the person and team payloads. SQLite, no network."""
import json
import random
import time
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, insert
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.db import Base
from app.models.impact_score import ImpactScore
from app.models.match import Match, MatchPlayer, MatchSource, Team
from app.models.player import Player
from app.models.replay import Replay
from app.models.replay_opener import ReplayRoundOpener
from app.models.round import Round
from app.services import openings_page

T = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)


@compiles(JSONB, "sqlite")
def _jsonb_as_json(_type, _compiler, **_kw):
    return "JSON"


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", False)
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[Player.__table__, Match.__table__, MatchPlayer.__table__,
                                             Round.__table__, ImpactScore.__table__, Replay.__table__,
                                             ReplayRoundOpener.__table__])
    with sessionmaker(bind=engine)() as session:
        yield session
    engine.dispose()


def player(db, name):
    p = Player(display_name=name)
    db.add(p)
    db.flush()
    return p


def match(db, name, rounds=0):
    m = Match(external_id=name, source=MatchSource.SCRAPED, map_name="Ascent", created_at=T)
    db.add(m)
    db.flush()
    for n in range(1, rounds + 1):
        db.add(Round(match_id=m.id, round_number=n))
    db.flush()
    return m


def member(db, m, p, team=Team.TEAM_1):
    mp = MatchPlayer(match_id=m.id, player_id=p.id, agent="Jett", team=team)
    db.add(mp)
    db.flush()
    return mp


def replay(db, m, status="linked"):
    r = Replay(match_uuid=str(uuid4()), match_id=m.id, map_name="Ascent", round_count=1, format_version=1,
               recipe="r", game_branch="b", source_sha256="s", source="upload", link_status=status,
               link_inputs={}, linked_at=T)
    db.add(r)
    db.flush()
    return r


def opener(rep, mp, round_number=1, slot=0, **over):
    row = {"replay_id": rep.id, "round_number": round_number, "slot": slot, "match_id": rep.match_id,
           "match_player_id": mp.id if mp else None, "asset_key": "Ascent", "side": "attack", "team_group": "A",
           "team_won": True, "round_type": "full", "opener": "mid", "entered_at": 1.0, "contact_t": 5.0,
           "contact_kind": "seen", "first_duel": None, "util_casts": 0, "control_margin": None,
           "control_fp": None, "recipe": "r", "linked_at": T, "stamp": "S"}
    row.update(over)
    return row


def add_openers(db, *rows):
    db.execute(insert(ReplayRoundOpener), list(rows))
    db.commit()


# ------------------------------------------------------------------------------------------------ the load
def test_unlinked_and_relinked_replays_are_not_returned(db):
    p = player(db, "Me")
    good, bad, moved = match(db, "good", 1), match(db, "bad", 1), match(db, "moved", 1)
    other = match(db, "other", 1)
    mps = {m.id: member(db, m, p) for m in (good, bad, moved)}
    r_good, r_bad, r_moved = replay(db, good), replay(db, bad, status="unlinked"), replay(db, moved)
    add_openers(db,
                opener(r_good, mps[good.id]), opener(r_bad, mps[bad.id]),
                opener(r_moved, mps[moved.id], match_id=other.id))
    rows = openings_page.load_rows(db, player_ids=[p.id])
    assert [r["replay_id"] for r in rows] == [r_good.id]
    assert rows[0]["replay_uuid"] == r_good.match_uuid
    assert rows[0]["player_id"] == p.id


def test_an_account_group_counts_a_shared_match_once(db):
    low, high = player(db, "Low"), player(db, "High")
    assert low.id < high.id
    shared, solo = match(db, "shared", 3), match(db, "solo", 1)
    low_mp, high_mp = member(db, shared, low), member(db, shared, high)
    high_solo = member(db, solo, high)
    r_shared, r_solo = replay(db, shared), replay(db, solo)
    add_openers(db,
                *[opener(r_shared, low_mp, n, slot=0) for n in (1, 2, 3)],
                *[opener(r_shared, high_mp, n, slot=1, opener="a") for n in (1, 2, 3)],
                opener(r_solo, high_solo, 1, slot=0))
    rows = openings_page.load_rows(db, player_ids=[high.id, low.id])
    shared_rows = [r for r in rows if r["replay_id"] == r_shared.id]
    assert len(shared_rows) == 3
    assert {r["player_id"] for r in shared_rows} == {low.id}
    assert [r["player_id"] for r in rows if r["replay_id"] == r_solo.id] == [high.id]


def test_impact_is_joined_per_player_round_and_may_be_missing(db):
    p = player(db, "Me")
    m = match(db, "m", 2)
    mp = member(db, m, p)
    rep = replay(db, m)
    first = db.query(Round).filter_by(match_id=m.id, round_number=1).one()
    db.add(ImpactScore(round_id=first.id, match_player_id=mp.id, kill_impact=0, death_impact=0, impact=42))
    db.flush()
    add_openers(db, opener(rep, mp, 1), opener(rep, mp, 2))
    by_round = {r["round_number"]: r["impact"] for r in openings_page.load_rows(db, player_ids=[p.id])}
    assert by_round == {1: 42.0, 2: None}


def test_replay_round_keys_limit_the_load(db):
    p = player(db, "Me")
    m = match(db, "m", 3)
    mp = member(db, m, p)
    rep = replay(db, m)
    add_openers(db, *[opener(rep, mp, n) for n in (1, 2, 3)])
    rows = openings_page.load_rows(db, replay_round_keys={(rep.id, 2)})
    assert [r["round_number"] for r in rows] == [2]


# ------------------------------------------------------------------------------------------------ payloads
def test_person_payload_names_the_map_and_layout(db):
    p = player(db, "Me")
    m = match(db, "m", 12)
    mp = member(db, m, p)
    rep = replay(db, m)
    add_openers(db, *[opener(rep, mp, n, opener=("a", "b")[n % 2]) for n in range(1, 13)])
    [cell] = openings_page.person_payload(db, [p.id])["cells"]
    assert cell["asset_key"] == "Ascent"
    assert cell["map"] == "Ascent"
    assert isinstance(cell["layout"], str) and cell["layout"]
    assert cell["rounds"] == 12


def test_team_payload_reads_two_queries_and_names_no_stranger(db):
    mine = player(db, "Viewer Person")
    mates = [player(db, f"Teammate {i}") for i in range(4)]
    foes = [player(db, f"Stranger Foe {i}") for i in range(5)]
    m = match(db, "m", 2)
    mps = [member(db, m, mine)] + [member(db, m, x) for x in mates]
    foe_mps = [member(db, m, x, team=Team.TEAM_2) for x in foes]
    rep = replay(db, m)
    rows = []
    for n in (1, 2):
        for slot, mp in enumerate(mps):
            rows.append(opener(rep, mp, n, slot=slot, opener="mid"))
        for slot, mp in enumerate(foe_mps, 5):
            rows.append(opener(rep, mp, n, slot=slot, team_group="B", side="defense", opener="long"))
    add_openers(db, *rows)
    circle = {mine.id, *(x.id for x in mates)}
    seen = []
    engine = db.bind

    @event.listens_for(engine, "before_cursor_execute")
    def _count(_conn, _cursor, statement, *_rest):
        if "replay_round_openers" in statement:
            seen.append(statement)

    payload = openings_page.team_payload(db, {mine.id}, circle)
    event.remove(engine, "before_cursor_execute", _count)
    assert len(seen) == 2
    [cell] = payload["cells"]
    assert cell["rounds"] == 2 and cell["side"] == "attack"
    text = json.dumps(payload)
    for stranger in foes:
        assert stranger.display_name not in text
    assert "Teammate" not in text and "Viewer Person" not in text


def test_person_payload_budget(db):
    p = player(db, "Me")
    rng = random.Random(1)
    labels = ["a", "b", "c", "d", "e"]
    keys = [(f"Map{n}", side) for n in range(5) for side in ("attack", "defense")]
    batch = []
    for cell_no, (asset, side) in enumerate(keys):
        for k in range(12):
            m = match(db, f"m{cell_no}-{k}")
            mp = member(db, m, p)
            rep = replay(db, m)
            for n in range(1, 26):
                batch.append(opener(rep, mp, n, asset_key=asset, side=side, opener=rng.choice(labels),
                                    team_won=bool(rng.getrandbits(1)), first_duel=rng.choice(["kill", "death"]),
                                    round_type=rng.choice(["full", "eco"])))
    db.commit()
    db.execute(insert(ReplayRoundOpener), batch)
    db.commit()
    start = time.perf_counter()
    payload = openings_page.person_payload(db, [p.id])
    elapsed = time.perf_counter() - start
    assert len(payload["cells"]) == 10 and all(c["rounds"] == 300 for c in payload["cells"])
    assert elapsed < 3.0, f"person_payload took {elapsed:.2f}s"
