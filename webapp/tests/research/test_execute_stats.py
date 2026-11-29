"""Analysis, report and CSV of the execute-timing research (scripts/execute_stats.py): plain dicts only."""

import csv
import re
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import execute_stats as es

STRANGER_RAW = "RawStrangerName#ZZ9"


def take_row(i, *, match="m1", state="5v5", planted=True, won=True, flash=1.0, p_take=0.5, site="A", group="friends"):
    return {
        "match_id": match, "uuid": match, "round": i, "asset": "Haven", "site": site, "group": group,
        "labels": ["Toyfriend", "player 1"], "state": state, "planted": planted, "won": won,
        "p_start": 0.4 if p_take is not None else None, "p_take": p_take,
        "p_end": 0.6 if p_take is not None else None, "dp": 0.2 if p_take is not None else None,
        "flash_leads": [] if flash is None else [{"lead": flash, "pop_known": True, "blinded": False}],
        "smoke": [], "spread": {"first_to_second": 1.0, "first_to_third": None},
        "util_count": 2, "dry": False, "split": False, "split_gap": None, "payoff": 0,
        "entrants": [{"slot": 0, "t": 10.0, "via": 3}, {"slot": 1, "t": 11.0, "via": "zone"}],
        "raw_name": STRANGER_RAW,
    }


def test_expected_plant_leaves_out_own_match():
    rows = [take_row(0, match="a", planted=True), take_row(1, match="a", planted=True),
            take_row(2, match="b", planted=False), take_row(3, match="c", planted=True),
            take_row(4, match="c", planted=False, state="4v5")]
    es.expected_plant(rows)
    assert rows[0]["p_plant_state"] == pytest.approx(1 / 2)    # b False, c True (same state)
    assert rows[2]["p_plant_state"] == pytest.approx(3 / 3)    # a, a, c planted in 5v5
    assert rows[3]["p_plant_state"] == pytest.approx(2 / 3)    # a True, a True, b False
    # 4v5 exists only in match c: falls back to the pooled rate of the other matches (a, a, b)
    assert rows[4]["p_plant_state"] == pytest.approx(2 / 3)


def compare_rows(n_matches=6, per=10):
    rows = []
    for m in range(n_matches):
        for k in range(per):
            low = k < per // 2
            rows.append(take_row(k, match=f"m{m}", planted=low, won=low, flash=0.2 if low else 3.0, p_take=0.5))
    es.expected_plant(rows)
    return rows


def test_compare_low_flash_lead_plants_more():
    rows = compare_rows()
    result = es.compare(rows, "flash_lead", "friends")
    plant = result["plant"]
    assert plant["difference"] > 0                       # lower half minus upper half
    assert plant["status"] == "estimated"
    lo, hi = plant["interval"]
    assert lo <= plant["difference"] <= hi
    assert result["win"]["difference"] > 0
    assert plant["lower_n"] == 30 and plant["upper_n"] == 30


def test_compare_thin_half_has_no_interval():
    rows = compare_rows(n_matches=2, per=4)          # 8 takes: 4 per half
    rows = rows[:3] + rows[4:]                        # 7 takes, none dropped from either half's thinness
    result = es.compare(rows, "flash_lead", "friends")
    assert result["plant"]["status"] == "thin"
    assert result["plant"]["interval"] is None
    assert result["plant"]["lower_n"] + result["plant"]["upper_n"] == 7


def test_compare_all_none_measure_reports_n_zero():
    rows = compare_rows()
    for r in rows:
        r["smoke"] = []
    result = es.compare(rows, "smoke_lead", "friends")
    assert result["n"] == 0
    assert result["plant"]["interval"] is None


def test_compare_flash_half_second_split_exists():
    rows = compare_rows()
    result = es.compare(rows, "flash_within_half_s", "friends")
    assert result["n"] == 60


def test_compare_win_residual_skips_missing_p():
    rows = compare_rows()
    for r in rows:
        r["p_take"] = None
    result = es.compare(rows, "flash_lead", "friends")
    assert result["win"]["lower_n"] == 0 and result["win"]["difference"] is None


def make_out():
    return Path(tempfile.gettempdir()) / "exec_stats_out"


def fake_inputs(rows):
    coverage = {"replay_status": [{"uuid": "u1", "status": "measured"},
                                  {"uuid": "u2", "status": "skipped", "error": "no zone"},
                                  {"uuid": "u3", "status": "failed", "round": 3, "error": "bad zip file"}],
                "replays": 3}
    table = [{"asset": "Haven", "site": "A", "chokes": ["Long", "Short"], "entries": 10, "via_zone": 2}]
    return coverage, table


def test_report_wording_privacy_and_coverage(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    rows = compare_rows()
    coverage, table = fake_inputs(rows)
    out = es.write_report(tmp_path / "o", rows, [], [], coverage, table, "Model note text.")
    text = Path(out).read_text(encoding="utf-8")
    assert text.startswith("Coverage") or text.lstrip("# \n").startswith("Coverage")
    assert STRANGER_RAW not in text
    words = set(re.findall(r"[a-z]+", text.lower()))
    assert not words & set(es.BANNED)
    csv_path = es.write_csv(tmp_path / "o", rows)
    body = Path(csv_path).read_text(encoding="utf-8")
    assert STRANGER_RAW not in body
    with open(csv_path, encoding="utf-8", newline="") as f:
        assert len(list(csv.DictReader(f))) == len(rows)
    assert Path(csv_path).name == "takes.csv"


def test_report_says_no_win_model_without_p(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    rows = compare_rows()
    for r in rows:
        r["p_take"] = r["p_start"] = r["p_end"] = r["dp"] = None
    coverage, table = fake_inputs(rows)
    out = es.write_report(tmp_path / "o", rows, [], [], coverage, table, "Model note text.")
    assert "no win model" in Path(out).read_text(encoding="utf-8")


def test_banned_word_in_caller_text_is_scrubbed(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    rows = compare_rows()
    coverage, table = fake_inputs(rows)
    out = es.write_report(tmp_path / "o", rows, [], [], coverage, table, "A good note.")
    assert es.banned_words(Path(out).read_text(encoding="utf-8")) == []


def test_summaries_carry_every_measure_median_and_share(tmp_path, monkeypatch):
    rows = compare_rows()
    for r in rows:
        r["spread"] = {"first_to_second": 1.0, "first_to_third": 4.0}
        r["payoff"] = 2
        r["split_gap"] = 1.5
        r["smoke"] = [{"lead": 2.0, "faded": True}]
    s = es.summaries(rows)[0]
    assert s["spread_first_third_median"] == 4.0
    assert s["payoff_median"] == 2 and s["split_gap_median"] == 1.5
    assert s["smoke_faded_share"] == 1.0
    assert s["flash_within_half_s_share"] == 0.5     # the toy low half has lead 0.2
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    coverage, table = fake_inputs(rows)
    text = Path(es.write_report(tmp_path / "o", rows, [], [], coverage, table, "n")).read_text(encoding="utf-8")
    assert "Spread 1-3" in text and "Payoff" in text and "Split gap" in text


def test_smoke_faded_leaves_out_unknown_ends():
    assert es._smoke_faded({"smoke": [{"lead": 1.0, "faded": None}]}) is None
    assert es._smoke_faded({"smoke": [{"lead": 1.0, "faded": None}, {"lead": 1.0, "faded": False}]}) is False
    assert es._smoke_faded({"smoke": [{"lead": 1.0, "faded": None}, {"lead": 1.0, "faded": True}]}) is True
    rows = compare_rows()
    for r in rows:
        r["smoke"] = [{"lead": 2.0, "faded": None}]
    assert es.compare(rows, "smoke_faded", "friends")["n"] == 0
    assert es.summaries(rows)[0]["smoke_faded_share"] is None


def test_no_win_model_text_comes_before_entrances(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    rows = compare_rows()
    for r in rows:
        r["p_take"] = r["p_start"] = r["p_end"] = r["dp"] = None
    coverage, table = fake_inputs(rows)
    text = Path(es.write_report(tmp_path / "o", rows, [], [], coverage, table, "n")).read_text(encoding="utf-8")
    assert text.index("no win model") < text.index("## Entrances")
    assert text.index("## Coverage") < text.index("no win model")


def dp_rows():
    rows = compare_rows()
    for r in rows:
        low = r["flash_leads"][0]["lead"] < 1
        r["dp"] = 0.3 if low else 0.1
        r["kills"], r["deaths"] = (2, 1) if low else (4, 3)
    return rows


def test_compare_has_a_dp_row_with_the_same_interval():
    rows = dp_rows()
    result = es.compare(rows, "flash_lead", "friends")
    dp = result["dp"]
    assert dp["lower_mean"] == pytest.approx(0.3) and dp["upper_mean"] == pytest.approx(0.1)
    assert dp["difference"] == pytest.approx(0.2)
    assert dp["status"] == "estimated" and dp["lower_n"] == 30 and dp["upper_n"] == 30
    lo, hi = dp["interval"]
    assert lo <= dp["difference"] <= hi


def test_compare_dp_skips_rows_without_dp():
    rows = dp_rows()
    for r in rows:
        r["dp"] = None
    result = es.compare(rows, "flash_lead", "friends")
    assert result["dp"]["n"] == 0 and result["dp"]["difference"] is None
    assert es.compare([], "flash_lead", "friends")["dp"]["n"] == 0


def test_summaries_and_csv_carry_dp_kills_and_deaths(tmp_path, monkeypatch):
    rows = dp_rows()
    s = es.summaries(rows)[0]
    assert s["dp_median"] == pytest.approx(0.2) and s["dp_mean"] == pytest.approx(0.2)
    assert s["kills_median"] == 3 and s["deaths_median"] == 2
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    coverage, table = fake_inputs(rows)
    text = Path(es.write_report(tmp_path / "o", rows, [], [], coverage, table, "n")).read_text(encoding="utf-8")
    assert "dp median" in text and "dp mean" in text and "Kills median" in text and "Deaths median" in text
    assert "| dp |" in text
    with open(es.write_csv(tmp_path / "o", rows), encoding="utf-8", newline="") as f:
        first = next(csv.DictReader(f))
    assert first["kills"] and first["deaths"] and first["dp"]


def test_summaries_without_a_model_leave_dp_empty():
    rows = compare_rows()
    for r in rows:
        r["dp"] = None
    s = es.summaries(rows)[0]
    assert s["dp_median"] is None and s["dp_mean"] is None


def test_fake_line_states_the_full_rule(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    rows = compare_rows()
    coverage, table = fake_inputs(rows)
    text = Path(es.write_report(tmp_path / "o", rows, [], [], coverage, table, "n")).read_text(encoding="utf-8")
    assert "a counted attacking cast on a site with no take" in text
    assert "within 20 s by a take on another site" in text
    assert "a site with a cast and no take" not in text


def test_output_outside_temp_refused(tmp_path, monkeypatch):
    rows = compare_rows()
    coverage, table = fake_inputs(rows)
    outside = Path(tempfile.gettempdir()).resolve().parent / "not_temp_exec_stats"
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    with pytest.raises(ValueError):
        es.write_csv(outside, rows)
    with pytest.raises(ValueError):
        es.write_report(outside, rows, [], [], coverage, table, "n")
