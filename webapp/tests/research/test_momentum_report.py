"""Offline contracts for the momentum research report and CLI (no database).

A toy cache of simulated matches goes through `momentum_research report`; the tests read the markdown it writes.
"""

import gzip
import json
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
    assert mres.inside_repo(Path(shouty)) == (sys.platform == "win32")
    assert not mres.inside_repo(tmp_path / "x.md")


def test_export_out_inside_the_repo_exits_2():
    inside = REPO / "webapp" / "momentum_export_test_must_not_exist.json.gz"
    assert mres.main(["export", "--out", str(inside)]) == 2
    assert not inside.exists()


def test_export_read_is_left_for_the_next_item(tmp_path):
    with pytest.raises(NotImplementedError):
        mres.read_matches_from_database()
    assert mres.main(["export", "--out", str(tmp_path / "cache.json.gz")]) != 0
    assert not (tmp_path / "cache.json.gz").exists()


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
