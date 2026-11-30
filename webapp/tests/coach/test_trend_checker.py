"""check_trend: a trend across several matches, each instance held to the single-match rules against its own
match, the text to the union of what the trend cites (coach-trends plan, rules R5-R8)."""

from copy import deepcopy

import pytest

from app.coach import areas, checker, query, snapshot, trends
from tests.coach import toys
from tests.coach.test_runner import SHARES
from tests.coach.test_snapshot import CONTEXT
from tests.coach.test_trends_brief import DIES, KILLS, PLAYER_ID, PLAYER_NAME, UTIL, match_data

THEMES = ("trading", "rotation")


@pytest.fixture(autouse=True)
def toy_areas(monkeypatch):
    monkeypatch.setattr(areas, "callouts", lambda map_name, table=None: toys.CALLOUTS["Toy"])


def two_round_data(uuid):
    blobs = {1: toys.round_blob({**toys.ten(), 0: (5000, 5000)}, kills=DIES, n=1),
             2: toys.round_blob({**toys.ten(), 0: (5000, 5000)}, kills=DIES, n=2)}
    context = deepcopy(CONTEXT)
    context["match"] = {**context["match"], "uuid": uuid, "rounds": [1, 2]}
    context["rounds"] = {str(n): {"db": {"winner": "team2"}, "stats": {"0": {"impact": -250}}, "kills": {}}
                         for n in (1, 2)}
    return snapshot.assemble(context, blobs, {n: ("ok", False, SHARES) for n in (1, 2)}, util=None)


def build(tmp_path, specs):
    return {k: trends.prepare_match(tmp_path, k, data, PLAYER_ID, PLAYER_NAME)[0]
            for k, data in enumerate(specs, start=1)}


@pytest.fixture
def three(tmp_path):
    return build(tmp_path, [match_data("u-a", DIES), match_data("u-b", DIES, UTIL), match_data("u-c", DIES)])


@pytest.fixture
def mixed(tmp_path):
    # deaths 1, 0, 0: a changed trend on deaths is "better" (R1.2: the direction is checked against the figures)
    return build(tmp_path, [match_data("u-a", DIES), match_data("u-b", KILLS, UTIL), match_data("u-c", KILLS)])


def ask(run, cmd, *words):
    answer = query.run(run.snap, run.directory, cmd, list(words))
    assert "error" not in answer, answer
    return trends.cite(run.k, answer["id"]), answer


def inject(run, kind, result, round_n=1):
    """A flag the runner would have logged (the checker trusts exactly these)."""
    return trends.cite(run.k, trends._log_flag(run.directory, run.flags, round_n, kind,
                                               {"round": round_n, "kind": kind, **result}))


def area_fact(run, name):
    return inject(run, "util_fact", {"area": {"name": name, "path": [name]}})


def counts_cite(run):
    raw = next(i for i, e in run.flags.items() if e["result"].get("kind") == "match_counts")
    return trends.cite(run.k, raw)


def logs_of(runs):
    return {k: checker.trusted_log(query.read_log(r.directory), r.snap, r.flags) for k, r in runs.items()}


def inst(k, evidence, caption="", t=20.0, round_n=1):
    return {"match": k, "round": round_n, "t": t, "caption": caption, "evidence": list(evidence)}


def where_instances(runs, ks=(1, 2, 3)):
    return [inst(k, [ask(runs[k], "where", "1", "19.5")[0]]) for k in ks]


def trend(instances, **over):
    base = {"polarity": "good", "theme": "trading", "title": "Stayed in the fight",
            "body": "Seen in 3 of 3 matches, 3 moments.", "instances": instances}
    return {**base, **over}


def check(runs, t, n=3):
    return checker.check_trend(t, runs, logs_of(runs), THEMES, n)


def test_a_good_trend_with_one_moment_in_each_match_passes(three):
    t = trend(where_instances(three))
    assert check(three, t) == []
    assert "measure_values" not in t


def test_an_unrelated_number_in_the_body_still_fails(three):
    found = check(three, trend(where_instances(three), body="Seen in 3 of 3 matches, 3 moments. You took 7 of them."))
    assert any("number 7" in p for p in found), found


def test_a_trend_in_two_matches_needs_three(three):
    found = check(three, trend(where_instances(three, (1, 2)), body="Seen in 2 of 3 matches, 2 moments."))
    assert any("a trend needs 3" in p for p in found), found


def test_the_text_counts_must_equal_the_trends(three):
    instances = where_instances(three)
    assert check(three, trend(instances, body="Seen in 3 of 5 matches, 3 moments."), n=5) == []
    wrong_k = check(three, trend(instances, body="Seen in 4 of 5 matches, 3 moments."), n=5)
    assert any("4 of 5 matches" in p for p in wrong_k), wrong_k
    wrong_n = check(three, trend(instances, body="Seen in 3 of 4 matches, 3 moments."))
    assert any("3 of 4 matches" in p for p in wrong_n), wrong_n
    wrong_m = check(three, trend(instances, body="Seen in 3 of 3 matches, 5 moments."))
    assert any("5 moments" in p for p in wrong_m), wrong_m
    wrong_in = check(three, trend(instances, body="It happened in 2 matches, 3 moments."))
    assert any("in 2 matches" in p for p in wrong_in), wrong_in
    assert check(three, trend(instances, body="It happened in three matches, three moments.")) == []


def test_evidence_from_another_match_fails_that_instance(three):
    instances = where_instances(three)
    assert check(three, trend(instances)) == []
    instances[1]["evidence"] = [instances[0]["evidence"][0]]       # match 1's answer on a match 2 instance
    found = check(three, trend(instances))
    assert any("from match 1, not match 2" in p for p in found), found


def test_evidence_about_another_round_fails_as_in_a_single_match(tmp_path):
    runs = build(tmp_path, [match_data("u-a", DIES), two_round_data("u-b"), match_data("u-c", DIES)])
    instances = where_instances(runs)
    instances[1]["evidence"] = [ask(runs[2], "where", "2", "19.5")[0]]
    found = check(runs, trend(instances))
    assert any(p.startswith("instance 2:") and "is about round 2, not round 1" in p for p in found), found


def test_an_improve_trend_needs_a_knew_answer_in_each_instance(three):
    def knew(k):
        return ask(three[k], "knew", "1", "15", "A")[0]

    instances = [inst(k, [ask(three[k], "where", "1", "19.5")[0], knew(k)]) for k in (1, 2, 3)]
    assert check(three, trend(instances, polarity="improve")) == []
    instances[1]["evidence"] = instances[1]["evidence"][:1]
    found = check(three, trend(instances, polarity="improve"))
    assert any(p.startswith("instance 2: a mistake must cite a knew answer") for p in found), found
    assert not any(p.startswith("instance 1:") or p.startswith("instance 3:") for p in found)
    assert check(three, trend(instances)) == []                       # a good trend asks no knew answer


def test_captions_are_held_to_their_own_instances_areas(three):
    a, b, c = (area_fact(three[1], "A Site"), area_fact(three[2], "B Site"), area_fact(three[3], "Mid Courtyard"))
    again = area_fact(three[1], "A Site")
    kinds = {"body": "Seen in 3 of 3 matches, 4 moments."}
    ok = [inst(1, [a], "You held A Site."), inst(2, [b], "You held B Site."),
          inst(1, [again], "You held A Site."), inst(3, [c], "You held Mid Courtyard.")]
    assert check(three, trend(ok, **kinds)) == []
    swapped = deepcopy(ok)
    swapped[0]["caption"], swapped[1]["caption"] = "You held B Site.", "You held A Site."
    found = check(three, trend(swapped, **kinds))
    assert any(p.startswith("instance 1 caption:") and "B Site" in p for p in found), found
    assert any(p.startswith("instance 2 caption:") and "A Site" in p for p in found), found
    assert not any(p.startswith("instance 3") or p.startswith("instance 4") for p in found), found


def test_a_distance_only_another_match_measured_is_refused_in_a_caption_but_not_the_body(three):
    ref, answer = ask(three[1], "distance", "1", "19.5", three[1].snap.names[0], three[1].snap.names[1])
    metres = f"{answer['metres']:g}"
    instances = [inst(1, [ref]), inst(2, [ask(three[2], "where", "1", "19.5")[0]], f"They were {metres} m away."),
                 inst(3, [ask(three[3], "where", "1", "19.5")[0]])]
    found = check(three, trend(instances))
    assert any(p.startswith("instance 2 caption:") and "distance" in p for p in found), found
    instances[1]["caption"] = ""
    body = f"Seen in 3 of 3 matches, 3 moments. They were {metres} m away."
    assert check(three, trend(instances, body=body)) == []


def test_a_body_may_name_areas_grounded_in_different_matches(three):
    a, b = area_fact(three[1], "A Site"), area_fact(three[2], "B Site")
    instances = [inst(1, [a]), inst(2, [b]), inst(3, [area_fact(three[3], "A Site")])]
    body = "You held A Site and B Site. Seen in 3 of 3 matches, 3 moments."
    assert check(three, trend(instances, body=body)) == []
    found = check(three, trend(instances, body="You held Mid Courtyard. Seen in 3 of 3 matches, 3 moments."))
    assert any("the area Mid Courtyard" in p for p in found), found


FIGHT = {"t0": 10.0, "subject": 0, "enemy": "the enemy Raze", "enemy_gun": "Bucky", "my_gun": "Vandal",
         "known": {"how": "heard", "t": 7, "before_s": 3}, "won": True, "kill_weapon": None, "death": None}


def test_a_shared_gun_claim_needs_one_matchs_supporting_fight(three):
    def knew(k):
        return ask(three[k], "knew", "1", "15", "A")[0]

    fight = inject(three[1], "fight_fact", FIGHT)
    instances = [inst(1, [knew(1), fight]), inst(1, [knew(1)], t=21.0), inst(2, [knew(2)]), inst(3, [knew(3)])]
    body = "The enemy had a Bucky. Seen in 3 of 3 matches, 4 moments."
    assert check(three, trend(instances, polarity="improve", body=body)) == []
    instances[0]["evidence"] = [knew(1)]
    found = check(three, trend(instances, polarity="improve", body=body))
    assert any(p.startswith("body: names the enemy's Bucky") for p in found), found


def round_data(uuid, n):
    blobs = {n: toys.round_blob({**toys.ten(), 0: (5000, 5000)}, kills=DIES, n=n)}
    for player in blobs[n]["players"]:                  # the player's team attacks here and defended elsewhere
        player["side"] = {"A": "B", "B": "A"}.get(player.get("side"), player.get("side"))
    context = deepcopy(CONTEXT)
    context["match"] = {**context["match"], "uuid": uuid, "rounds": [n]}
    context["rounds"] = {str(n): {"db": {"winner": "team2"}, "stats": {"0": {"impact": -250}}, "kills": {}}}
    return snapshot.assemble(context, blobs, {n: ("ok", False, SHARES)}, util=None)


def test_a_shared_gun_claim_no_match_supports_fails_across_sides(tmp_path):
    runs = build(tmp_path, [match_data("u-a", DIES), round_data("u-b", 13), match_data("u-c", DIES)])
    sides = [runs[k].snap.view(r).side(runs[k].slot) for k, r in ((1, 1), (2, 13), (3, 1))]
    assert sides[0] != sides[1], sides
    instances = []
    for k, r in ((1, 1), (2, 13), (3, 1)):
        side = runs[k].snap.view(r).side(runs[k].slot)
        instances.append(inst(k, [ask(runs[k], "knew", str(r), "15", side)[0]], round_n=r))
    body = "The enemy had a Bucky. Seen in 3 of 3 matches, 3 moments."
    found = check(runs, trend(instances, polarity="improve", body=body))
    assert sum(p.startswith("body: names the enemy's Bucky") for p in found) == 1, found


def test_changed_trends_need_a_measure_from_the_counts(mixed):
    instances = where_instances(mixed, (1, 2))
    evidence = [counts_cite(r) for r in mixed.values()]
    base = {"polarity": "changed", "direction": "better", "measure": "deaths", "evidence": evidence,
            "body": "Deaths fell in 2 of 3 matches, 2 moments."}
    t = trend(instances, **base)
    assert check(mixed, t) == []
    assert t["measure_values"] == [1, 0, 0]
    for measure in ("match", "kind", "nonsense", None):
        found = check(mixed, trend(instances, **{**base, "measure": measure}))
        assert any("is not one of the per-match counts" in p for p in found), (measure, found)


def test_a_changed_trends_figures_are_the_measure_values(mixed):
    ref, answer = ask(mixed[1], "distance", "1", "19.5", mixed[1].snap.names[0], mixed[1].snap.names[1])
    instances = [inst(1, [ref]), where_instances(mixed, (2,))[0]]
    evidence = [counts_cite(r) for r in mixed.values()]
    base = {"polarity": "changed", "direction": "better", "measure": "deaths", "evidence": evidence}
    tail = "in 2 of 3 matches, 2 moments."
    assert check(mixed, trend(instances, **base, body=f"Deaths went 1, 0, 0 {tail}")) == []
    assert check(mixed, trend(instances, **base, body=f"The second match had 0 deaths {tail}")) == []
    stray = check(mixed, trend(instances, **base, body=f"Deaths hit 97 {tail}"))
    assert any("number 97" in p for p in stray), stray
    metres = f"{answer['metres']:g}"
    assert check(mixed, trend(instances, **base, body=f"One death was {metres} m away {tail}")) == []
    bare = check(mixed, trend(instances, **base, body=f"Deaths were {metres} {tail}"))
    assert any(f"number {metres}" in p for p in bare), bare


def test_a_flag_count_that_disappeared_is_zero(mixed):
    instances = where_instances(mixed, (1, 2))
    evidence = [counts_cite(r) for r in mixed.values()]
    t = trend(instances, polarity="changed", direction="better", measure="flags.first_death", evidence=evidence,
              body="First deaths went from 1 to 0 in 2 of 3 matches, 2 moments.")
    assert check(mixed, t) == []
    assert t["measure_values"][0] == 1 and t["measure_values"][1] == 0


def test_a_changed_trend_needs_every_matchs_counts_and_two_matches(mixed):
    instances = where_instances(mixed, (1, 2))
    evidence = [counts_cite(r) for r in mixed.values()]
    base = {"polarity": "changed", "direction": "better", "measure": "deaths",
            "body": "Deaths fell in 2 of 3 matches, 2 moments."}
    found = check(mixed, trend(instances, **base, evidence=evidence[:2]))
    assert any("missing the counts of match 3" in p for p in found), found
    found = check(mixed, trend(instances, **base))
    assert any("missing the counts of match 1" in p for p in found), found
    found = check(mixed, trend(instances[:1], **{**base, "body": "Deaths fell in 1 of 3 matches, 1 moment."},
                               evidence=evidence))
    assert any("at least 2 matches" in p for p in found), found


def test_direction_belongs_to_changed_trends_only(mixed, three):
    found = check(three, trend(where_instances(three), direction="better"))
    assert any("direction" in p for p in found), found
    evidence = [counts_cite(r) for r in mixed.values()]
    found = check(mixed, trend(where_instances(mixed, (1, 2)), polarity="changed", measure="deaths",
                               evidence=evidence, body="Deaths fell in 2 of 3 matches, 2 moments."))
    assert any("direction" in p for p in found), found


def test_other_trends_may_omit_evidence_but_what_they_cite_must_be_trusted(three):
    assert check(three, trend(where_instances(three), evidence=[counts_cite(three[1])])) == []
    found = check(three, trend(where_instances(three), evidence=["m1-q999"]))
    assert any("m1-q999" in p for p in found), found


def test_an_instance_needs_a_match_and_prefixed_evidence(three):
    instances = where_instances(three)
    instances[0]["match"] = 9
    instances[1]["evidence"] = ["q1"]
    found = check(three, trend(instances))
    assert any(p.startswith("instance 1: match must be") for p in found), found
    assert any(p.startswith("instance 2:") and "'q1'" in p for p in found), found


def test_a_log_line_edited_by_hand_is_not_evidence(three):
    instances = where_instances(three)
    path = three[2].directory / query.LOG
    text = path.read_text(encoding="utf-8")
    assert '"alive":true' in text
    path.write_text(text.replace('"alive":true', '"alive":false'), encoding="utf-8")
    found = check(three, trend(instances))
    assert any(p.startswith("instance 2:") and "could not be reproduced" in p for p in found), found


# ---- R1.1: match references and count phrases, repair ids ------------------------------------------------

def _knew_instances(runs):
    return [inst(k, [ask(runs[k], "where", "1", "19.5")[0], ask(runs[k], "knew", "1", "15", "A")[0]]) for k in (1, 2, 3)]


@pytest.mark.parametrize("sentence", [
    "It was clearest in match 2.", "Look at matches 1, 2 and 3.", "From match 1 to match 3 it held.",
    "Matches 1-3 all show it.", "See match #3.",
])
def test_a_body_may_refer_to_a_match_by_its_number(three, sentence):
    for polarity in ("good", "improve"):
        instances = _knew_instances(three) if polarity == "improve" else where_instances(three)
        found = check(three, trend(instances, polarity=polarity, body=f"Seen in 3 of 3 matches, 3 moments. {sentence}"))
        assert found == [], (polarity, sentence, found)


def test_a_match_reference_outside_the_runs_matches_fails(three):
    found = check(three, trend(where_instances(three), body="Seen in 3 of 3 matches, 3 moments. See match 9."))
    assert any("match 9 is not one of the 3 matches" in p for p in found), found
    found = check(three, trend(where_instances(three), body="Seen in 3 of 3 matches, 3 moments. See matches 1 and 4."))
    assert any("match 4 is not one of the 3 matches" in p for p in found), found
    found = check(three, trend(where_instances(three), body="Seen in 3 of 3 matches, 3 moments. See match 0."))
    assert any("match 0" in p for p in found), found


def test_a_caption_may_refer_only_to_its_own_match(three):
    instances = where_instances(three)
    instances[1]["caption"] = "In match 2 you held the angle."
    assert check(three, trend(instances)) == []
    instances[1]["caption"] = "In match 3 you held the angle."
    found = check(three, trend(instances))
    assert any(p.startswith("instance 2 caption:") and "match 3" in p for p in found), found
    instances[1]["caption"] = "In match 9 you held the angle."
    found = check(three, trend(instances))
    assert any(p.startswith("instance 2 caption:") and "match 9" in p for p in found), found
    instances[1]["caption"] = "Seen in 3 matches."
    assert check(three, trend(instances)) == []


def test_a_changed_trend_may_name_matches_beside_the_measure_values(mixed):
    instances = where_instances(mixed, (1, 2))
    evidence = [counts_cite(r) for r in mixed.values()]
    base = {"polarity": "changed", "direction": "better", "measure": "deaths", "evidence": evidence}
    tail = "in 2 of 3 matches, 2 moments."
    body = f"Deaths went from 1 in match 1 to 0 in match 3 {tail}"
    assert check(mixed, trend(instances, **base, body=body)) == []
    stray = check(mixed, trend(instances, **base, body=f"Deaths went from 1 in match 1 to 7 in match 3 {tail}"))
    assert any("number 7" in p for p in stray) and not any("number 3" in p for p in stray), stray


@pytest.mark.parametrize("phrase", [
    "Seen in 3 of the 3 matches", "Seen in 3 out of 3 matches", "Seen in 3 out of the 3 matches",
    "Seen across all 3 matches", "Seen over 3 matches", "Seen in 3 matches", "Seen in three of the three matches",
])
def test_every_natural_count_phrase_is_read_as_a_count(three, phrase):
    for polarity in ("good", "improve"):
        instances = _knew_instances(three) if polarity == "improve" else where_instances(three)
        found = check(three, trend(instances, polarity=polarity, body=f"{phrase}, 3 moments."))
        assert found == [], (polarity, phrase, found)


@pytest.mark.parametrize("phrase", [
    "Seen in 2 of the 3 matches", "Seen in 2 out of 3 matches", "Seen in 3 out of 4 matches",
    "Seen across all 4 matches", "Seen over 4 matches", "Seen in 2 matches", "Seen in 1 of 3 matches",
])
def test_a_wrong_count_phrase_fails_as_a_count(three, phrase):
    for polarity in ("good", "improve"):
        instances = _knew_instances(three) if polarity == "improve" else where_instances(three)
        found = check(three, trend(instances, polarity=polarity, body=f"{phrase}, 3 moments."))
        assert any("is wrong" in p for p in found), (polarity, phrase, found)


def test_all_n_matches_needs_the_trend_in_every_match(three):
    instances = where_instances(three)
    found = check(three, trend(instances, body="Seen across all 5 matches, 3 moments."), n=5)
    assert any("is wrong" in p and "all 5 matches" in p for p in found), found
    assert check(three, trend(instances, body="Seen over 3 matches, 3 moments."), n=5) == []
    found = check(three, trend(instances, body="Seen over 5 matches, 3 moments."), n=5)
    assert any("is wrong" in p for p in found), found


def test_a_wrong_count_in_a_changed_trend_fails_as_a_count_not_by_coincidence(mixed):
    instances = where_instances(mixed, (1, 2))
    evidence = [counts_cite(r) for r in mixed.values()]
    base = {"polarity": "changed", "direction": "better", "measure": "deaths", "evidence": evidence}
    for phrase in ("1 out of 3 matches", "2 of the 5 matches", "all 3 matches", "over 3 matches"):
        found = check(mixed, trend(instances, **base, body=f"Deaths fell in {phrase}, 2 moments."))
        assert any("is wrong" in p and phrase in p for p in found), (phrase, found)
    for phrase in ("2 out of 3 matches", "2 of the 3 matches", "over 2 matches"):
        assert check(mixed, trend(instances, **base, body=f"Deaths fell in {phrase}, 2 moments.")) == [], phrase


def test_a_caption_count_phrase_is_checked_too(three):
    instances = where_instances(three)
    instances[0]["caption"] = "Seen in 3 out of 3 matches."
    assert check(three, trend(instances)) == []
    instances[0]["caption"] = "Seen in 1 out of 3 matches."
    found = check(three, trend(instances))
    assert any(p.startswith("instance 1 caption:") and "is wrong" in p for p in found), found


def test_repair_messages_name_the_cited_ids_not_the_stripped_ones(tmp_path):
    import re as _re
    runs = build(tmp_path, [match_data("u-a", DIES), two_round_data("u-b"), match_data("u-c", DIES)])
    instances = where_instances(runs)
    cited = ask(runs[2], "where", "2", "19.5")[0]
    instances[1]["evidence"] = [cited]
    found = check(runs, trend(instances))
    assert any(f"{cited} is about round 2, not round 1" in p for p in found), found
    assert not any(_re.search(r"(?<![\w-])q\d+", p) for p in found), found


# ---- R1.2: a changed trend's direction is checked against its figures; worse is held to the improve rules ----

def changed(instances, runs, direction, measure="deaths", body=None, n=3, **over):
    evidence = [counts_cite(r) for r in runs.values()]
    body = body or f"Deaths changed in {len(set(i['match'] for i in instances))} of {n} matches, {len(instances)} moments."
    return trend(instances, polarity="changed", direction=direction, measure=measure, evidence=evidence, body=body, **over)


def series(tmp_path, deaths):
    return build(tmp_path, [match_data(f"u-{k}", DIES if d else KILLS) for k, d in enumerate(deaths)])


def test_a_direction_the_figures_contradict_fails(tmp_path):
    runs = series(tmp_path, [1, 0, 1])                      # deaths 1, 0, 1: the halves are equal
    found = check(runs, changed(where_instances(runs, (1, 2)), runs, "better"))
    assert any(p.startswith("no change") for p in found), found
    runs = series(tmp_path, [0, 0, 1])                      # deaths rose
    found = check(runs, changed(where_instances(runs, (1, 2)), runs, "better", body="Deaths rose in 2 of 3 matches, 2 moments."))
    assert any("the figures say worse, not better: older mean 0, newer mean 1" in p for p in found), found


@pytest.mark.parametrize("deaths, direction, ok", [
    ([1, 1, 1, 0, 0], "better", True), ([1, 1, 1, 0, 0], "worse", False),      # odd N: the middle match counts for nothing
    ([0, 0, 1, 1, 1], "worse", True), ([0, 0, 1, 1, 1], "better", False),
    ([0, 0, 1, 0, 0], "better", False), ([0, 0, 1, 0, 0], "worse", False),      # equal halves: no change
    ([1, 0, 1, 0, 0], "better", True),                                           # 0.5 against 0
    ([1, 1, 0, 0], "better", True), ([1, 1, 0, 0], "worse", False),             # even N
    ([0, 0, 1, 1], "worse", True), ([0, 1, 1, 0], "worse", False),
    ([1, 0, 0, 1], "better", False),
])
def test_the_newer_half_against_the_older_decides_the_direction(tmp_path, deaths, direction, ok):
    n = len(deaths)
    runs = series(tmp_path, deaths)
    instances = [inst(k, [ask(runs[k], "knew", "1", "15", runs[k].snap.view(1).side(runs[k].slot))[0]]) for k in (1, 2)]
    found = check(runs, changed(instances, runs, direction, n=n, body=f"Deaths changed in 2 of {n} matches, 2 moments."), n=n)
    if ok:
        assert found == [], found
    else:
        assert any(p.startswith(("no change", "the figures say")) for p in found), found


def test_a_measure_with_no_clear_sign_cannot_be_a_changed_measure(mixed):
    evidence = [counts_cite(r) for r in mixed.values()]
    for measure in ("util_casts", "fights", "flags.death_traded", "flags.stack_seen_elsewhere", "flags.gun_handover"):
        found = check(mixed, trend(where_instances(mixed, (1, 2)), polarity="changed", direction="better",
                                   measure=measure, evidence=evidence, body="It rose in 2 of 3 matches, 2 moments."))
        assert any(f"{measure} has no better or worse direction" in p for p in found), (measure, found)


def test_every_measure_is_signed_or_listed_as_unsigned():
    unsigned = {"util_casts", "fights", "flags.death_traded", "flags.stack_seen_elsewhere", "flags.gun_handover"}
    assert set(trends.MEASURES) == set(trends.MEASURE_SIGN) | unsigned
    assert not set(trends.MEASURE_SIGN) & unsigned
    assert set(trends.MEASURE_SIGN.values()) == {1, -1}
    assert {m for m, s in trends.MEASURE_SIGN.items() if s == 1} == {
        "rounds_won", "kills", "fights_won", "flags.first_kill", "flags.flash_led_to_kill"}


def test_a_changed_worse_trend_is_held_to_the_improve_rules(tmp_path):
    runs = series(tmp_path, [0, 0, 1])                                           # deaths rose: "worse" is right
    body = "Deaths rose in 2 of 3 matches, 2 moments."
    found = check(runs, changed(where_instances(runs, (1, 2)), runs, "worse", body=body))
    assert any("a mistake must cite a knew answer" in p for p in found), found
    knew = [inst(k, [ask(runs[k], "knew", "1", "15", runs[k].snap.view(1).side(runs[k].slot))[0]]) for k in (1, 2)]
    assert check(runs, changed(knew, runs, "worse", body=body)) == []


def test_the_same_changed_trend_as_better_needs_no_knew_answer(mixed):
    found = check(mixed, changed(where_instances(mixed, (1, 2)), mixed, "better",
                                 body="Deaths fell in 2 of 3 matches, 2 moments."))
    assert found == [], found
