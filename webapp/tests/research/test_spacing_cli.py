"""Offline CLI contracts for scripts/spacing.py: cache-only workers, resumption, labels, coverage and privacy."""

import csv
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import spacing as sp

from app.control import geometry
from app.services import util_model
from tests.replays import control_toys as toys
from tests.research.test_clutch_control import payload

UUIDS = [f"00000000-0000-0000-0000-{i:012d}" for i in range(1, 5)]
ROOM_A = (96, 96, 176, 176)
ROOM_B = (336, 96, 416, 176)
CORRIDOR = (176, 128, 336, 136)
FRIENDS = ["A", "Bob"]


def callout(name, sup, x, y):
    u, v = toys.uv(x, y)
    return {"name": name, "super": sup, "u": u, "v": v}


CALLOUTS = {"Toy": [callout("A Site", "A", 136, 132), callout("B Site", "B", 380, 132)]}


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected network access")
    monkeypatch.setattr(sp.probe, "_urlopen", forbidden)
    monkeypatch.setenv("CONTROL_TOY_CACHE_DIR", str(tmp_path / "toys"))
    geo = toys.toy_geometry("RoomsCorridor", [ROOM_A, ROOM_B, CORRIDOR])
    monkeypatch.setattr(geometry, "load_geometry", lambda name: geo)
    monkeypatch.setattr(geometry, "visibility", lambda g, directory: g)


def context(uuid=UUIDS[0], ids=(101, 102, 107, 108), rounds=(1, 2), winners=None, linked=True):
    winners = winners or {1: "team-1", 2: "team-2"}
    names = ["A", "Bob", "InventedStranger#B", "OtherStranger#C"]
    sides = ["A", "A", "B", "B"]
    teams = ["team-1", "team-1", "team-2", "team-2"]
    slots = ["0", "1", "7", "8"]
    return {
        "match": {"uuid": uuid, "map": "Toy", "asset": "Toy", "match_id": f"m-{uuid[-1]}",
                  "rounds": list(rounds), "linked": linked, "clock_offset": 2,
                  "side_to_team": {"A": "team-1", "B": "team-2"}},
        "players": {s: {"player_id": i, "name": n, "agent": a, "side": sd, "team": t}
                    for s, i, n, a, sd, t in zip(slots, ids, names, ["Jett", "Sage", "Omen", "Cypher"], sides, teams)},
        "rounds": {str(n): {"db": {"winner": winners.get(n), "plant": None, "defuse": None},
                            "alive_steps": [], "db_deaths": [],
                            "kills": {"0": {"weapon": "Vandal"}, "1": {"weapon": "Vandal"}},
                            "stats": "{}"} for n in rounds},
    }


def kill(t, killer, victim, i):
    return {"i": i, "t": t, "killer": killer, "victim": victim, "u": 0, "v": 0}


def blob():
    walk = [(0, 140, 132, 0), (8, 140, 132, 0), (14, 380, 132, 0)]
    value = toys.blob({0: ("A", walk), 1: ("A", [(0, 140, 132, 0)]),
                       7: ("B", [(0, 380, 132, 180)]), 8: ("B", [(0, 380, 140, 180)])},
                      t_end=40, t_decided=30, deaths={7: 12, 1: 25})
    value["kills"] = [kill(12, 0, 7, 0), kill(25, 8, 1, 1), kill(35, 8, 0, 2)]
    value["player_state"] = {"spike": [{"t": 20, "s": "planted", "slot": 0}]}
    return value


def put(cache, endpoint, value, status=200):
    path = sp.probe._cache_path(sp.probe.SITE + endpoint, cache)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value)
    path.with_suffix(".status").write_text(str(status), encoding="ascii")


def seed(cache, ctx=None, blobs=None, controls=None):
    ctx = ctx or context()
    uuid = ctx["match"]["uuid"]
    page = '<script id="replay-data" type="application/json">' + json.dumps(ctx) + "</script>"
    put(cache, f"/replays/{uuid}", page.encode())
    rounds = [int(n) for n in ctx["rounds"]]
    for n in rounds:
        value = (blobs or {}).get(n, blob())
        put(cache, f"/replays/{uuid}/{n}.json", json.dumps(value).encode() if isinstance(value, dict) else value)
        control = (controls or {}).get(n, payload())
        put(cache, f"/replays/{uuid}/{n}/control.bin", b"absent" if isinstance(control, int) else control,
            control if isinstance(control, int) else 200)


def arguments(tmp_path, uuids=(UUIDS[0],), model=None, extra=()):
    friends = tmp_path / "friends.json"
    friends.write_text(json.dumps(FRIENDS), encoding="utf-8")
    callouts = tmp_path / "callouts.json"
    callouts.write_text(json.dumps(CALLOUTS), encoding="utf-8")
    out = ["run", "--uuids", *uuids, "--jobs", "1", "--out", str(tmp_path / "out"),
           "--cache", str(tmp_path / "cache"), "--geometry-cache", str(tmp_path / "geo"),
           "--friends", str(friends), "--callouts", str(callouts),
           "--win-model", str(model or tmp_path / "no_model.json")]
    return out + list(extra)


def rows_of(path):
    with Path(path).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def match_file(tmp_path, uuid=UUIDS[0]):
    return json.loads((tmp_path / "out" / "matches" / f"{uuid}.json").read_text(encoding="utf-8"))


def seed_two(tmp_path):
    seed(tmp_path / "cache", context(UUIDS[0]))
    seed(tmp_path / "cache", context(UUIDS[1]))


def count_calls(monkeypatch):
    calls = []
    original = sp.compute_match

    def counting(task):
        calls.append(task["uuid"])
        return original(task)
    monkeypatch.setattr(sp, "compute_match", counting)
    return calls


def test_run_two_replays_writes_everything(tmp_path):
    seed_two(tmp_path)
    assert sp.main(arguments(tmp_path, UUIDS[:2])) == 0
    out = tmp_path / "out"
    assert sorted(p.name for p in (out / "matches").glob("*.json")) == [f"{u}.json" for u in UUIDS[:2]]
    for name in ("report.md", "deaths.csv", "moves.csv", "label.html", "label_items.json", "coverage.json"):
        assert (out / name).exists(), name
    deaths = rows_of(out / "deaths.csv")
    # two rounds per replay, each with the two kills at or before t_decided (30); the kill at 35 is dropped
    assert len(deaths) == 8
    assert sorted({float(d["t"]) for d in deaths}) == [12.0, 25.0]
    assert all(d["link"].startswith("/replays/") and "?round=" in d["link"] for d in deaths)


def test_deaths_csv_columns_are_filled(tmp_path):
    seed(tmp_path / "cache")
    assert sp.main(arguments(tmp_path)) == 0
    deaths = rows_of(tmp_path / "out" / "deaths.csv")
    assert deaths
    for d in deaths:
        for key in ("uuid", "round", "t", "link", "map", "side", "phase", "victim_label", "victim_agent", "killer",
                    "weapon", "class_1.5", "class_3.0", "class_5.0", "class_10.0"):
            assert d[key] != "", key
        assert d["killer"].startswith("the enemy ")
        assert d["map"] == "Toy" and d["phase"] in ("pre_plant", "post_plant")
    first = next(d for d in deaths if float(d["t"]) == 12.0)
    assert first["phase"] == "pre_plant" and first["side"] == "defense" and first["victim_label"] == "player 1"
    second = next(d for d in deaths if float(d["t"]) == 25.0)
    assert second["phase"] == "post_plant" and second["victim_label"] == "Bob" and second["side"] == "attack"


def test_match_file_schema_has_no_names(tmp_path):
    seed(tmp_path / "cache")
    assert sp.main(arguments(tmp_path)) == 0
    text = (tmp_path / "out" / "matches" / f"{UUIDS[0]}.json").read_text(encoding="utf-8")
    for forbidden in ("InventedStranger", "OtherStranger", '"name"', "Bob"):
        assert forbidden not in text
    data = json.loads(text, parse_constant=lambda c: pytest.fail("NaN in a match file"))
    assert data["uuid"] == UUIDS[0] and data["match_id"] == "m-1" and data["clock_offset"] == 2
    assert data["players"]["7"] == {"player_id": 107, "agent": "Omen", "team": "team-2", "side": "B"}
    one = data["rounds"]["1"]
    assert one["status"] == "measured" and one["winner"] == "team-1" and one["map"] == "Toy"
    assert one["plant_t"] == 20 and one["sides"]["0"] == "attack" and one["sides"]["7"] == "defense"
    for key in ("deaths", "spread", "pairs", "moves", "stayed", "value_samples", "snapped_callouts", "coverage"):
        assert key in one, key
    assert one["deaths"] and one["spread"] and one["pairs"]
    assert {d["phase"] for d in one["deaths"]} == {"pre_plant", "post_plant"}
    assert all(s["match_id"] == "m-1" and s["clock_offset"] == 2 for s in one["value_samples"]) and one["value_samples"]
    assert one["moves"] and all("trigger" in m and "link" in m for m in one["moves"])
    assert data["rounds"]["2"]["winner"] == "team-2"
    assert all(r["won"] is (r["team"] == "A") for r in one["spread"])


def test_rerun_skips_and_fresh_redoes(tmp_path, monkeypatch):
    seed_two(tmp_path)
    calls = count_calls(monkeypatch)
    assert sp.main(arguments(tmp_path, UUIDS[:2])) == 0
    assert calls == UUIDS[:2]
    assert sp.main(arguments(tmp_path, UUIDS[:2])) == 0
    assert calls == UUIDS[:2]
    assert sp.main(arguments(tmp_path, UUIDS[:2], extra=["--fresh"])) == 0
    assert calls == UUIDS[:2] * 2


def test_match_with_a_failed_round_is_redone(tmp_path, monkeypatch):
    seed_two(tmp_path)
    assert sp.main(arguments(tmp_path, UUIDS[:2])) == 0
    path = tmp_path / "out" / "matches" / f"{UUIDS[1]}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["rounds"]["1"]["status"] = "failed"
    path.write_text(json.dumps(data), encoding="utf-8")
    calls = count_calls(monkeypatch)
    assert sp.main(arguments(tmp_path, UUIDS[:2])) == 0
    assert calls == [UUIDS[1]]
    assert match_file(tmp_path, UUIDS[1])["rounds"]["1"]["status"] == "measured"


def test_moves_and_plant_class(tmp_path):
    seed(tmp_path / "cache")
    assert sp.main(arguments(tmp_path)) == 0
    moves = [m for m in rows_of(tmp_path / "out" / "moves.csv") if m["dwell"] == "5.0"]
    assert moves
    move = next(m for m in moves if m["from"] == "A" and m["to"] == "B")
    assert move["label"] == "A" and move["plant_class"] == "before_plant" and move["side"] == "attack"
    assert move["link"].startswith("/replays/")
    stored = match_file(tmp_path)["rounds"]["1"]["moves"]
    assert {m["dwell"] for m in stored} >= {5.0}
    assert all(m["phase"] in ("pre_plant", "post_plant") and m["side"] == "attack" for m in stored if m["slot"] == 0)


def toy_model(tmp_path):
    path = tmp_path / "win_model.json"
    path.write_text(json.dumps(util_model.fit([(1, 1, False, 12, None, True)])), encoding="utf-8")
    return path


def test_value_section_with_and_without_the_model(tmp_path):
    seed(tmp_path / "cache")
    assert sp.main(arguments(tmp_path)) == 0
    text = (tmp_path / "out" / "report.md").read_text(encoding="utf-8")
    assert "win model is missing" in text.lower()
    assert sp.main(arguments(tmp_path, model=toy_model(tmp_path), extra=["--fresh"])) == 0
    text = (tmp_path / "out" / "report.md").read_text(encoding="utf-8")
    assert "win model is missing" not in text.lower()
    value = text.split("## Value of moves")[1].split("## Not applicable")[0]
    assert "too few" in value


def section(text, head, nxt):
    return text.split(head)[1].split(nxt)[0]


def test_report_has_part_a_and_spread_tables(tmp_path):
    seed_two(tmp_path)
    assert sp.main(arguments(tmp_path, UUIDS[:2])) == 0
    text = (tmp_path / "out" / "report.md").read_text(encoding="utf-8")
    part_a = section(text, "## Part A: deaths", "### Teammates")
    assert "no rows" not in part_a and "Bob" in part_a and "others" in part_a
    spread = section(text, "## Team spread", "## Part B")
    assert "no rows" not in spread and "attack" in spread
    assert "InventedStranger" not in text and "player 1" not in part_a


def test_strangers_share_one_number_across_runs(tmp_path):
    seed(tmp_path / "cache", context(UUIDS[0], ids=(101, 102, 108, 109)))
    seed(tmp_path / "cache", context(UUIDS[1], ids=(101, 102, 108, 107)))
    assert sp.main(arguments(tmp_path, (UUIDS[0],))) == 0
    first = {d["uuid"]: d["victim_label"] for d in rows_of(tmp_path / "out" / "deaths.csv") if d["t"] == "12.0"}
    assert first == {UUIDS[0]: "player 1"}
    assert sp.main(arguments(tmp_path, (UUIDS[1],))) == 0
    rows = [d for d in rows_of(tmp_path / "out" / "deaths.csv") if d["t"] == "12.0"]
    assert {d["uuid"] for d in rows} == set(UUIDS[:2])
    assert {d["victim_label"] for d in rows} == {"player 2"}
    for path in (tmp_path / "out" / "matches").glob("*.json"):
        assert "Stranger" not in path.read_text(encoding="utf-8")


def test_coverage_failed_unlinked_skipped_and_without_control(tmp_path, capsys):
    ctx = context(rounds=(1, 2, 3, 4), winners={1: "team-1", 2: "team-2", 3: "team-1", 4: None})
    seed(tmp_path / "cache", ctx, controls={1: payload(), 2: payload(), 3: 404, 4: payload()})
    put(tmp_path / "cache", f"/replays/{UUIDS[0]}/2.json", b'{"InventedStranger#B": broken}')
    unlinked = {"match": {"uuid": UUIDS[1], "rounds": [1, 2], "linked": False}, "players": {}, "rounds": {}}
    seed(tmp_path / "cache", unlinked, blobs={}, controls={})
    assert sp.main(arguments(tmp_path, UUIDS[:2])) == 1
    cov = json.loads((tmp_path / "out" / "coverage.json").read_text(encoding="utf-8"))
    assert cov["replays"] == {"discovered": 2, "measured": 0, "skipped_unlinked": 1, "failed": 1}
    assert cov["rounds"] == {"discovered": 6, "measured": 2, "skipped_unlinked": 2, "skipped_no_winner": 1,
                             "failed": 1}
    assert cov["without_control"] == 1
    data = match_file(tmp_path)
    assert data["rounds"]["2"]["status"] == "failed" and data["rounds"]["2"]["error"] == "JSONDecodeError"
    assert data["rounds"]["3"]["status"] == "measured" and data["rounds"]["4"]["status"] == "skipped_no_winner"
    assert match_file(tmp_path, UUIDS[1])["status"] == "skipped_unlinked"
    captured = capsys.readouterr()
    assert "InventedStranger" not in captured.err + captured.out
    assert "without control" in (tmp_path / "out" / "report.md").read_text(encoding="utf-8")


def test_unlinked_replay_alone_is_not_a_failure(tmp_path):
    unlinked = {"match": {"uuid": UUIDS[1], "rounds": [1], "linked": False}, "players": {}, "rounds": {}}
    seed(tmp_path / "cache", unlinked, blobs={}, controls={})
    assert sp.main(arguments(tmp_path, (UUIDS[1],))) == 0


def test_limit_counts_linked_replays(tmp_path):
    unlinked = {"match": {"uuid": UUIDS[0], "rounds": [1], "linked": False}, "players": {}, "rounds": {}}
    seed(tmp_path / "cache", unlinked, blobs={}, controls={})
    seed(tmp_path / "cache", context(UUIDS[1]))
    seed(tmp_path / "cache", context(UUIDS[2]))
    assert sp.main(arguments(tmp_path, UUIDS[:3], extra=["--limit", "1"])) == 0
    assert sorted(p.stem for p in (tmp_path / "out" / "matches").glob("*.json")) == UUIDS[:2]


def test_page_failure_is_a_failed_replay(tmp_path):
    put(tmp_path / "cache", f"/replays/{UUIDS[0]}", b"unavailable", 403)
    assert sp.main(arguments(tmp_path)) == 1
    cov = json.loads((tmp_path / "out" / "coverage.json").read_text(encoding="utf-8"))
    assert cov["replays"]["failed"] == 1 and cov["replays"]["discovered"] == 1


@pytest.mark.parametrize("option", ["--out", "--cache", "--geometry-cache"])
def test_writable_paths_outside_temp_refused(tmp_path, option):
    outside = Path(__file__).resolve().parents[2] / "spacing-forbidden-output"
    argv = arguments(tmp_path)
    argv[argv.index(option) + 1] = str(outside)
    with pytest.raises(SystemExit) as exc:
        sp.main(argv)
    assert exc.value.code == 2
    assert not outside.exists() and not (tmp_path / "out").exists()


def test_report_rebuilds_from_match_files(tmp_path):
    seed(tmp_path / "cache")
    argv = arguments(tmp_path)
    assert sp.main(argv) == 0
    out = tmp_path / "out"
    before = (out / "deaths.csv").read_text(encoding="utf-8")
    for name in ("report.md", "deaths.csv", "moves.csv", "label.html"):
        (out / name).unlink()
    report = ["report", "--out", str(out), "--cache", str(tmp_path / "cache"),
              "--friends", argv[argv.index("--friends") + 1], "--win-model", argv[argv.index("--win-model") + 1]]
    assert sp.main(report) == 0
    assert (out / "deaths.csv").read_text(encoding="utf-8") == before
    for name in ("report.md", "moves.csv", "label.html"):
        assert (out / name).exists()


def test_agreement_reads_label_items(tmp_path, capsys):
    seed(tmp_path / "cache")
    assert sp.main(arguments(tmp_path)) == 0
    out = tmp_path / "out"
    items = json.loads((out / "label_items.json").read_text(encoding="utf-8"))
    assert len(items) >= 3
    labels = [{"key": i["key"], "agree": n != 0, "class": i["computed"], "note": ""} for n, i in enumerate(items[:3])]
    path = tmp_path / "labels.json"
    path.write_text(json.dumps(labels), encoding="utf-8")
    capsys.readouterr()
    assert sp.main(["agreement", str(path), "--out", str(out)]) == 0
    assert "overall agreement: 0.666" in capsys.readouterr().out


def test_db_free_run_and_report_in_fresh_process(tmp_path):
    seed(tmp_path / "cache")
    argv = arguments(tmp_path)
    code = r'''
import importlib.abc, json, socket, sys
class NoDB(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, *args):
        if fullname in {"app.db", "app.models", "app.scoring.plant_window", "preview_control_live"}:
            raise AssertionError("forbidden import: " + fullname)
sys.meta_path.insert(0, NoDB())
def forbidden(*a, **k):
    raise AssertionError("network forbidden")
socket.create_connection = forbidden
sys.path.insert(0, "scripts")
import spacing as sp
sp.probe._urlopen = forbidden
from app.control import geometry
from tests.replays import control_toys as toys
geo = toys.toy_geometry("RoomsCorridor", [(96, 96, 176, 176), (336, 96, 416, 176), (176, 128, 336, 136)])
geometry.load_geometry = lambda name: geo
geometry.visibility = lambda g, directory: g
argv = json.loads(sys.argv[1])
assert sp.main(argv) == 0
report = ["report"] + argv[argv.index("--out"):argv.index("--out") + 2]
for key in ("--cache", "--friends", "--win-model"):
    report += [key, argv[argv.index(key) + 1]]
assert sp.main(report) == 0
assert "app.db" not in sys.modules and "app.models" not in sys.modules
'''
    env = {**os.environ, "CONTROL_TOY_CACHE_DIR": str(tmp_path / "toys")}
    result = subprocess.run([sys.executable, "-c", code, json.dumps(argv)], cwd=Path(__file__).resolve().parents[2],
                            env=env, capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stderr
