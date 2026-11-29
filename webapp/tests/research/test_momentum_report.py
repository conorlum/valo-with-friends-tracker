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


def _eff(p, n_draws=1000):
    return {"p": p, "n_draws": n_draws}


def _fake_results(ps):
    members = [(e, m) for e in mres.PRIMARY_EVENTS for m in mres.PRIMARY_MEASURES]
    return {f"window|{e}|{mres.HOLM_K}": {"pooled": {mm: _eff(p) for (ee, mm), p in zip(members, ps) if ee == e}}
            for e in mres.PRIMARY_EVENTS}


def test_adjusted_zero_p_prints_an_upper_bound_never_a_bare_zero():
    holm = mres._holm_map(_fake_results([0.0, 0.01, 0.2, float("nan")]))
    cells = list(holm.values())
    assert cells[0] == "< 0.003"  # three finite tests: 3 x 1/1000
    assert cells[3] == "n/a"
    assert cells[1] != "0" and cells[2] != "0"
    holm4 = mres._holm_map(_fake_results([0.0, 0.01, 0.2, 0.5]))
    assert holm4[("multikill", "a")] == "< 0.004"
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
    assert mres.inside_repo(Path(shouty)) == (sys.platform == "win32")
    assert not mres.inside_repo(tmp_path / "x.md")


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


def test_export_writes_parts_and_a_loadable_cache(toy, tmp_path, monkeypatch, small_batches):
    source = FakeSource(toy, FRIEND_NAMES, {**FRIEND_NAMES, **STRANGER_NAMES})
    out = tmp_path / "cache.json.gz"
    assert _export(monkeypatch, source, out) == 0
    parts = sorted(Path(str(out) + ".parts").glob("*.json.gz"))
    assert len(parts) == 3  # 60 matches in batches of 25
    ids = source.match_ids()
    assert {p.name for p in parts} == {f"{ids[i]}.json.gz" for i in (0, 25, 50)}
    matches, names = mres.load_cache(out)
    assert [m.to_dict() for m in matches] == [m.to_dict() for m in toy]
    assert names == FRIEND_NAMES


def test_export_asks_for_friends_only(toy, tmp_path, monkeypatch, small_batches):
    source = FakeSource(toy, FRIEND_NAMES, {**FRIEND_NAMES, **STRANGER_NAMES})
    assert _export(monkeypatch, source, tmp_path / "cache.json.gz") == 0
    asked = set().union(*source.asked_names)
    assert asked and asked <= set(FRIEND_NAMES)
    assert not asked & set(STRANGER_NAMES)


def test_export_rerun_skips_written_parts(toy, tmp_path, monkeypatch, small_batches):
    out = tmp_path / "cache.json.gz"
    first = FakeSource(toy, FRIEND_NAMES, FRIEND_NAMES)
    assert _export(monkeypatch, first, out) == 0
    before = out.read_bytes()
    second = FakeSource(toy, FRIEND_NAMES, FRIEND_NAMES)
    assert _export(monkeypatch, second, out) == 0
    assert second.fetched == []
    assert out.read_bytes() == before


def test_export_refetches_a_batch_whose_ids_changed(toy, tmp_path, monkeypatch, small_batches):
    out = tmp_path / "cache.json.gz"
    assert _export(monkeypatch, FakeSource(toy[:50], FRIEND_NAMES, FRIEND_NAMES), out) == 0
    # ten more matches arrive: the last batch (first id unchanged) now holds different ids
    second = FakeSource(toy[:60], FRIEND_NAMES, FRIEND_NAMES)
    assert _export(monkeypatch, second, out) == 0
    ids = second.match_ids()
    assert second.fetched == [ids[50:60]]
    matches, _ = mres.load_cache(out)
    assert [m.match_id for m in matches] == ids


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
