"""generate_trends and the trend prompt: model passed in, real answers from query.run, no model call."""

import json

import pytest

from app.coach import areas, playbook, prompt, runner, trends
from app.services import coach as coach_service
from tests.coach import toys
from tests.coach.test_trend_checker import THEMES, ask, counts_cite, inst, where_instances
from tests.coach.test_trends_brief import DIES, KILLS, PLAYER_ID, PLAYER_NAME, UTIL, match_data

BOOK = playbook.Playbook("4", THEMES, "# Principles\n\n- Stay alive.\n\n# What you are doing\n\nOld task.\n\n"
                                      "# Rules\n\n1. Say only what the data shows.\n9. Always return three points "
                                      "on each side.\n")


@pytest.fixture(autouse=True)
def toy_areas(monkeypatch):
    monkeypatch.setattr(areas, "callouts", lambda map_name, table=None: toys.CALLOUTS["Toy"])


@pytest.fixture
def made(tmp_path):
    specs = [("u-a", DIES, None), ("u-b", DIES, UTIL), ("u-c", KILLS, None)]      # deaths 1, 1, 0: "better"
    out, digests = {}, []
    for k, (uuid, kills, util) in enumerate(specs, start=1):
        run, digest = trends.prepare_match(tmp_path, k, match_data(uuid, kills, util), PLAYER_ID, PLAYER_NAME)
        out[k] = run
        digests.append(digest)
    brief = trends.trend_brief(PLAYER_NAME, digests, {}, 3)
    return tmp_path, out, brief


class Model:
    def __init__(self, replies):
        self.replies, self.prompts = list(replies), []

    def __call__(self, text, session):
        self.prompts.append((text, session))
        return self.replies.pop(0), "session-1"


def good(runs, title="Stayed in the fight", **over):
    base = {"polarity": "good", "theme": "trading", "title": title, "body": "Seen in 3 of 3 matches, 3 moments.",
            "instances": where_instances(runs)}
    return {**base, **over}


def bad(runs, title="Made up"):
    t = good(runs, title)
    t["instances"] = [inst(k, ["m%d-q999" % k]) for k in (1, 2, 3)]
    return t


def changed(runs, **over):
    t = good(runs, "Fewer deaths", polarity="changed", direction="better", measure="deaths",
             evidence=[counts_cite(runs[k]) for k in (1, 2, 3)])
    return {**t, **over}


def go(made, replies):
    run_dir, runs, brief = made
    model = Model(replies)
    return runner.generate_trends(list(runs.values()), run_dir, BOOK, model, "test-model", brief), model


def reply(*items):
    return json.dumps({"trends": list(items)})


def test_a_checked_reply_becomes_a_payload_with_match_uuids(made):
    payload, model = go(made, [reply(good(made[1]))])
    assert len(model.prompts) == 1
    assert payload["kind"] == "cross_match" and payload["matches"] == ["u-a", "u-b", "u-c"]
    assert payload["playbook_version"] == "4" and payload["model"] == "test-model" and payload["dropped_points"] == 0
    assert payload["dropped"] == [] and set(payload["data_gaps"]) == {"u-a", "u-b", "u-c"}
    point = payload["points"][0]
    assert [i["match_uuid"] for i in point["instances"]] == ["u-a", "u-b", "u-c"]
    assert all("match" not in i for i in point["instances"])
    assert set(point["instances"][0]) <= {"round", "t", "t1", "caption", "evidence", "match_uuid"}


def test_a_failed_trend_gets_one_repair_and_is_kept_when_fixed(made):
    payload, model = go(made, [reply(good(made[1]), bad(made[1])),
                               reply({"index": 1, **good(made[1], "Fixed")})])
    assert len(model.prompts) == 2 and model.prompts[1][1] == "session-1" and "q999" in model.prompts[1][0]
    assert [p["title"] for p in payload["points"]] == ["Stayed in the fight", "Fixed"]
    assert payload["dropped_points"] == 0 and payload["dropped"] == []


def test_a_trend_that_still_fails_is_dropped_and_counted(made):
    payload, model = go(made, [reply(good(made[1]), bad(made[1])), reply({"index": 1, **bad(made[1])})])
    assert len(model.prompts) == 2
    assert [p["title"] for p in payload["points"]] == ["Stayed in the fight"]
    assert payload["dropped_points"] == 1 and payload["dropped"][0]["title"] == "Made up"
    assert payload["dropped"][0]["problems"] and "unchecked" not in payload


def test_four_good_are_cut_to_three_and_three_changed_to_two(made):
    runs = made[1]
    names = ("Alpha", "Bravo", "Charlie", "Delta")
    items = [good(runs, f"Good {x}") for x in names] + [changed(runs, title=f"Changed {x}") for x in names[:3]]
    payload, _ = go(made, [reply(*items)])
    titles = [p["title"] for p in payload["points"]]
    assert titles == ["Good Alpha", "Good Bravo", "Good Charlie", "Changed Alpha", "Changed Bravo"]
    changed_point = payload["points"][3]
    assert changed_point["direction"] == "better" and changed_point["measure"] == "deaths"
    assert len(changed_point["measure_values"]) == 3


def test_trends_cut_by_the_caps_are_listed_as_over_cap_not_dropped(made):
    runs = made[1]
    items = [good(runs, f"Good {x}") for x in ("Alpha", "Bravo", "Charlie", "Delta")]
    payload, _ = go(made, [reply(*items)])
    assert [p["title"] for p in payload["points"]] == ["Good Alpha", "Good Bravo", "Good Charlie"]
    assert payload["over_cap"] == [{"title": "Good Delta", "polarity": "good"}]
    assert payload["dropped_points"] == 0 and payload["dropped"] == []
    coach_service.validate_trend_payload(payload)            # the key is accepted, and nothing stores it
    assert "over_cap" not in json.dumps(payload["points"])


def test_over_cap_is_an_empty_list_when_nothing_was_cut(made):
    payload, _ = go(made, [reply(good(made[1]))])
    assert payload["over_cap"] == []


def test_a_failed_trend_is_dropped_not_over_cap(made):
    runs = made[1]
    items = [good(runs, f"Good {x}") for x in ("Alpha", "Bravo", "Charlie")] + [bad(runs)]
    payload, _ = go(made, [reply(*items), reply({"index": 3, **bad(runs)})])
    assert payload["over_cap"] == [] and payload["dropped_points"] == 1


def test_the_trend_prompt_says_how_to_refer_to_a_match(made):
    text = prompt.trend_prompt(BOOK, made[2], 3)
    assert '"match <k>"' in text


def test_a_model_supplied_measure_values_is_not_kept(made):
    runs = made[1]
    payload, _ = go(made, [reply(changed(runs, measure_values=[9, 9, 9]))])
    assert payload["points"][0]["measure_values"] != [9, 9, 9]


def test_no_json_gets_one_json_only_follow_up_then_fails(made):
    run_dir, runs, brief = made
    model = Model(["I could not decide.", "Still nothing."])
    with pytest.raises(runner.RunError):
        runner.generate_trends(list(runs.values()), run_dir, BOOK, model, "m", brief)
    assert len(model.prompts) == 2 and model.prompts[1][0] == prompt.trend_json_only_prompt()


def test_zero_kept_raises_and_writes_the_refused_payload(made):
    run_dir, runs, brief = made
    model = Model([reply(bad(runs)), reply({"index": 0, **bad(runs)})])
    with pytest.raises(runner.RunError):
        runner.generate_trends(list(runs.values()), run_dir, BOOK, model, "m", brief)
    refused = json.loads((run_dir / runner.REFUSED_PAYLOAD).read_text(encoding="utf-8"))
    assert refused["points"] == [] and refused["dropped_points"] == 1


def test_extract_trends():
    assert runner.extract_trends('x {"trends": [1, {"a": 2}]} y') == [1, {"a": 2}]
    assert runner.extract_trends('{"points": []}') is None


def test_the_real_playbook_without_its_task(made):
    book = playbook.load()
    text = prompt.playbook_without_task(book.text)
    assert "# What you are doing" not in text and "# Principles" in text
    rules = book.text[book.text.index("# Rules"):]
    assert rules.strip() in text
    full = prompt.trend_prompt(book, made[2], 3)
    assert "# What you are doing" not in full and rules.strip() in full
    assert "rule 9" in full and "overrides" in full


def test_playbook_without_task_raises_without_the_heading():
    with pytest.raises(Exception):
        prompt.playbook_without_task("# Principles\n\n- x\n\n# Rules\n\n1. y\n")


def test_the_prompt_names_every_match_and_the_id_form_and_no_enemy_names(made):
    text = prompt.trend_prompt(BOOK, made[2], 3)
    for k in (1, 2, 3):
        assert f"match {k}" in text or f"./q {k} " in text
    assert "m<k>-" in text and "./q <k> round <n>" in text
    assert "judged_wrong" in text and "1 (oldest) to 3" in text
    for command in prompt.COMMANDS.splitlines():
        assert command.replace("./q ", "./q <k> ", 1) in prompt.TREND_COMMANDS
    for name in ("Random#0", "Enemy"):
        assert name not in text.replace("the enemy", "")


def test_repair_prompt_keeps_the_index():
    text = prompt.trend_repair_prompt([(2, {"title": "T"}, ["a problem"])])
    assert '"index": 2' in text and "a problem" in text and '"trends"' in text
