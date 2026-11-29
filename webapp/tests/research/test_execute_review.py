"""Offline CLI contracts of scripts/execute_review.py: a toy replay in a fake cache, no network, no database."""

import gzip
import json
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import execute_review as review

from app.control import geometry
from app.replays import choke_assets
from app.replays.choke_assets import Choke
from app.services import plant_position, util_model
from tests.replays import control_toys as toys

UUID = "00000000-0000-0000-0000-000000000001"
BOX = (344, 152, 376, 264)          # 1024-grid pixels; two 16 x 16 plant zones, A (y 160-176) and B (y 240-256)


def forbidden(*args, **kwargs):
    pytest.fail("unexpected network access")


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(review.probe, "_urlopen", forbidden)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(geometry, "load_geometry", lambda name, **kwargs: toys.open_hall())
    w, h = BOX[2] - BOX[0], BOX[3] - BOX[1]
    flat = [0] * (w * h)
    for y0, y1 in ((160, 176), (240, 256)):
        for y in range(y0, y1):
            for x in range(352, 368):
                flat[(y - BOX[1]) * w + (x - BOX[0])] = 1
    runs = plant_position.encode_runs(flat)
    zones = {"maps": {"Toy": {"box": list(BOX), "zone": runs, "walk": runs}}}
    monkeypatch.setattr(plant_position, "_zones_file", lambda: zones)
    plant_position._grids.cache_clear()

    def callout(name, x, y):
        u, v = toys.uv(x, y)
        return {"name": name, "super": name.split()[0], "u": u, "v": v}
    callouts = [callout("A Site", 360, 168), callout("B Site", 360, 248)]
    monkeypatch.setattr(review, "site_callouts", lambda asset: callouts if asset == "Toy" else [])
    yield
    plant_position._grids.cache_clear()


def context(uuid=UUID):
    def page(winner, plant):
        return {"db": {"winner": winner, "plant": plant, "defuse": None}, "alive_steps": [[0, 5, 5]],
                "db_deaths": [], "kills": [], "stats": "{}"}
    return {
        "match": {"uuid": uuid, "map": "Toy", "asset": "Toy", "match_id": 42, "rounds": [1, 2], "linked": True,
                  "clock_offset": 2, "side_to_team": {"A": "team-1", "B": "team-2"}},
        "players": {
            "0": {"player_id": 101, "name": "A", "agent": "Jett", "side": "A", "team": "team-1"},
            "1": {"player_id": 102, "name": "InventedStranger#C", "agent": "Sage", "side": "A", "team": "team-1"},
            "7": {"player_id": 107, "name": "InventedStranger#B", "agent": "Omen", "side": "B", "team": "team-2"},
        },
        "rounds": {"1": page("team-1", 30.0), "2": page("team-2", None)},
    }


def blob(n):
    if n == 1:
        a0 = [(0, 200, 164, 0), (20, 360, 164, 0), (40, 360, 164, 0)]
        a1 = [(0, 200, 164, 0), (3, 200, 164, 0), (23, 360, 164, 0), (40, 360, 164, 0)]
        u, v = toys.uv(360, 168)
        util = [{"k": "ability", "t": 30.0, "by": 0, "kind": "Bomb", "u": u, "v": v, "defuses": []}]
    else:
        a0, a1, util = [(0, 200, 164, 0)], [(0, 200, 180, 0)], []
    value = toys.blob({0: ("A", a0), 1: ("A", a1), 7: ("B", [(0, 400, 250, 180)])}, t_end=40, util=util)
    value["round"] = n
    return value


def cast(i, slot, kinds, area, landed, **extra):
    return {"i": i, "slot": slot, "kind": kinds[0], "kinds": kinds, "side": "attack", "area": area, "t": landed - 1,
            "u": 3500, "v": 1600, "signals": {"landed": landed, **extra.pop("signals", {})}, "effects": [], **extra}


def util_body(rounds=("1", "2")):
    casts = [cast(0, 0, ["smoke"], "A", 12, signals={"on": [[12, 29]]}),
             cast(1, 1, ["blind"], "A", 14, signals={"pop": 14.5},
                  effects=[{"how": "blind", "target": 7, "t0": 14.5, "t1": 16.5}]),
             cast(2, 0, ["smoke"], "B", 5)]
    return {"rounds": {n: {"casts": casts if n == "1" else [], "unused": [], "avail": {}} for n in rounds}}


def put(cache, endpoint, value, status=200):
    path = review.probe._cache_path(review.probe.SITE + endpoint, cache)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value)
    path.with_suffix(".status").write_text(str(status), encoding="ascii")


def seed(cache, util="gzip", blobs=None, ctx=None):
    ctx = ctx or context()
    uuid = ctx["match"]["uuid"]
    put(cache, f"/replays/{uuid}", ('<script id="replay-data" type="application/json">' + json.dumps(ctx)
                                    + "</script>").encode())
    for n in (1, 2):
        value = (blobs or {}).get(n, blob(n))
        put(cache, f"/replays/{uuid}/{n}.json", value if isinstance(value, bytes) else json.dumps(value).encode())
    if util == "gzip":
        put(cache, f"/replays/{uuid}/util.json", gzip.compress(json.dumps(util_body()).encode()))
    elif util == "plain":
        put(cache, f"/replays/{uuid}/util.json", json.dumps(util_body()).encode())
    elif util == "round2":
        put(cache, f"/replays/{uuid}/util.json", json.dumps(util_body(("2",))).encode())
    elif util == "404":
        put(cache, f"/replays/{uuid}/util.json", b"", 404)


def chokes(tmp_path, site="A"):
    directory = tmp_path / "chokes"
    directory.mkdir(exist_ok=True)
    choke_assets.save("Toy", [Choke(1, "Door", [20 * 128 + 40], site=site), Choke(2, "Far", [23 * 128 + 56])], 5,
                      directory)
    return directory


def arguments(tmp_path, command="run", site="A"):
    friends = tmp_path / "friends.json"
    friends.write_text('["A"]', encoding="utf-8")
    argv = [command, "--uuids", UUID, "--jobs", "1", "--cache", str(tmp_path / "cache"), "--friends", str(friends),
            "--chokes-dir", str(chokes(tmp_path, site))]
    if command == "run":
        argv += ["--out", str(tmp_path / "out"), "--win-model", str(tmp_path / "no_model.json")]
    return argv


def jsonlines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def run_toy(tmp_path, **options):
    seed(tmp_path / "cache", **options)
    return review.main(arguments(tmp_path))


def test_run_measures_a_take_and_writes_everything(tmp_path):
    assert run_toy(tmp_path) == 0
    out = tmp_path / "out"
    takes = jsonlines(out / "takes.jsonl")
    assert len(takes) == 1
    take = takes[0]
    assert (take["uuid"], take["round"], take["match_id"], take["asset"], take["site"]) == (UUID, 1, 42, "Toy", "A")
    assert take["planted"] is True and take["won"] is True
    assert take["group"] == "friends" and take["labels"] == ["A", "player 1"]
    assert [e["via"] for e in take["entrants"]] == [1, 1]
    assert take["spread"]["first_to_second"] == pytest.approx(3.0, abs=0.2)
    assert take["util_count"] == 2 and take["dry"] is False and take["split"] is False
    assert len(take["flash_leads"]) == 1 and take["flash_leads"][0]["blinded"] is True
    assert take["flash_leads"][0]["lead"] == pytest.approx(1.5, abs=0.2)
    assert take["state"] == "2v1" and take["p_take"] is None
    cov = json.loads((out / "coverage.json").read_text())
    assert cov["rounds"]["measured"] == 2 and cov["rounds"]["discovered"] == 2
    assert cov["replays"]["measured"] == 1
    fakes = jsonlines(out / "fakes.jsonl")
    assert [f["site"] for f in fakes] == ["B"] and fakes[0]["take_site"] == "A"
    assert jsonlines(out / "misses.jsonl") == []
    kinds = {c["kind"] for c in jsonlines(out / "cards.jsonl")}
    assert {"take", "fake"} <= kinds and "dry" not in kinds
    for name in ("report.md", "takes.csv", "check.html"):
        assert (out / name).is_file()
    assert "Door" in (out / "report.md").read_text(encoding="utf-8")
    for name in ("takes.jsonl", "fakes.jsonl", "cards.jsonl", "coverage.json", "report.md", "takes.csv", "check.html"):
        assert "InventedStranger" not in (out / name).read_text(encoding="utf-8")


def test_plain_util_json_and_report_page_score(tmp_path, capsys):
    assert run_toy(tmp_path, util="plain") == 0
    out = tmp_path / "out"
    before = (out / "takes.jsonl").read_bytes()
    (out / "report.md").unlink()
    (out / "check.html").unlink()
    assert review.main(["report", "--out", str(out), "--win-model", str(tmp_path / "no_model.json")]) == 0
    assert review.main(["page", "--out", str(out)]) == 0
    assert (out / "report.md").is_file() and (out / "check.html").is_file()
    assert (out / "takes.jsonl").read_bytes() == before
    answers = tmp_path / "answers.json"
    answers.write_text(json.dumps({f"{UUID}:1:take:A": {"right": True, "note": ""},
                                   f"{UUID}:1:fake:B": {"right": False, "note": "x"}}), encoding="utf-8")
    capsys.readouterr()
    assert review.main(["score", str(answers), "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "take" in printed and "fake" in printed and "100" in printed


def test_round_absent_from_util_rounds_is_skipped_not_dry(tmp_path):
    assert run_toy(tmp_path, util="round2") == 0
    out = tmp_path / "out"
    assert jsonlines(out / "takes.jsonl") == []
    cov = json.loads((out / "coverage.json").read_text())
    first = next(r for r in cov["round_status"] if r["round"] == 1)
    assert first["status"] == "skipped" and first["error"] == "no_util_round"
    assert cov["rounds"]["skipped"] == 1 and cov["rounds"]["measured"] == 1
    assert not any(c["kind"] == "dry" for c in jsonlines(out / "cards.jsonl"))


def test_replay_without_util_json_is_skipped(tmp_path):
    assert run_toy(tmp_path, util="404") == 0
    cov = json.loads((tmp_path / "out" / "coverage.json").read_text())
    record = cov["replay_status"][0]
    assert record["status"] == "skipped" and record["error"] == "no_util"
    assert cov["replays"]["skipped"] == 1 and cov["replays"]["measured"] == 0


def test_failed_round_does_not_stop_the_other_and_exits_1(tmp_path, capsys):
    assert run_toy(tmp_path, blobs={2: b'{"InventedStranger#B": broken}'}) == 1
    out = tmp_path / "out"
    cov = json.loads((out / "coverage.json").read_text())
    assert cov["rounds"]["measured"] == 1 and cov["rounds"]["failed"] == 1
    failed = next(r for r in cov["round_status"] if r["status"] == "failed")
    assert failed["round"] == 2 and failed["error"] == "JSONDecodeError"
    assert len(jsonlines(out / "takes.jsonl")) == 1
    assert "InventedStranger" not in capsys.readouterr().err


def test_zone_less_map_and_missing_chokes_file_are_skipped(tmp_path, monkeypatch):
    seed(tmp_path / "cache")
    argv = arguments(tmp_path)
    shutil.rmtree(Path(argv[argv.index("--chokes-dir") + 1]))
    assert review.main(argv) == 0
    cov = json.loads((tmp_path / "out" / "coverage.json").read_text())
    assert cov["replay_status"][0]["error"] == "no_chokes" and cov["rounds"]["skipped"] == 2
    monkeypatch.setattr(plant_position, "_zones_file", lambda: {"maps": {}})
    plant_position._grids.cache_clear()
    assert review.main(arguments(tmp_path)) == 0
    cov = json.loads((tmp_path / "out" / "coverage.json").read_text())
    assert cov["replay_status"][0]["error"] == "no_zone"


def test_choke_naming_a_site_the_map_lacks_fails_the_replay(tmp_path):
    seed(tmp_path / "cache")
    assert review.main(arguments(tmp_path, site="Z")) == 1
    cov = json.loads((tmp_path / "out" / "coverage.json").read_text())
    assert cov["replays"]["failed"] == 1 and cov["rounds"]["failed"] == 2


def test_win_model_fills_win_chances(tmp_path):
    seed(tmp_path / "cache")
    argv = arguments(tmp_path)
    model = tmp_path / "model.json"
    model.write_text(json.dumps(util_model.fit([(1, 1, False, 12, None, True)])), encoding="utf-8")
    argv[argv.index("--win-model") + 1] = str(model)
    assert review.main(argv) == 0
    take = jsonlines(tmp_path / "out" / "takes.jsonl")[0]
    assert take["p_take"] is not None and take["dp"] is not None


def test_seed_sites_sets_only_site_and_keeps_the_hash(tmp_path, capsys):
    seed(tmp_path / "cache", util=None)               # no util.json is cached: seeding must not fetch it
    argv = arguments(tmp_path, "seed-sites", site=None)
    directory = Path(argv[argv.index("--chokes-dir") + 1])
    before_hash = choke_assets.asset_hash("Toy", directory)
    before = {c.id: c for c in choke_assets.load("Toy", directory)}
    file_before = (directory / "Toy.chokes.json").read_bytes()
    assert review.main(argv + ["--dry-run"]) == 0
    assert (directory / "Toy.chokes.json").read_bytes() == file_before
    dry = capsys.readouterr().out
    assert "Toy A" in dry and "Door" in dry and "Toy B" in dry
    assert review.main(argv) == 0
    after = {c.id: c for c in choke_assets.load("Toy", directory)}
    assert after[1].site == "A" and after[2].site is None
    for cid in before:
        assert (after[cid].name, after[cid].cells, after[cid].source) == (
            before[cid].name, before[cid].cells, before[cid].source)
    assert choke_assets.asset_hash("Toy", directory) == before_hash
    assert choke_assets.load_next_id("Toy", directory) == 5


def test_seed_sites_refuses_to_write_when_the_hash_would_change(tmp_path, monkeypatch):
    seed(tmp_path / "cache", util=None)
    argv = arguments(tmp_path, "seed-sites", site=None)
    directory = Path(argv[argv.index("--chokes-dir") + 1])
    file_before = (directory / "Toy.chokes.json").read_bytes()
    real = choke_assets.asset_hash
    calls = []

    def hash_changing(name, asset_dir=choke_assets.ASSET_DIR):
        calls.append(asset_dir)
        return real(name, asset_dir) + ("x" if len(calls) > 1 else "")
    monkeypatch.setattr(choke_assets, "asset_hash", hash_changing)
    assert review.main(argv) == 1
    assert (directory / "Toy.chokes.json").read_bytes() == file_before


def test_out_outside_temp_is_refused(tmp_path):
    seed(tmp_path / "cache")
    argv = arguments(tmp_path)
    outside = Path(__file__).resolve().parents[2] / "execute-forbidden-output"
    argv[argv.index("--out") + 1] = str(outside)
    with pytest.raises(SystemExit) as exc:
        review.main(argv)
    assert exc.value.code == 2 and not outside.exists()


def test_module_source_has_no_database_import():
    source = Path(review.__file__).read_text(encoding="utf-8")
    assert "app" + ".db" not in source
