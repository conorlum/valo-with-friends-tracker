"""Offline contracts for the momentum research report and CLI (no database).

A toy cache of simulated matches goes through `momentum_research report`; the tests read the markdown it writes.
"""

import gzip
import json
import re
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
WEBAPP = HERE.parents[1]
REPO = HERE.parents[2]
sys.path.insert(0, str(WEBAPP / "scripts"))
sys.path.insert(0, str(HERE))
import momentum_research as mres
import momentum_rows as mr
import momentum_sim as sim

N_MATCHES = 60
DRAWS = "20"
FRIEND_NAMES = {1: "friend-a", 2: "friend-b", 3: "friend-c", 4: "friend-d", 5: "friend-e"}
STRANGER_NAMES = {101 + i: f"stranger-{chr(120 + i % 3)}{i}" for i in range(5)}
ALL_CONDITIONS = mr.EVENT_NAMES + mr.AFTER_ROUND_NAMES + mr.ENTERING_NAMES + mr.MATCH_LEVEL_NAMES


@pytest.fixture(scope="module")
def toy():
    matches, _truth = sim.simulate_matches(3, N_MATCHES, effect_pts=6.0)
    return matches


@pytest.fixture(scope="module")
def cache_file(toy, tmp_path_factory):
    path = tmp_path_factory.mktemp("cache") / "cache.json.gz"
    # the stranger names are planted in the player table on purpose: nothing may print them
    mres.write_cache(path, toy, {**FRIEND_NAMES, **STRANGER_NAMES})
    return path


@pytest.fixture(scope="module")
def report_text(cache_file, tmp_path_factory):
    out = tmp_path_factory.mktemp("report") / "report.md"
    assert mres.main(["report", "--cache", str(cache_file), "--out", str(out), "--draws", DRAWS]) == 0
    return out.read_text(encoding="utf-8")


# ---------------------------------------------------------------- the cache

def test_cache_round_trip_keeps_matches_and_friends_only(toy, cache_file):
    matches, names = mres.load_cache(cache_file)
    assert [m.to_dict() for m in matches] == [m.to_dict() for m in toy]
    assert names == FRIEND_NAMES  # stranger names planted in the file are dropped on load
    with gzip.open(cache_file, "rt", encoding="utf-8") as f:
        raw = json.load(f)
    assert set(raw) == {"matches", "friend_names"}


# ---------------------------------------------------------------- the report's content

def test_every_condition_is_named(report_text):
    missing = [c for c in ALL_CONDITIONS if c not in report_text]
    assert not missing


def test_columns_and_labels(report_text):
    for word in ("Placebo", "Holm", "BH q", "n events", "window rounds", "comparison rounds", "duels", "matches",
                 "kills per round", "first-blood rate", "n/a: defined by the event", "no placebo",
                 "95% CI", "raw p"):
        assert word in report_text, word


def test_secondary_notes_and_caveats(report_text):
    assert "biased downward" in report_text  # kills per round after a multikill
    assert "shrinks any true effect toward 0" in report_text  # event rounds dropped from both sets
    assert "negative" in report_text and "kills_ahead" in report_text  # demeaning caveat
    assert "reference" in report_text  # match-level reference levels are stated


def test_families_are_listed(report_text):
    assert "Holm family" in report_text
    assert "BH family" in report_text


def test_every_k_and_measure_in_the_primary_table(report_text):
    primary = report_text.split("## Primary")[1].split("\n## ")[0]
    for event in ("multikill", "first_kill"):
        for k in (1, 2, 3):
            for measure in ("a", "b"):
                assert f"| {event} | {k} | {measure} |" in primary, (event, k, measure)


def test_friends_named_and_strangers_never(report_text):
    for name in FRIEND_NAMES.values():
        assert name in report_text, name
    for name in STRANGER_NAMES.values():
        assert name not in report_text, name


def test_no_match_id_anywhere(report_text):
    for i in range(sim.FIRST_MATCH_ID, sim.FIRST_MATCH_ID + N_MATCHES + 5):
        assert str(i) not in report_text, i


def test_squad_levels_use_friend_names_not_ids(report_text):
    squad = report_text.split("squad")  # the squad section shows names, never a tuple of ids
    assert "(1, 2" not in report_text and "[1, 2" not in report_text
    assert len(squad) > 1


def test_caveat_names_the_upward_bias_for_kills_behind(report_text):
    caveat = report_text.split("Caveat, kills_ahead")[1].split("\n\n")[0]
    assert "kills_behind is biased upward" in caveat
    assert "kills_ahead is biased downward" in caveat


def test_a_level_no_friend_holds_is_not_stored_or_counted(cache_file):
    matches, _names = mres.load_cache(cache_file)
    ctx = mres.Context(matches, 10)
    levels = ctx.levels()["session"]
    base = mres._roundtrip(mres.compute_unit(ctx, ("match", "session", 0)))
    stranger_keys = [(pid, m.match_id) for m in matches[:6] for pid in set(m.player_id.values())
                     if pid > 100][:4]
    assert stranger_keys
    for key in stranger_keys:
        levels[key] = 99  # a level only strangers hold
    res = mres._roundtrip(mres.compute_unit(ctx, ("match", "session", 0)))
    assert [lv["level"] for lv in res["levels"]] == [lv["level"] for lv in base["levels"]]
    assert all(lv["n_matches"] > 0 for lv in res["levels"])
    assert not [e for e in mres._expl_entries({"match|session|0": res}) if e["level"]["n_matches"] == 0]


def test_per_friend_paragraph_states_the_floor(report_text):
    section = report_text.split("## Per friend")[1].split("\n## ")[0]
    assert "20 matches" in section


# ---------------------------------------------------------------- D11: the row floor

def _levels_ctx(cache_file, assign):
    """A Context whose session levels are exactly `assign(pid, match index) -> level or None` for the friends."""
    matches, _names = mres.load_cache(cache_file)
    ctx = mres.Context(matches, 20)
    ctx._levels = {n: {} for n in mr.MATCH_LEVEL_NAMES}
    for i, m in enumerate(matches):
        for pid in sorted(set(m.player_id.values())):
            if pid > 100:
                continue
            level = assign(pid, i)
            if level is not None:
                ctx._levels["session"][(pid, m.match_id)] = level
    return ctx


def _level_row(res, level):
    return next(lv for lv in res["levels"] if lv["level"]["text"] == str(level))


def test_a_match_level_at_nineteen_matches_shows_the_raw_figure_but_no_ci_or_p(cache_file):
    ctx = _levels_ctx(cache_file, lambda pid, i: 2 if (pid == 1 and i < 19) else 1)
    res = mres._roundtrip(mres.compute_unit(ctx, ("match", "session", 0)))
    eff = _level_row(res, 2)["pooled"]["a"]
    assert eff["n_matches"] == 19 and eff["below_floor"] is True
    assert eff["est"] == eff["est"]  # the raw figure is there (not NaN)
    assert eff["lo"] != eff["lo"] and eff["p"] != eff["p"] and eff["p_label"] == "n/a"
    assert eff["ref_matches"] >= 20


def test_a_match_level_at_twenty_matches_gets_its_ci(cache_file):
    ctx = _levels_ctx(cache_file, lambda pid, i: 2 if (pid == 1 and i < 20) else 1)
    res = mres._roundtrip(mres.compute_unit(ctx, ("match", "session", 0)))
    eff = _level_row(res, 2)["pooled"]["a"]
    assert eff["n_matches"] == 20 and not eff.get("below_floor")
    assert eff["lo"] == eff["lo"] and eff["p"] == eff["p"]


def test_the_reference_level_needs_twenty_matches_too(cache_file):
    ctx = _levels_ctx(cache_file, lambda pid, i: 1 if i < 19 else 2)
    res = mres._roundtrip(mres.compute_unit(ctx, ("match", "session", 0)))
    eff = _level_row(res, 2)["pooled"]["a"]
    assert eff["n_matches"] == 41 and eff["ref_matches"] == 19
    assert eff["below_floor"] is True and eff["lo"] != eff["lo"]


def test_a_level_no_friend_shares_with_the_reference_is_not_estimable(cache_file):
    """F7: friend 1 only at level 2, friend 2 only at the reference: lstsq used to give +0.00 [0.00, 0.00]."""
    ctx = _levels_ctx(cache_file, lambda pid, i: 2 if pid == 1 else 1 if pid == 2 else None)
    res = mres._roundtrip(mres.compute_unit(ctx, ("match", "session", 0)))
    for m in ("a", "b", "kills", "first_blood"):
        eff = _level_row(res, 2)["pooled"][m]
        assert eff["not_estimable"] is True and eff["est"] != eff["est"], m
        assert eff["p_label"] == "n/a"
    cell = mres._ci_cell(_level_row(res, 2)["pooled"]["a"])
    assert "no friend has both" in cell
    assert mres._effect_cell(_level_row(res, 2)["pooled"]["a"], "a") == "n/a"


def test_floored_and_unestimable_rows_are_not_in_the_bh_family(cache_file):
    ctx = _levels_ctx(cache_file, lambda pid, i: 2 if (pid == 1 and i < 19) else 1)
    res = mres._roundtrip(mres.compute_unit(ctx, ("match", "session", 0)))
    entries = mres._expl_entries({"match|session|0": res})
    assert entries and mres._family([e for e in entries]) == []
    q = mres._adjusted_cells([e["eff"] for e in entries], mres.ms.bh)
    assert q == ["n/a"] * len(entries)


def test_the_squad_reference_is_fixed_to_other():
    assert mres.FIXED_REFERENCE["squad"] == "other"
    assert mres._reference("squad", [], {}) == "other"


def test_pooled_rows_below_the_floor_are_floored_too(cache_file):
    matches, _names = mres.load_cache(cache_file)
    few = matches[:19]  # 19 matches in all: every pooled figure rests on fewer than 20
    ctx = mres.Context(few, 20)
    res = mres._roundtrip(mres.compute_unit(ctx, ("window", "multikill", 2)))
    for m in ("a", "b", "kills", "first_blood"):
        e = res["pooled"][m]
        assert e["n_matches"] <= 19 and e["below_floor"] is True and e["p_label"] == "n/a", m
        assert e["est"] == e["est"]
        for key in ("placebo", "placebo_clean", "sensitivity"):
            if m in res[key]:
                e2 = res[key][m]
                assert e2.get("below_floor") is True or e2["est"] != e2["est"], (key, m)
                assert e2["p_label"] == "n/a"
    for friend in res["friends"]["a"].values():
        assert friend["p_label"] == "n/a" and friend.get("below_floor") is True


def test_the_report_states_the_row_floor(report_text):
    assert "at least 20 matches" in report_text
    assert "not in the BH family" in report_text


def test_a_figure_with_dropped_draws_says_so():
    e = {"est": 1.0, "lo": 0.5, "hi": 2.0, "n_draws": 90, "n_dropped": 10}
    assert "90 of 100 draws" in mres._ci_cell(e)
    assert "draws" not in mres._ci_cell({**e, "n_dropped": 0})


def test_every_table_row_is_as_wide_as_its_header(report_text):
    for block in report_text.split("\n\n"):  # a table is a run of lines with no blank line in it
        lines = [ln for ln in block.splitlines() if ln.startswith("|")]
        if not lines:
            continue
        width = lines[0].count("|")
        assert all(ln.count("|") == width for ln in lines), lines[0]


def test_bh_family_size_counts_only_rows_with_a_p(report_text):
    section = report_text.split("## Correction families")[1].split("\n## ")[0]
    line = next(ln for ln in section.splitlines() if ln.startswith("BH family"))
    stated = int(re.search(r"exploratory, (\d+) tests", line).group(1))
    counted = sum(int(ln.rsplit(": ", 1)[1]) for ln in section.splitlines() if ln.startswith("- "))
    assert stated == counted


def test_holm_family_states_how_many_of_its_four_have_a_p(report_text):
    section = report_text.split("## Correction families")[1].split("\n## ")[0]
    assert re.search(r"Holm family \(primary, K=2\): .*\b[0-4] of 4\b", section)


# ---------------------------------------------------------------- F12: the bound is 2 / draws

def test_zero_p_label_and_correction_input_use_two_over_draws():
    assert mres.ms.summarise(1.0, list(range(1, 21)))["p_label"] == "< 0.1"
    cells = mres._adjusted_cells([_eff(0.0, 100), _eff(0.5, 100)], mres.ms.bh)
    assert cells[0] == "< 0.04"  # (2 / 100) x 2 tests / rank 1


def test_report_explains_the_two_over_draws_bound(report_text):
    assert "2/draws" in report_text and "1/draws" not in report_text


# ---------------------------------------------------------------- F4 / F5 / F6 / F9 / F10 / F11: the report's words

def test_clean_placebo_columns_are_beside_the_declared_one(report_text):
    primary = report_text.split("## Primary")[1].split("\n## ")[0]
    header = next(ln for ln in primary.splitlines() if ln.startswith("| Event"))
    for col in ("Placebo effect", "Placebo 95% CI", "Placebo window rounds", "Placebo matches",
                "Clean placebo effect", "Clean placebo 95% CI", "Clean placebo window rounds",
                "Clean placebo matches"):
        assert col in header, col
    assert "added after the first report was read" in report_text
    assert "declared placebo is unchanged" in report_text


def test_clean_placebo_is_a_second_result_with_its_own_seed(cache_file):
    matches, _names = mres.load_cache(cache_file)
    ctx = mres.Context(matches, 10)
    res = mres.compute_unit(ctx, ("window", "multikill", 2))
    assert set(res["placebo_clean"]) == {"a", "b"}
    for m in ("a", "b"):
        assert res["placebo_clean"][m]["n_window"] <= res["placebo"][m]["n_window"]
    assert any(res["placebo_clean"][m]["n_window"] < res["placebo"][m]["n_window"] for m in ("a", "b"))
    keys = {mres.placebo_clean_key("multikill", 2, m) for m in ("a", "b")}
    assert len(keys) == 2
    assert not keys & {"multikill|2|a|placebo", "multikill|2|b|placebo", "multikill|2|a|friend"}
    assert not keys & {mres.sensitivity_key("multikill", 2, m) for m in ("a", "b")}
    ent = mres.compute_unit(ctx, ("entering", "full_buy_after_save", 1))
    assert set(ent["placebo_clean"]) == {"a", "b"}
    assert not mres.compute_unit(ctx, ("entering", "kills_ahead", 1))["placebo_clean"]


def test_the_clean_placebo_is_in_no_correction_family(report_text, cache_file):
    section = report_text.split("## Correction families")[1].split("\n## ")[0]
    assert "clean placebo" in section.lower()


def test_placebo_figures_carry_their_own_n(cache_file):
    matches, _names = mres.load_cache(cache_file)
    ctx = mres.Context(matches, 10)
    res = mres._roundtrip(mres.compute_unit(ctx, ("window", "multikill", 2)))
    for key in ("placebo", "placebo_clean"):
        for m in ("a", "b"):
            cells = mres._placebo_cells(res, m)[:4] if key == "placebo" else mres._placebo_cells(res, m)[4:]
            assert cells[2] != "–" and cells[3] != "–"
            assert cells[2] == str(res[key][m]["n_obs_rounds"]) and cells[3] == str(res[key][m]["n_matches"])


def test_full_buy_after_save_row_is_caveated_as_not_like_for_like(report_text):
    assert "full_buy_after_save" in report_text
    caveat = report_text.split("Caveat, full_buy_after_save")[1].split("\n\n")[0]
    assert "not like for like" in caveat and "economy" in caveat


def test_measure_b_note_says_impact_reads_the_next_round(report_text):
    assert "next round's economy" in report_text
    note = report_text.split("next round's economy")[0].split("\n")[-1].lower()
    assert "measure b" in note
    assert "rounds 2 and 14" in report_text
    after = report_text.split("next round's economy")[1].split("\n")[0].lower()
    assert "measure a" in after and "unaffected" in after


def test_the_never_inflates_sentence_is_about_the_exclusion_only(report_text):
    line = next(ln for ln in report_text.splitlines() if "never inflates" in ln)
    assert "exclusion" in line and "+0.5" in line
    assert "shrinks any true effect toward 0" in line


def test_families_note_names_the_biased_kills_rows_as_members(report_text):
    section = report_text.split("## Correction families")[1].split("\n## ")[0]
    assert "kills_ahead and kills_behind" in section and "lower" in section


def test_match_level_rows_show_the_reference_n(report_text):
    exploratory = report_text.split("## Exploratory conditions")[1].split("\n## ")[0]
    header = next(ln for ln in exploratory.splitlines() if ln.startswith("| Condition"))
    assert "Reference matches" in header
    secondary = report_text.split("## Secondary measures")[1].split("\n## ")[0]
    assert "Reference matches" in next(ln for ln in secondary.splitlines() if ln.startswith("| Condition"))


def test_counts_note_says_what_window_rounds_and_matches_count(report_text):
    assert "a duel" in report_text.split("matches: matches with")[1].split("\n\n")[0]


def test_module_docstring_names_no_partial_option():
    assert "--partial" not in mres.__doc__


def _eff(p, n_draws=1000):
    return {"p": p, "n_draws": n_draws}


def _fake_results(ps):
    members = [(e, m) for e in mres.PRIMARY_EVENTS for m in mres.PRIMARY_MEASURES]
    return {f"window|{e}|{mres.HOLM_K}": {"pooled": {mm: _eff(p) for (ee, mm), p in zip(members, ps) if ee == e}}
            for e in mres.PRIMARY_EVENTS}


def test_adjusted_zero_p_prints_an_upper_bound_never_a_bare_zero():
    holm = mres._holm_map(_fake_results([0.0, 0.01, 0.2, float("nan")]))
    cells = list(holm.values())
    assert cells[0] == "< 0.006"  # three finite tests: 3 x 2/1000 (F12: p is 2 x the share)
    assert cells[3] == "n/a"
    assert cells[1] != "0" and cells[2] != "0"
    holm4 = mres._holm_map(_fake_results([0.0, 0.01, 0.2, 0.5]))
    assert holm4[("multikill", "a")] == "< 0.008"
    cells = mres._adjusted_cells([_eff(0.0), _eff(0.0), _eff(0.3), _eff(float("nan"))], mres.ms.bh)
    assert cells[0].startswith("< ") and cells[1].startswith("< ") and cells[3] == "n/a"
    assert all(c not in ("0", "0.0") for c in cells)


# ---------------------------------------------------------------- D9: score-difference sensitivity

def _sensitivity(report_text):
    assert "## Score-difference sensitivity" in report_text
    return report_text.split("## Score-difference sensitivity")[1].split("\n## ")[0]


def test_sensitivity_rows_and_note_are_in_the_report(report_text):
    section = _sensitivity(report_text)
    assert "uncorrected" in section
    assert "+0.5" in section and "no effect" in section
    for event in ("multikill", "first_kill"):
        for k in (1, 2, 3):
            for measure in ("a", "b"):
                assert f"| {event} | {k} | {measure} |" in section, (event, k, measure)
    rows = [r for r in section.splitlines() if r.startswith("| ") and "---" not in r and "Event" not in r]
    assert len(rows) == 12
    for r in rows:
        assert "[" in r or "n/a" in r  # a CI (or n/a) on every row


def test_sensitivity_is_in_neither_correction_family(report_text, cache_file, tmp_path):
    section = report_text.split("## Correction families")[1].split("\n## ")[0]
    assert "sensitivity" in section.lower()  # named as outside both families
    # the Holm column of the primary table is filled for K=2 rows only (four tests), and sensitivity rows have
    # no Holm or BH column at all
    sens = _sensitivity(report_text)
    header = [ln for ln in sens.splitlines() if ln.startswith("| Event")][0]
    assert "Holm" not in header and "BH" not in header
    # the BH family size is unchanged by the sensitivity rows
    results = {}
    matches, names = mres.load_cache(cache_file)
    ctx = mres.Context(matches, 10)
    for unit in mres.all_units():
        results[mres.unit_key(unit)] = mres._roundtrip(mres.compute_unit(ctx, unit))
    for key, res in results.items():
        if res["kind"] == "window" and res["name"] in mres.PRIMARY_EVENTS:
            assert set(res["sensitivity"]) == {"a", "b"}
    assert not [e for e in mres._expl_entries(results) if e["res"]["name"] in mres.PRIMARY_EVENTS]
    assert len(mres._holm_map(results)) == 4


def test_sensitivity_has_its_own_seed_keys(cache_file):
    matches, _names = mres.load_cache(cache_file)
    ctx = mres.Context(matches, 10)
    res = mres.compute_unit(ctx, ("window", "multikill", 2))
    keys = mres.sensitivity_key("multikill", 2, "a"), mres.sensitivity_key("multikill", 2, "b")
    assert len(set(keys)) == 2
    assert not set(keys) & {"multikill|2|a|friend", "multikill|2|b|friend", "multikill|2|a|placebo"}
    assert set(res["sensitivity"]) == {"a", "b"}


# ---------------------------------------------------------------- the repo guard (R7)

def test_out_inside_the_repo_exits_2_and_writes_nothing(cache_file):
    inside = REPO / "webapp" / "momentum_report_test_must_not_exist.md"
    assert mres.main(["report", "--cache", str(cache_file), "--out", str(inside), "--draws", DRAWS]) == 2
    assert not inside.exists()
    assert not Path(str(inside) + ".partial.json").exists()


def test_cache_inside_the_repo_exits_2(tmp_path):
    inside = REPO / "webapp" / "momentum_cache_test_must_not_exist.json.gz"
    assert mres.main(["report", "--cache", str(inside), "--out", str(tmp_path / "r.md"), "--draws", DRAWS]) == 2
    assert not (tmp_path / "r.md").exists()


def test_path_check_is_case_insensitive_on_windows(tmp_path):
    shouty = str(REPO / "WEBAPP" / "x.md")
    # on Windows the folder is the same one; elsewhere REPO/WEBAPP does not exist, but REPO itself still has .git
    assert mres.inside_repo(Path(shouty)) is True
    assert not mres.inside_repo(tmp_path / "x.md")


def _fake_checkouts(tmp_path):
    """A main checkout (.git folder), a worktree (.git file) and a bare folder, side by side."""
    main = tmp_path / "main"
    (main / ".git").mkdir(parents=True)
    (main / "webapp").mkdir()
    wt = tmp_path / "wt"
    (wt / "webapp").mkdir(parents=True)
    (wt / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    plain = tmp_path / "plain"
    plain.mkdir()
    return main, wt, plain


def test_a_path_in_any_checkout_is_inside_the_repo(tmp_path):
    """F8 / R7: the main checkout, a sibling worktree and anything under them are refused, not just this one."""
    main, wt, plain = _fake_checkouts(tmp_path)
    for path in (main / "webapp" / "r.md", wt / "webapp" / "r.md", wt / "r.md", main / "deep" / "er" / "x.json",
                 main):
        assert mres.inside_repo(path), path
    assert not mres.inside_repo(plain / "r.md")


def test_out_in_another_checkout_exits_2_for_every_command(tmp_path, cache_file, monkeypatch):
    main, wt, plain = _fake_checkouts(tmp_path)
    for bad in (main / "webapp" / "r.md", wt / "webapp" / "r.md"):
        assert mres.main(["report", "--cache", str(cache_file), "--out", str(bad), "--draws", DRAWS]) == 2
        assert mres.main(["export", "--out", str(bad)]) == 2
        assert not bad.exists() and not Path(str(bad) + ".partial.json").exists()
        assert not Path(str(bad) + ".parts").exists()
    # a cache in another checkout is refused too
    assert mres.main(["report", "--cache", str(wt / "webapp" / "c.json.gz"), "--out", str(plain / "r.md"),
                      "--draws", DRAWS]) == 2


def test_export_out_inside_the_repo_exits_2():
    inside = REPO / "webapp" / "momentum_export_test_must_not_exist.json.gz"
    assert mres.main(["export", "--out", str(inside)]) == 2
    assert not inside.exists()


class FakeSource:
    """Stands in for the database read: serves toy matches and records every player id it is asked for."""

    def __init__(self, matches, friend_ids, names):
        self.matches = {m.match_id: m for m in matches}
        self._friends = set(friend_ids)
        self._names = names
        self.asked_names: list = []
        self.fetched: list = []

    def friend_ids(self):
        return set(self._friends)

    def match_ids(self):
        return sorted(self.matches)

    def names(self, player_ids):
        self.asked_names.append(set(player_ids))
        return {p: self._names[p] for p in player_ids}

    def fetch(self, ids, friend_ids):
        self.fetched.append(list(ids))
        return [self.matches[i] for i in ids]


@pytest.fixture
def small_batches(monkeypatch):
    monkeypatch.setattr(mres, "BATCH_SIZE", 25)


def _export(monkeypatch, source, out):
    monkeypatch.setattr(mres, "open_source", lambda: source)
    return mres.main(["export", "--out", str(out)])


def test_export_writes_a_loadable_cache_in_batches_and_removes_its_parts(toy, tmp_path, monkeypatch, small_batches):
    source = FakeSource(toy, FRIEND_NAMES, {**FRIEND_NAMES, **STRANGER_NAMES})
    out = tmp_path / "cache.json.gz"
    assert _export(monkeypatch, source, out) == 0
    assert len(source.fetched) == 3  # 60 matches in batches of 25
    assert not Path(str(out) + ".parts").exists()  # F3: parts only resume an interrupted run
    matches, names = mres.load_cache(out)
    assert [m.to_dict() for m in matches] == [m.to_dict() for m in toy]
    assert names == FRIEND_NAMES


def test_export_asks_for_friends_only(toy, tmp_path, monkeypatch, small_batches):
    source = FakeSource(toy, FRIEND_NAMES, {**FRIEND_NAMES, **STRANGER_NAMES})
    assert _export(monkeypatch, source, tmp_path / "cache.json.gz") == 0
    asked = set().union(*source.asked_names)
    assert asked and asked <= set(FRIEND_NAMES)
    assert not asked & set(STRANGER_NAMES)


class _Dies(FakeSource):
    """Dies on its second batch, leaving one part behind."""

    def fetch(self, ids, friend_ids):
        if len(self.fetched) == 1:
            raise _Stop
        return super().fetch(ids, friend_ids)


def _interrupted(monkeypatch, toy, out, friends=FRIEND_NAMES):
    with pytest.raises(_Stop):
        _export(monkeypatch, _Dies(toy, friends, FRIEND_NAMES), out)
    return Path(str(out) + ".parts")


def test_a_finished_export_is_refetched_in_full_when_the_data_changed_and_the_ids_did_not(
        toy, tmp_path, monkeypatch, small_batches):
    """F3: the stored parts used to be reused whenever the match ids matched, freezing is_friend, Impact, ..."""
    import copy
    out = tmp_path / "cache.json.gz"
    assert _export(monkeypatch, FakeSource(toy, FRIEND_NAMES, FRIEND_NAMES), out) == 0
    changed = copy.deepcopy(toy)
    changed[0].rounds[0].impact[next(iter(changed[0].rounds[0].impact))] = (123.0, 4.0)
    second = FakeSource(changed, FRIEND_NAMES, FRIEND_NAMES)
    assert _export(monkeypatch, second, out) == 0
    assert len(second.fetched) == 3  # every batch, none skipped
    matches, _ = mres.load_cache(out)
    assert [m.to_dict() for m in matches] == [m.to_dict() for m in changed]


def test_export_refetches_a_batch_whose_ids_changed(toy, tmp_path, monkeypatch, small_batches):
    out = tmp_path / "cache.json.gz"
    parts = _interrupted(monkeypatch, toy[:50], out)  # batch 1 of 2 written, then death
    assert len(list(parts.glob("*.json.gz"))) == 1
    # ten more matches arrive before the resume: batch 2's first id is unchanged, and batch 1 still matches
    second = FakeSource(toy[:60], FRIEND_NAMES, FRIEND_NAMES)
    assert _export(monkeypatch, second, out) == 0
    ids = second.match_ids()
    assert second.fetched == [ids[25:50], ids[50:60]]  # batch 2 was never written, batch 3 is new
    matches, _ = mres.load_cache(out)
    assert [m.match_id for m in matches] == ids


def test_a_resumed_export_refetches_a_part_written_for_another_friend_set(toy, tmp_path, monkeypatch,
                                                                         small_batches):
    """F3: a part carries the friend ids it was cut with; a resume with a different friend list refetches it."""
    out = tmp_path / "cache.json.gz"
    parts = _interrupted(monkeypatch, toy, out, friends={1: "a", 2: "b"})
    stored = mres._read_part(next(parts.glob("*.json.gz")))
    assert stored["friends"] == [1, 2]
    resumed = FakeSource(toy, FRIEND_NAMES, FRIEND_NAMES)  # five friends now
    assert _export(monkeypatch, resumed, out) == 0
    assert len(resumed.fetched) == 3  # the stale part was not trusted
    matches, _ = mres.load_cache(out)
    assert [m.to_dict() for m in matches] == [m.to_dict() for m in toy]
    flagged = {pid for m in matches for pid, f in m.is_friend.items() if f}
    assert flagged == set(FRIEND_NAMES)


def test_a_resumed_export_reuses_parts_cut_with_the_same_friends(toy, tmp_path, monkeypatch, small_batches):
    out = tmp_path / "cache.json.gz"
    _interrupted(monkeypatch, toy, out)
    resumed = FakeSource(toy, FRIEND_NAMES, FRIEND_NAMES)
    assert _export(monkeypatch, resumed, out) == 0
    assert len(resumed.fetched) == 2  # the first batch is kept


def test_export_resumes_after_an_interrupted_run(toy, tmp_path, monkeypatch, small_batches):
    out = tmp_path / "cache.json.gz"

    class Dies(FakeSource):
        def fetch(self, ids, friend_ids):
            if len(self.fetched) == 1:
                raise _Stop
            return super().fetch(ids, friend_ids)

    with pytest.raises(_Stop):
        _export(monkeypatch, Dies(toy, FRIEND_NAMES, FRIEND_NAMES), out)
    parts = Path(str(out) + ".parts")
    assert len(list(parts.glob("*.json.gz"))) == 1 and not list(parts.glob("*.tmp")) and not out.exists()
    resumed = FakeSource(toy, FRIEND_NAMES, FRIEND_NAMES)
    assert _export(monkeypatch, resumed, out) == 0
    assert len(resumed.fetched) == 2
    assert [m.match_id for m in mres.load_cache(out)[0]] == [m.match_id for m in toy]


def test_export_parts_inside_the_repo_are_refused():
    inside = REPO / "webapp" / "momentum_export_test_must_not_exist.json.gz"
    assert mres.main(["export", "--out", str(inside)]) == 2
    assert not Path(str(inside) + ".parts").exists()


# ---------------------------------------------------------------- the partial file

class _Stop(Exception):
    pass


def test_rerun_skips_finished_conditions_and_matches_a_clean_run(cache_file, tmp_path, monkeypatch):
    clean = tmp_path / "clean.md"
    assert mres.main(["report", "--cache", str(cache_file), "--out", str(clean), "--draws", DRAWS]) == 0

    real = mres.compute_unit
    out = tmp_path / "resumed.md"
    args = ["report", "--cache", str(cache_file), "--out", str(out), "--draws", DRAWS]

    seen = []

    def stop_after_three(ctx, unit):
        if len(seen) == 3:
            raise _Stop
        seen.append(unit)
        return real(ctx, unit)

    monkeypatch.setattr(mres, "compute_unit", stop_after_three)
    with pytest.raises(_Stop):
        mres.main(args)
    partial = Path(str(out) + ".partial.json")
    assert partial.exists() and not out.exists()
    assert len(json.loads(partial.read_text(encoding="utf-8"))["units"]) == 3

    calls = []

    def counting(ctx, unit):
        calls.append(unit)
        return real(ctx, unit)

    monkeypatch.setattr(mres, "compute_unit", counting)
    assert mres.main(args) == 0
    assert len(calls) == len(mres.all_units()) - 3
    assert not (set(calls) & set(seen))
    assert out.read_text(encoding="utf-8") == clean.read_text(encoding="utf-8")


def test_partial_from_other_draws_is_not_reused(cache_file, tmp_path, monkeypatch):
    out = tmp_path / "r.md"
    real = mres.compute_unit
    seen = []

    def stop_after_one(ctx, unit):
        if seen:
            raise _Stop
        seen.append(unit)
        return real(ctx, unit)

    monkeypatch.setattr(mres, "compute_unit", stop_after_one)
    with pytest.raises(_Stop):
        mres.main(["report", "--cache", str(cache_file), "--out", str(out), "--draws", DRAWS])
    calls = []
    monkeypatch.setattr(mres, "compute_unit", lambda ctx, unit: (calls.append(unit), real(ctx, unit))[1])
    assert mres.main(["report", "--cache", str(cache_file), "--out", str(out), "--draws", "21"]) == 0
    assert len(calls) == len(mres.all_units())
