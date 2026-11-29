"""Analysis, report and CSV of the execute-timing research (rules R13, R15, R16, R17): pure, no database.

A later item builds the rows from real replays. Each take row is a flat dict carrying these keys (all read here,
none written except `p_plant_state`, which `expected_plant` adds):

  match_id      cluster key of the bootstrap and of the leave-one-match-out rate (also the replay's uuid)
  uuid, round   where the take is (CSV only)
  asset         map name
  site          site letter of the take
  group         "friends" or "strangers"
  labels        display labels of the entrants, already made by `clutch_stats.labels` (roster name, else
                "player <k>"); this module never writes any other name
  state         man-advantage state at the take's start, e.g. "5v4" (`execute_measures.outcome` "state")
  planted, won  bools (`outcome`)
  p_start, p_take, p_end, dp   win chance before the util window, at the start, at the end, and the change; each None
                without a win model (`outcome`). dp is reported per group x map x site (median, mean) and as a third
                row of each measure's comparison (mean dp per half, difference, same bootstrap interval)
  kills, deaths attackers' kills and deaths over the take (`outcome`); medians in the summaries, columns in the CSV
  flash_leads   `execute_measures.flash_leads` rows: {"lead", "pop_known", "blinded"}
  smoke         `execute_measures.smoke_timing` rows: {"lead", "faded"}. faded: the smoke ended before the take did;
                a smoke lasts its table duration from landing (Viper: her last `on` end; Astra's Nebula: cut at
                seen_end); None when its end cannot be told, and such smokes are left out of the smoke_faded measure
                and share (a take with no smoke of known end has no value)
  spread        `execute_measures.spread` dict: {"first_to_second", "first_to_third"}
  util_count    number of take util casts (`execute_detect.take_util`)
  dry, split, split_gap   `execute_detect.classify`
  payoff        `execute_measures.payoff`
  entrants      `execute_detect.takes` entrants: {"slot", "t", "via"}; via is a choke id or "zone"

`coverage` follows the clutch research: a dict of aggregate counts plus `"replay_status"`, a list of records
{"uuid", "status": "measured" | "skipped" | "failed", optional "round", optional "error"} (the clutch `_record`
shape). The reason of a skip or failure is the "error" text.
`entrance_table` is a list of {"asset", "site", "chokes": [choke labels], "entries", "via_zone"}: one per map and
site, `via_zone` being the entries that crossed no named entrance.
`model_note` is one sentence about the win model (its source and version, or why there is none).

Sign convention of every difference: LOWER half minus UPPER half (lower half = at or below the median, or the
False value of a binary measure). Residuals: plant = planted - expected plant rate of the same state with the take's
own match left out; win = won - p_take. Intervals: 95%, 1000 draws, seed 0, whole matches resampled.
Wording (R17): the report holds measurements only; `write_report` scrubs banned words out of caller-given free text
(error strings, the model note) and never writes a file containing one.
"""
from __future__ import annotations

import csv
import math
import re
import sys
from collections import defaultdict
from pathlib import Path
from statistics import mean, median

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.services import stats_math  # noqa: E402
import clutch_stats  # noqa: E402

BANNED = ("should", "good", "bad", "better", "worse", "mistake")
MIN_HALF = 20
GROUPS = ("friends", "strangers")


def banned_words(text: str) -> list[str]:
    return sorted({w for w in re.findall(r"[a-z]+", text.lower()) if w in BANNED})


def _clean(text) -> str:
    """Caller-given free text with banned whole words replaced."""
    return re.sub(r"\b(" + "|".join(BANNED) + r")\b", "...", str(text), flags=re.IGNORECASE)


def _finite(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _num(v) -> str:
    return f"{v:.4g}" if _finite(v) else "-"


def _med(values):
    values = [v for v in values if v is not None]
    return median(values) if values else None


def _mean_of(values):
    values = [v for v in values if v is not None]
    return mean(values) if values else None


# ---------------------------------------------------------------- measures

def _flash_all(r):
    return _med(f["lead"] for f in r.get("flash_leads") or ())


def _flash_blinded(r):
    return _med(f["lead"] for f in r.get("flash_leads") or () if f.get("blinded"))


def _flash_near(r):
    flashes = r.get("flash_leads") or ()
    return any(abs(f["lead"]) <= 0.5 for f in flashes) if flashes else None


def _smoke_lead(r):
    return _med(s["lead"] for s in r.get("smoke") or ())


def _smoke_faded(r):
    smokes = [s["faded"] for s in r.get("smoke") or () if s.get("faded") is not None]
    return any(smokes) if smokes else None


def _measure(name, kind, source):
    return {"name": name, "kind": kind, "from": source}


MEASURES = [
    _measure("flash_lead", "number", _flash_all),
    _measure("flash_within_half_s", "bool", _flash_near),
    _measure("flash_lead_blinded", "number", _flash_blinded),
    _measure("smoke_lead", "number", _smoke_lead),
    _measure("smoke_faded", "bool", _smoke_faded),
    _measure("spread_first_second", "number", lambda r: (r.get("spread") or {}).get("first_to_second")),
    _measure("spread_first_third", "number", lambda r: (r.get("spread") or {}).get("first_to_third")),
    _measure("util_count", "number", lambda r: r.get("util_count")),
    _measure("payoff", "number", lambda r: r.get("payoff")),
    _measure("dry", "bool", lambda r: r.get("dry")),
    _measure("split", "bool", lambda r: r.get("split")),
    _measure("split_gap", "number", lambda r: r.get("split_gap")),
]
_BY_NAME = {m["name"]: m for m in MEASURES}


# ---------------------------------------------------------------- analysis

def expected_plant(rows) -> None:
    """Set `p_plant_state` on every row: the plant rate of the takes in the same `state`, leaving out the row's own
    match; a state with no take in another match falls back to the pooled rate of the other matches (None when
    there is no other match)."""
    by_match_state = defaultdict(lambda: [0, 0])      # (match, state) -> [planted, n]
    by_match = defaultdict(lambda: [0, 0])
    by_state = defaultdict(lambda: [0, 0])
    total = [0, 0]
    for r in rows:
        p = int(bool(r["planted"]))
        for bucket in (by_match_state[r["match_id"], r["state"]], by_match[r["match_id"]], by_state[r["state"]], total):
            bucket[0] += p
            bucket[1] += 1
    for r in rows:
        a, b = by_state[r["state"]], by_match_state[r["match_id"], r["state"]]
        k, n = a[0] - b[0], a[1] - b[1]
        if n == 0:
            m = by_match[r["match_id"]]
            k, n = total[0] - m[0], total[1] - m[1]
        r["p_plant_state"] = k / n if n else None


def _half_mean(upper):
    """Mean residual of one half over resampled clusters of (is_upper, residual) pairs."""
    def fn(clusters):
        values = [res for c in clusters for is_up, res in c if is_up == upper]
        return mean(values) if values else None
    return fn


def _residual_comparison(rows, high, score) -> dict:
    # each row's half and residual are computed once; the bootstrap resamples these pairs
    pairs = [(bool(high(r)), score(r)) for r in rows]
    lower = [res for up, res in pairs if not up]
    upper = [res for up, res in pairs if up]
    out = {"n": len(rows), "lower_n": len(lower), "upper_n": len(upper),
           "lower_mean": mean(lower) if lower else None,
           "upper_mean": mean(upper) if upper else None,
           "difference": None, "interval": None, "status": "no data" if not rows else "thin"}
    if lower and upper:
        out["difference"] = out["lower_mean"] - out["upper_mean"]
    if min(len(lower), len(upper)) < MIN_HALF:
        return out
    clusters = defaultdict(list)
    for r, pair in zip(rows, pairs):
        clusters[r["match_id"]].append(pair)
    ci = stats_math.paired_bootstrap_delta(_half_mean(False), _half_mean(True), dict(clusters), draws=1000, seed=0)
    if all(math.isfinite(v) for v in ci):
        out["interval"], out["status"] = ci, "estimated"
    else:
        out["status"] = "not estimable"
    return out


def compare(rows, measure, group) -> dict:
    """R13: upper vs lower half of `measure` among the group's takes (median split, ties in the lower half; a binary
    measure by value). Returns n, split, and `plant` and `win` residual comparisons (see the module docstring for
    the sign). A half under MIN_HALF takes gives interval None and status "thin"."""
    measure = _BY_NAME[measure] if isinstance(measure, str) else measure
    value = measure["from"]
    if any("p_plant_state" not in r for r in rows):
        expected_plant(rows)
    eligible = [r for r in rows if r["group"] == group and value(r) is not None]
    result = {"measure": measure["name"], "group": group, "n": len(eligible), "split": None}
    if not eligible:
        empty = _residual_comparison([], lambda r: False, lambda r: 0.0)
        return {**result, "plant": empty, "win": dict(empty), "dp": dict(empty)}
    if measure["kind"] == "bool":
        split = False
        high = lambda r: bool(value(r))
    else:
        split = median(value(r) for r in eligible)
        high = lambda r: value(r) > split
    result["split"] = split
    plant_rows = [r for r in eligible if r.get("p_plant_state") is not None]
    win_rows = [r for r in eligible if r.get("p_take") is not None]
    result["plant"] = _residual_comparison(plant_rows, high, lambda r: int(bool(r["planted"])) - r["p_plant_state"])
    result["win"] = _residual_comparison(win_rows, high, lambda r: int(bool(r["won"])) - r["p_take"])
    dp_rows = [r for r in eligible if r.get("dp") is not None]
    result["dp"] = _residual_comparison(dp_rows, high, lambda r: r["dp"])
    return result


def _rate(rows, key):
    return mean(int(bool(r[key])) for r in rows) if rows else None


def _share(values):
    values = [v for v in values if v is not None]
    return mean(int(bool(v)) for v in values) if values else None


def summaries(rows) -> list[dict]:
    """R13: per group x map x site: n, medians (flash lead all and blinded-only, smoke lead, spread, util count),
    plant and win rates, dry and split shares."""
    cells = defaultdict(list)
    for r in rows:
        cells[r["group"], r["asset"], r["site"]].append(r)
    out = []
    for (group, asset, site), cell in sorted(cells.items()):
        out.append({"group": group, "asset": asset, "site": site, "n": len(cell),
                    "flash_lead_median": _med(_flash_all(r) for r in cell),
                    "flash_lead_blinded_median": _med(_flash_blinded(r) for r in cell),
                    "smoke_lead_median": _med(_smoke_lead(r) for r in cell),
                    "spread_first_second_median": _med((r.get("spread") or {}).get("first_to_second") for r in cell),
                    "spread_first_third_median": _med((r.get("spread") or {}).get("first_to_third") for r in cell),
                    "util_count_median": _med(r.get("util_count") for r in cell),
                    "payoff_median": _med(r.get("payoff") for r in cell),
                    "dp_median": _med(r.get("dp") for r in cell),
                    "dp_mean": _mean_of(r.get("dp") for r in cell),
                    "kills_median": _med(r.get("kills") for r in cell),
                    "deaths_median": _med(r.get("deaths") for r in cell),
                    "split_gap_median": _med(r.get("split_gap") for r in cell),
                    "smoke_faded_share": _share(_smoke_faded(r) for r in cell),
                    "flash_within_half_s_share": _share(_flash_near(r) for r in cell),
                    "plant_rate": _rate(cell, "planted"), "win_rate": _rate(cell, "won"),
                    "dry_share": _rate(cell, "dry"), "split_share": _rate(cell, "split")})
    return out


# ---------------------------------------------------------------- output

def _text(v) -> str:
    return _clean(v).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def _table(lines, headers, records):
    lines.extend(["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"])
    lines.extend("| " + " | ".join(_text(c) for c in rec) + " |" for rec in records)
    lines.append("")


def _ci(c):
    return f"[{_num(c['interval'][0])}, {_num(c['interval'][1])}]" if c["interval"] else c["status"]


def _coverage_lines(coverage) -> list[str]:
    lines = []
    for key, value in sorted((k, v) for k, v in coverage.items() if k != "replay_status"):
        if isinstance(value, dict):
            lines.extend(f"- {_text(key)} / {_text(k)}: {_num(v)}" for k, v in sorted(value.items()) if _finite(v))
        elif _finite(value):
            lines.append(f"- {_text(key)}: {_num(value)}")
    records = coverage.get("replay_status") or []
    counts = defaultdict(int)
    reasons = defaultdict(int)
    for rec in records:
        counts[rec["status"]] += 1
        if rec.get("error"):
            reasons[rec["status"], str(rec["error"])] += 1
    lines.extend(f"- records {status}: {n}" for status, n in sorted(counts.items()))
    lines.extend(f"- {status}, {_text(reason)}: {n}" for (status, reason), n in sorted(reasons.items()))
    return lines


def write_report(out, rows, fakes, misses, coverage, entrance_table, model_note):
    """Write report.md: coverage first, entrances, model note, summaries, then every measure's comparison."""
    path = clutch_stats._output(out) / "report.md"
    have_p = any(r.get("p_take") is not None for r in rows)
    lines = ["## Coverage", "", *_coverage_lines(coverage), "",
             f"Takes measured: {len(rows)}. Fake sites (a counted attacking cast on a site with no take, followed "
             f"within 20 s by a take on another site): {len(fakes)}. "
             f"Rounds planted on a site with no take: {len(misses)}.", "", "## Win model", "", _text(model_note), ""]
    if not have_p:
        lines.extend(["There is no win model for these rows: win residuals are empty.", ""])
    lines.extend(["## Entrances", ""])
    _table(lines, ["Map", "Site", "Entrance chokes", "Entries", "Via zone", "Via-zone share"],
           [(e["asset"], e["site"], ", ".join(map(str, e["chokes"])), e["entries"], e["via_zone"],
             _num(e["via_zone"] / e["entries"]) if e["entries"] else "-") for e in entrance_table])
    lines.extend(["## Summaries", ""])
    _table(lines, ["Group", "Map", "Site", "n", "Flash lead", "Flash lead (blinded)", "Flash within 0.5 s share",
                   "Smoke lead", "Smoke faded share", "Spread 1-2", "Spread 1-3", "Util count", "Payoff",
                   "Split gap", "Kills median", "Deaths median", "dp median", "dp mean", "Plant rate", "Win rate",
                   "Dry share", "Split share"],
           [(s["group"], s["asset"], s["site"], s["n"], _num(s["flash_lead_median"]),
             _num(s["flash_lead_blinded_median"]), _num(s["flash_within_half_s_share"]),
             _num(s["smoke_lead_median"]), _num(s["smoke_faded_share"]),
             _num(s["spread_first_second_median"]), _num(s["spread_first_third_median"]),
             _num(s["util_count_median"]), _num(s["payoff_median"]), _num(s["split_gap_median"]),
             _num(s["kills_median"]), _num(s["deaths_median"]), _num(s["dp_median"]), _num(s["dp_mean"]),
             _num(s["plant_rate"]), _num(s["win_rate"]), _num(s["dry_share"]), _num(s["split_share"]))
            for s in summaries(rows)])
    lines.extend(["## Measures", "",
                  "Difference = lower half minus upper half of the measure (median split, ties in the lower half; "
                  "a binary measure by value). Plant residual = planted minus the plant rate of takes in the same "
                  f"man-advantage state in other matches; win residual = won minus p_take; dp = the stored win "
                  f"model's win-chance change over the take (rows without it are left out; its means are of dp "
                  f"itself, not a residual). 95% intervals resample "
                  f"whole matches (1000 draws, seed 0). A half under {MIN_HALF} takes shows n and no interval.", ""])
    for m in MEASURES:
        for group in GROUPS:
            c = compare(rows, m, group)
            lines.extend([f"### {m['name']} / {group}", "", f"n {c['n']}, split {_num(c['split'])}", ""])
            _table(lines, ["Outcome", "n", "Lower n", "Upper n", "Lower mean", "Upper mean", "Difference",
                           "95% interval"],
                   [(k, c[k]["n"], c[k]["lower_n"], c[k]["upper_n"], _num(c[k]["lower_mean"]),
                     _num(c[k]["upper_mean"]), _num(c[k]["difference"]), _ci(c[k]))
                    for k in ("plant", "win", "dp")])
    text = "\n".join(lines)
    found = banned_words(text)
    if found:
        raise ValueError(f"report text contains banned words: {found}")
    path.write_text(text, encoding="utf-8")
    return path


CSV_FIELDS = ["match_id", "uuid", "round", "asset", "site", "group", "labels", "state", "planted", "won",
              "p_start", "p_take", "p_end", "dp", "kills", "deaths", "n_entrants", "via_zone_entrants", "p_plant_state"]


def write_csv(out, rows):
    """takes.csv, one row per take: explicit scalars only (never a raw row), then each measure."""
    path = clutch_stats._output(out) / "takes.csv"
    columns = CSV_FIELDS + [m["name"] for m in MEASURES]
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for r in rows:
            data = {k: r.get(k) for k in CSV_FIELDS}
            data["labels"] = ";".join(map(str, r.get("labels") or ()))
            data["n_entrants"] = len(r.get("entrants") or ())
            data["via_zone_entrants"] = sum(e["via"] == "zone" for e in r.get("entrants") or ())
            data.update({m["name"]: m["from"](r) for m in MEASURES})
            writer.writerow(data)
    return path
