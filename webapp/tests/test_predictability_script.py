"""scripts/predictability.py: the resumable row file, the validation page and the printed lines (no database)."""
import importlib.util
import json
from pathlib import Path

from app.openings import cells

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "predictability.py"
spec = importlib.util.spec_from_file_location("predictability_script", SCRIPT)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)


def sample(n, uuid="aaaa"):
    return {"replay_uuid": uuid, "round_number": n, "asset_key": "Ascent",
            "players": [
                {"label": "Friend One", "opener": "A", "entered_at": 3.5, "friend": True,
                 "path": [[1000, 1000], [2000, 2500], [3000, 3000]]},
                {"label": "enemy Jett", "opener": "B", "entered_at": 5.0, "friend": False,
                 "path": [[8000, 8000], [7000, 7500]], "name": "StrangerName#123"},
            ]}


def test_resume_skips_a_replay_already_written(tmp_path):
    path = tmp_path / "rows.jsonl"
    assert script.done_replay_ids(path, "s") == set()
    script.append_replay(path, 7, "u7", [{"replay_id": 7, "opener": "A"}], "s")
    script.append_replay(path, 8, "u8", [], "s")
    assert script.done_replay_ids(path, "s") == {7, 8}
    assert script.load_rows(path) == [{"replay_id": 7, "opener": "A"}]
    with path.open("a", encoding="utf-8") as stream:
        stream.write('{"replay_id": 9, "rows": [')  # a torn last line from a stopped run
    assert script.done_replay_ids(path, "s") == {7, 8}


def test_a_line_with_an_old_stamp_is_walked_again_and_the_current_one_is_skipped(tmp_path):
    path = tmp_path / "rows.jsonl"
    script.append_replay(path, 7, "u7", [{"replay_id": 7, "opener": "old"}], "old-stamp")
    script.append_replay(path, 8, "u8", [{"replay_id": 8, "opener": "A"}], "new-stamp")
    assert script.done_replay_ids(path, "new-stamp") == {8}
    assert script.done_replay_ids(path, "old-stamp") == {7}


def test_a_line_without_a_stamp_is_walked_again(tmp_path):
    path = tmp_path / "rows.jsonl"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"replay_id": 5, "replay_uuid": "u5", "rows": []}) + "\n")
    assert script.done_replay_ids(path, "new-stamp") == set()


def test_the_later_line_wins_when_reading(tmp_path):
    path = tmp_path / "rows.jsonl"
    script.append_replay(path, 7, "u7", [{"replay_id": 7, "opener": "old"}], "old-stamp")
    script.append_replay(path, 8, "u8", [{"replay_id": 8, "opener": "A"}], "new-stamp")
    script.append_replay(path, 7, "u7", [{"replay_id": 7, "opener": "new"}], "new-stamp")
    assert sorted(script.load_rows(path), key=lambda r: r["replay_id"]) == [
        {"replay_id": 7, "opener": "new"}, {"replay_id": 8, "opener": "A"}]
    assert script.done_replay_ids(path, "new-stamp") == {7, 8}


def test_the_validation_page_has_one_svg_per_round_and_the_round_link(tmp_path):
    page = script.render_validation([sample(3), sample(9, "bbbb")], lambda asset_key: "data:image/png;base64,AAAA")
    assert page.count("<svg") == 2
    assert "/replays/aaaa?round=3" in page and "/replays/bbbb?round=9" in page
    assert "<polyline" in page and "Friend One" in page and "enemy Jett" in page
    assert "StrangerName" not in page
    assert "data:image/png;base64,AAAA" in page


def test_the_validation_page_works_without_a_minimap():
    page = script.render_validation([sample(1)], lambda asset_key: None)
    assert page.count("<svg") == 1 and "<image" not in page


def test_a_person_cell_under_the_floor_prints_not_enough_rounds():
    rows = [{"replay_id": i, "round_number": 1, "slot": 0, "match_id": i, "match_player_id": 0, "asset_key": "Ascent",
             "side": "attack", "team_group": "A", "team_won": True, "round_type": "ECO", "opener": "A",
             "entered_at": 1.0, "contact_t": 5.0, "contact_kind": "none", "first_duel": None, "util_casts": 0,
             "control_margin": None, "control_fp": None, "recipe": "r", "linked_at": None, "stamp": "s",
             "player_id": 1, "impact": 0.0, "replay_uuid": f"u{i}"} for i in range(5)]
    [cell] = cells.person_cells(rows)
    text = script.person_lines("Someone", cell)
    assert "not enough rounds" in text and "top-1" not in text


def test_a_null_difference_reads_no_clear_difference():
    assert "no clear difference" in script.matters_line("win", None)
    clear = {"diff": 0.1, "lo": 0.05, "hi": 0.2, "n_split": 10, "n_other": 12, "clear": True}
    unclear = {**clear, "lo": -0.1, "clear": False}
    assert "no clear difference" in script.matters_line("win", unclear)
    assert "no clear difference" not in script.matters_line("win", clear)


def test_jsonl_lines_are_one_replay_each(tmp_path):
    path = tmp_path / "rows.jsonl"
    script.append_replay(path, 1, "u1", [{"replay_id": 1}, {"replay_id": 1}], "s1")
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["replay_uuid"] == "u1"
    assert json.loads(lines[0])["stamp"] == "s1"
