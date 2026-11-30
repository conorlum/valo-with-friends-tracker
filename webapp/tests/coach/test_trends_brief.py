import io
import json
import re
import sys
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path

import pytest

from app.coach import checker, query, snapshot, trends
from scripts import coach_query
from tests.coach import toys
from tests.coach.test_runner import SHARES
from tests.coach.test_snapshot import CONTEXT

PLAYER_ID, PLAYER_NAME = 100, "P0#T0"
UTIL = {"1": {"casts": [{"slot": 0, "t": 5.0, "ability": "Flash", "kind": "flash", "value": 3.5, "enemies": 1}],
              "unused": []}}


def match_data(uuid, kills, util=None, impact=-250):
    blobs = {1: toys.round_blob({**toys.ten(), 0: (5000, 5000)}, kills=kills, n=1)}
    context = deepcopy(CONTEXT)
    context["match"] = {**context["match"], "uuid": uuid, "rounds": [1]}
    context["rounds"] = {"1": {"db": {"winner": "team2"}, "stats": {"0": {"impact": impact}}, "kills": {}}}
    return snapshot.assemble(context, blobs, {1: ("ok", False, SHARES)}, util=util)


DIES = [{"t": 20.0, "killer": 5, "victim": 0}]
KILLS = [{"t": 20.0, "killer": 0, "victim": 5}]


@pytest.fixture
def runs(tmp_path):
    specs = [("u-a", DIES, None), ("u-b", KILLS, UTIL), ("u-c", DIES, None)]
    out = []
    for k, (uuid, kills, util) in enumerate(specs, start=1):
        out.append(trends.prepare_match(tmp_path, k, match_data(uuid, kills, util), PLAYER_ID, PLAYER_NAME))
    return tmp_path, out


def run_q(run_dir, *words):
    argv = ["coach_query.py", "--run", str(run_dir), "--trend", "--", *words]
    out = io.StringIO()
    old = sys.argv
    sys.argv = argv
    try:
        with redirect_stdout(out):
            assert coach_query.main() == 0
    finally:
        sys.argv = old
    return json.loads(out.getvalue())


def test_cite_and_parse_cite():
    assert trends.cite(2, "q7") == "m2-q7"
    assert trends.parse_cite("m2-q7") == (2, "q7")
    for bad in ("q7", "m0-q1", "mx-q1", "m2-", "m-q1", "m1.5-q1"):
        assert trends.parse_cite(bad) is None


def test_each_match_gets_its_own_folder_and_log(runs):
    run_dir, made = runs
    for k, (run, _) in enumerate(made, start=1):
        assert run.k == k and run.directory == run_dir / "matches" / str(k)
        assert (run.directory / "log.jsonl").exists()
        assert set(run.flags) == set(query.read_log(run.directory))
    first = made[0][0]
    assert any(e["result"].get("kind", "").startswith("death_") for e in query.read_log(first.directory).values())
    assert not any(e["result"].get("kind", "").startswith("death_")
                   for e in query.read_log(made[1][0].directory).values())


def test_the_counts_entry_is_logged_and_in_flags(runs):
    _, made = runs
    run, digest = made[0]
    raw = digest["counts_id"].split("-", 1)[1]
    assert raw in run.flags
    entry = query.read_log(run.directory)[raw]
    assert entry["result"]["kind"] == "match_counts" and entry["result"]["match"] == 1
    assert entry["args"] == [0, 0.0, "match_counts"]
    assert entry["result"]["kills"] == digest["counts"]["kills"]
    for kind in trends.FLAG_KINDS:
        assert entry["result"][f"flags.{kind}"] == digest["counts"]["flags"][kind]


def test_digest_counts_equal_the_brief(runs):
    _, made = runs
    for run, digest in made:
        brief = json.loads((run.directory / "brief.json").read_text(encoding="utf-8"))
        counts = digest["counts"]
        assert counts["rounds"] == len(brief["rounds"])
        assert counts["kills"] == sum(len(r["kills"]) for r in brief["rounds"])
        assert counts["deaths"] == sum(len(r["deaths"]) for r in brief["rounds"])
        raised = [f["kind"] for r in brief["rounds"] for f in r["flags"]]
        assert set(counts["flags"]) == set(trends.FLAG_KINDS)
        for kind in trends.FLAG_KINDS:
            assert counts["flags"][kind] == raised.count(kind)
        assert len(digest["flags"]) == len(raised)
        assert counts["fights"] == sum(len(r["fights"]) for r in brief["rounds"])
        assert counts["util_casts"] == len(digest["util"])
        assert all(isinstance(v, int) for k, v in counts.items() if k != "flags")
        assert digest["match"] == run.k and digest["uuid"] == run.uuid and digest["score"] == "0-1"
        assert digest["won"] is False
    assert made[1][1]["counts"]["util_casts"] == 1 and made[1][1]["util"][0]["ability"] == "Flash"
    assert made[0][1]["fights"] and made[0][1]["fights"][0]["id"].startswith("m1-q")


def test_trend_brief_orders_matches_and_zeroes_unraised_kinds(runs):
    _, made = runs
    digests = [d for _, d in made]
    brief = trends.trend_brief("Someone#TAG", digests, {}, 3)
    assert brief["v"] == 1 and brief["n"] == 3 and brief["player"] == "Someone#TAG" and brief["hints"] == {}
    assert [m["match"] for m in brief["matches"]] == [1, 2, 3]
    assert brief["side_by_side"]["kills"] == [d["counts"]["kills"] for d in digests] == [0, 1, 0]
    only_first = [k for k in trends.FLAG_KINDS if digests[0]["counts"]["flags"][k] and not digests[1]["counts"]["flags"][k]]
    assert only_first
    run2 = made[1][0]
    counts2 = next(e for e in query.read_log(run2.directory).values() if e["result"].get("kind") == "match_counts")
    for kind in only_first:
        assert digests[1]["counts"]["flags"][kind] == 0
        assert counts2["result"][f"flags.{kind}"] == 0
        assert brief["side_by_side"][f"flags.{kind}"][1] == 0
    for name in trends.MEASURES:
        assert name in brief["side_by_side"] and name in counts2["result"]


def test_flag_kinds_match_the_detectors():
    source = (Path(__file__).resolve().parents[2] / "app" / "coach" / "detectors.py").read_text(encoding="utf-8")
    found = set(re.findall(r'_flag\(view, "(\w+)"', source)) | {"gun_handover", "off_range_fight"}
    assert found == set(trends.FLAG_KINDS)
    assert set(trends.MEASURES) >= {f"flags.{k}" for k in trends.FLAG_KINDS}


def test_no_enemy_name_reaches_the_trend_brief(runs):
    _, made = runs
    text = json.dumps(trends.trend_brief("P0#T0", [d for _, d in made], {}, 3))
    for slot in range(5, 10):
        assert f"P{slot}#T{slot}" not in text
    for run, _ in made:
        assert "P5#T5" not in (run.directory / "brief.json").read_text(encoding="utf-8")


def test_trend_q_answers_from_the_named_match(runs):
    run_dir, made = runs
    before1 = set(query.read_log(made[0][0].directory))
    answer = run_q(run_dir, "1", "where", "1", "5")
    assert answer["id"].startswith("m1-q") and "error" not in answer
    raw = answer["id"].split("-", 1)[1]
    assert raw in query.read_log(made[0][0].directory) and raw not in before1
    before1 = set(query.read_log(made[0][0].directory))
    two = run_q(run_dir, "2", "where", "1", "5")
    assert two["id"].startswith("m2-q") and two["id"].split("-", 1)[1] in query.read_log(made[1][0].directory)
    assert set(query.read_log(made[0][0].directory)) == before1


@pytest.mark.parametrize("words", [("9", "where", "1", "5"), ("x", "where", "1", "5"), ("0", "where", "1", "5"),
                                   ("1.5", "where", "1", "5"), ("1",)])
def test_trend_q_bad_match_is_an_error_answer(runs, words):
    run_dir, _ = runs
    answer = run_q(run_dir, *words)
    assert "error" in answer


def test_trend_q_round_prints_the_brief_round_without_logging(runs):
    run_dir, made = runs
    before = (made[0][0].directory / "log.jsonl").read_text(encoding="utf-8")
    entry = run_q(run_dir, "1", "round", "1")
    assert entry["round"] == 1 and "flags" in entry
    assert (made[0][0].directory / "log.jsonl").read_text(encoding="utf-8") == before
    assert "error" in run_q(run_dir, "1", "round", "7")


def _ids(entry):
    out = [f["id"] for f in entry["flags"]] + [u["id"] for u in entry["util_facts"] if "id" in u]
    out += [f["id"] for f in entry["fights"]]
    if entry.get("facts_id"):
        out.append(entry["facts_id"])
    return out


def test_trend_q_round_ids_are_prefixed_and_trusted(runs):
    run_dir, made = runs
    run, _ = made[1]
    snap = snapshot.load(run.directory)
    entry = run_q(run_dir, "2", "round", "1")
    ids = _ids(entry)
    assert ids and entry["util_facts"] and entry["fights"] is not None
    trusted = checker.trusted_log(query.read_log(run.directory), snap, run.flags)
    for cited in ids:
        assert cited.startswith("m2-")
        assert cited[3:] in trusted


def test_every_ranked_row_is_trusted_and_an_edit_untrusts_it(runs):
    _, made = runs
    run, digest = made[0]
    snap = snapshot.load(run.directory)
    assert digest["ranked"]
    log = query.read_log(run.directory)
    trusted = checker.trusted_log(log, snap, run.flags)
    for row in digest["ranked"]:
        assert row["id"].startswith("m1-") and row["id"][3:] in trusted
    raw = digest["ranked"][0]["id"][3:]
    log[raw]["result"]["impact"] = 9999
    assert raw not in checker.trusted_log(log, snap, run.flags)


def test_without_trend_the_query_answers_as_before(tmp_path):
    snapshot.save(match_data("u-z", DIES), tmp_path)
    out = io.StringIO()
    old = sys.argv
    sys.argv = ["coach_query.py", "--run", str(tmp_path), "--", "where", "1", "5"]
    try:
        with redirect_stdout(out):
            assert coach_query.main() == 0
    finally:
        sys.argv = old
    answer = json.loads(out.getvalue())
    assert re.fullmatch(r"q\d+", answer["id"]) and "error" not in answer


def test_write_trend_q_runs_the_trend_flag(tmp_path):
    path = trends.write_trend_q(tmp_path, Path("C:/py/python.exe"))
    text = path.read_text(encoding="utf-8")
    assert path == tmp_path / "model" / "q" and "--trend -- \"$@\"" in text and "coach_query.py" in text
