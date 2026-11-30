"""Pure analysis, value, report and CSVs for the spacing research (W5).

No database, no replay: every function reads dicts that W1-W4 built (and W7 stores). Output goes only under the
system temp folder. Names come from `labels` ({uuid: {slot: roster name or "player <k>"}}); strangers are pooled as
"others" in the death tables and opponents read "the enemy <agent>". Rules: the build folder's PLAN.md (D3, D5, D9,
R6, R7, R9, R12, R14).

Row keys this module reads (W7 supplies them):
  deaths  W1 rows plus uuid, round, map, side, phase, link, victim_agent, killer_agent.
  spread  W2 rows plus match_id, round, won (the team's round result).
  spacing {"uuid": ..., "pairs": {(a, b) or "a-b": [path metres]}} per round.
  moves   W3/W4 rows plus uuid, round, map, side, dwell, slot, agent, link, trigger {L: {...}}, the timing keys
          (flat or under "timing"), state_depart, state_later and, for the value, match_id, team, clock_offset,
          t_plant and winner (the winning side or team).
  samples W3 `value_samples` rows plus match_id, clock_offset and winner.
"""

from __future__ import annotations

import csv
from collections import Counter, defaultdict
from pathlib import Path
import re
from statistics import median
import sys

WEBAPP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WEBAPP_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.services import stats_math, util_model  # noqa: E402
from clutch_stats import _output  # noqa: E402

WINDOWS_S = (1.5, 3.0, 5.0, 10.0)
LOOKBACKS_S = (5.0, 10.0)
CLASSES = ("traded", "tradeable_not_traded", "untradeable")
ALL_CLASSES = CLASSES + ("na",)
BOOTSTRAP_DRAWS = 1000
VALUE_DWELL_S = 5.0
FUTURE_S = 15.0
TEAM_MERGE_S = 5.0
BUCKET_S = 10.0
MIN_TEAM_MOVES = 10
SHRINK_K = 20
OTHERS = "others"
SIGHT_NOTE = ("The sight lines here use the map's walls and smokes only: box stances (heights) and doors (map "
              "features) are worker assets the public site does not serve, so a peek over a box or through a "
              "door may be labelled from the 2D line.")
_STRANGER = re.compile(r"^player \d+$")


# --- small helpers ---------------------------------------------------------------------------------------------

def _wk(table, key):
    """`table[key]` for a float key that a JSON round-trip may have turned into a string."""
    if not table:
        return None
    for k in (key, str(float(key)), f"{key:g}"):
        if k in table:
            return table[k]
    return None


def _name(labels, uuid, slot):
    label = ((labels or {}).get(uuid) or {}).get(slot)
    if label is None and slot is not None:
        label = ((labels or {}).get(uuid) or {}).get(str(slot))
    return label


def _who(labels, uuid, slot):
    """A roster name, or "others" for a stranger or an unknown slot."""
    label = _name(labels, uuid, slot)
    return OTHERS if label is None or _STRANGER.match(label) else label


def _label(labels, uuid, slot, fallback=None):
    label = _name(labels, uuid, slot)
    return label if label is not None else (fallback or "")


def _enemy(agent):
    return f"the enemy {agent}" if agent else "the enemy"


def _wl(w):
    return str(float(w))


def _pair_key(slots):
    if isinstance(slots, str):
        a, _, b = slots.partition("-")
        return int(a), int(b)
    return tuple(slots)


# --- R6: death tables -----------------------------------------------------------------------------------------

def _cell(rows, w):
    counts = Counter()
    for d in rows:
        cls = _wk(d.get("classes"), w)
        counts[cls if cls in CLASSES else "na"] += 1
    n = sum(counts.values())
    return {"n": n, "n_na": counts["na"], "n_classified": n - counts["na"],
            "counts": {c: counts[c] for c in ALL_CLASSES},
            "shares": {c: (counts[c] / n if n else None) for c in ALL_CLASSES}}


def _splits(rows):
    out = {"overall": {w: _cell(rows, w) for w in WINDOWS_S}}
    for name, key in (("by_map", "map"), ("by_side", "side"), ("by_phase", "phase")):
        groups = defaultdict(list)
        for d in rows:
            groups[d.get(key)].append(d)
        out[name] = {str(v): {w: _cell(g, w) for w in WINDOWS_S} for v, g in sorted(groups.items(), key=lambda kv: str(kv[0]))}
    out["deaths"] = len(rows)
    return out


def _reasons(mate):
    """R5: each reason is a flag, so a mate can be in a fight and facing away at once and counts under both."""
    if mate is None:
        return ["unknown"]
    found = [name for name, flag in (("in a fight", mate.get("in_fight")), ("facing away", mate.get("facing") is False))
             if flag]
    return found or ["no cause found"]


def _tradeable_by(d, w, slot):
    """Whether `slot` could have traded this death at W: its own row says so (a reachable sight cell within W and
    not disabled), whoever made the trade; or it made the trade and was in reach."""
    if slot in (_wk(d.get("could_have"), w) or []):
        return True
    for mate in d.get("mates") or ():
        if mate.get("slot") == slot:
            reach = mate.get("reach_s")
            if reach is not None and reach <= w and mate.get("disabled") is None:
                return True
            break
    return d.get("traded_by") == slot and bool(_wk(d.get("trader_in_reach"), w))


def death_tables(deaths, labels, spacing=()):
    """R6/D3/D5. {"players": {friend: splits}, "others": splits, "teammates": {label: {W: {...}}},
    "pairs": {(label, label): {...}}, "na_weapons": {weapon: n}, "coverage": {...}}."""
    deaths = list(deaths)
    by_player = defaultdict(list)
    for d in deaths:
        by_player[_who(labels, d.get("uuid"), d.get("victim"))].append(d)
    players = {name: _splits(rows) for name, rows in sorted(by_player.items()) if name != OTHERS}
    others = _splits(by_player.get(OTHERS, []))

    teammates: dict = {}
    pairs: dict = {}

    def pair(a, b):
        key = tuple(sorted((a, b)))
        return None if key == (OTHERS, OTHERS) else pairs.setdefault(key, {"blame": {w: 0 for w in WINDOWS_S},
                                                                          "n": {w: 0 for w in WINDOWS_S},
                                                                          "tradeable": {w: 0 for w in WINDOWS_S},
                                                                          "traded": {w: 0 for w in WINDOWS_S},
                                                                          "spacing": []})

    for d in deaths:
        uuid, victim = d.get("uuid"), d.get("victim")
        vlabel = _who(labels, uuid, victim)
        mates = {m["slot"]: m for m in d.get("mates") or []}
        for w in WINDOWS_S:
            cls = _wk(d.get("classes"), w)
            if cls == "tradeable_not_traded":
                for slot in _wk(d.get("could_have"), w) or []:
                    row = teammates.setdefault(_who(labels, uuid, slot), {}).setdefault(
                        w, {"count": 0, "reasons": Counter(), "left": Counter()})
                    row["count"] += 1
                    for reason in _reasons(mates.get(slot)):
                        row["reasons"][reason] += 1
                    row["left"][vlabel] += 1
            blame = _wk(d.get("pair"), w)
            if blame and cls == "untradeable":
                p = pair(_who(labels, uuid, blame[0]), _who(labels, uuid, blame[1]))
                if p is not None:
                    p["blame"][w] += 1
            if cls == "na":
                continue
            for slot in mates:
                p = pair(vlabel, _who(labels, uuid, slot))
                if p is None:
                    continue
                p["n"][w] += 1
                if _tradeable_by(d, w, slot):
                    p["tradeable"][w] += 1
                    p["traded"][w] += d.get("traded_by") == slot
    for row in spacing or ():
        for key, values in (row.get("pairs") or {}).items():
            a, b = _pair_key(key)
            p = pair(_who(labels, row.get("uuid"), a), _who(labels, row.get("uuid"), b))
            if p is not None:
                p["spacing"].extend(values)
    for p in pairs.values():
        p["median_spacing_m"] = median(p["spacing"]) if p["spacing"] else None
        p["n_samples"] = len(p["spacing"])
        p["tradeable_share"] = {w: (p["tradeable"][w] / p["n"][w] if p["n"][w] else None) for w in WINDOWS_S}
        p["trade_rate"] = {w: (p["traded"][w] / p["tradeable"][w] if p["tradeable"][w] else None) for w in WINDOWS_S}
        del p["spacing"]

    cov = Counter()
    for d in deaths:
        for c in d.get("coverage") or []:
            cov[c.split(":")[0]] += 1
    na_weapons = Counter(d.get("weapon") or "unknown" for d in deaths if d.get("na") == "util_or_spike")
    generic = Counter(d.get("weapon") or "unknown" for d in deaths if d.get("generic_weapon"))
    return {"players": players, "others": others, "teammates": teammates, "pairs": pairs,
            "na_weapons": dict(na_weapons),
            "coverage": {"deaths": len(deaths), "last_alive": sum(d.get("na") == "last_alive" for d in deaths),
                         "no_position": sum(d.get("na") == "no_position" for d in deaths),
                         **{f"generic weapon {name}": n for name, n in sorted(generic.items())},
                         **dict(cov)}}


# --- R7: team spread -------------------------------------------------------------------------------------------

def _round_means(rows, measure):
    grouped = defaultdict(list)
    for r in rows:
        if r.get(measure) is not None and r.get("won") is not None:
            grouped[(r.get("match_id"), r.get("round"), r.get("team"), r.get("side"), bool(r["won"]))].append(r[measure])
    return [{"match_id": k[0], "side": k[3], "won": k[4], "mean": sum(v) / len(v)} for k, v in grouped.items()]


def spread_compare(rows, measures=("mean_pair_m", "largest_group")):
    """R7: {side: {measure: {"won": {n, median}, "lost": {...}, "delta", "ci"}}}; round means, won minus lost,
    paired bootstrap by match."""
    out: dict = {}
    for measure in measures:
        means = _round_means(rows, measure)
        for side in sorted({m["side"] for m in means if m["side"]}):
            mine = [m for m in means if m["side"] == side]
            groups = defaultdict(list)
            for m in mine:
                groups[m["match_id"]].append(m)

            def med(won):
                def fn(sample):
                    values = [m["mean"] for g in sample for m in g if m["won"] == won]
                    return median(values) if values else None
                return fn

            won, lost = med(True)(list(groups.values())), med(False)(list(groups.values()))
            ci = stats_math.paired_bootstrap_delta(med(True), med(False), dict(groups), BOOTSTRAP_DRAWS, 0)
            out.setdefault(side, {})[measure] = {
                "won": {"n": sum(m["won"] for m in mine), "median": won},
                "lost": {"n": sum(not m["won"] for m in mine), "median": lost},
                "delta": None if won is None or lost is None else won - lost, "ci": ci}
    return out


# --- R9: move tables -------------------------------------------------------------------------------------------

def move_tables(moves, sequences):
    """R9: {"counts": [{map, side, dwell, from, to, moves, rounds}], "top_sequences": {map: {side: [(seq, n)]}},
    "per_round": [{uuid, round, map, side, slot, sequence}]}. Counts only; no judgement."""
    cells: dict = defaultdict(lambda: [0, set()])
    for m in moves or ():
        key = (m.get("map"), m.get("side"), m.get("dwell"), m.get("from"), m.get("to"))
        cells[key][0] += 1
        cells[key][1].add((m.get("uuid"), m.get("round")))
    counts = [{"map": k[0], "side": k[1], "dwell": k[2], "from": k[3], "to": k[4], "moves": v[0], "rounds": len(v[1])}
              for k, v in sorted(cells.items(), key=lambda kv: tuple(str(x) for x in kv[0]))]
    tally: dict = defaultdict(Counter)
    for s in sequences or ():
        tally[(s.get("map"), s.get("side"))][s.get("sequence")] += 1
    top: dict = {}
    for (map_name, side), counter in tally.items():
        ranked = sorted(counter.items(), key=lambda kv: (-kv[1], str(kv[0])))[:10]
        top.setdefault(map_name, {})[side] = ranked
    per_round = [{k: s.get(k) for k in ("uuid", "round", "map", "side", "slot", "sequence")} for s in sequences or ()]
    return {"counts": counts, "top_sequences": top, "per_round": per_round}


# --- R12: value of a move --------------------------------------------------------------------------------------

def _wins(side, team, winner):
    return winner is not None and (winner == side or (team is not None and winner == team))


def _p(model, side, team, state, t, t_plant, offset, winner):
    if state.get("decided"):
        return 1.0 if _wins(side, team, winner) else 0.0
    plant = None if t_plant is None else t_plant + offset
    return util_model.p_side(model, side, state["a"], state["d"], state["planted"], t + offset, plant)


def _bucket(t):
    return int(t // BUCKET_S)


def _state_key(side, state, t):
    return (side, state["a"], state["d"], bool(state["planted"]), _bucket(t))


def _baseline_index(samples, model):
    index: dict = defaultdict(list)
    for s in samples or ():
        now, later, side = s.get("now"), s.get("later"), s.get("side")
        if not side or not now or now.get("decided") or later is None:
            continue
        off, plant, t = s.get("clock_offset") or 0, s.get("t_plant"), s["t"]
        delta = (_p(model, side, s.get("team"), later, t + FUTURE_S, plant, off, s.get("winner"))
                 - _p(model, side, s.get("team"), now, t, plant, off, s.get("winner")))
        index[_state_key(side, now, t)].append((s.get("match_id"), s.get("team"), t, s.get("starts") or {}, delta))
    return index


def _team_moves(moves):
    """Merge one team's departures of one kind in one round: each group starts at its first departure and takes
    those within TEAM_MERGE_S of it."""
    raw: dict = defaultdict(list)
    for m in moves or ():
        if m.get("dwell", VALUE_DWELL_S) != VALUE_DWELL_S or not m.get("state_depart") or m.get("state_later") is None:
            continue
        mid = m.get("match_id") if m.get("match_id") is not None else m.get("uuid")
        raw[(mid, m.get("round"), m.get("team"), m.get("side"), f"{m['from']}>{m['to']}")].append(m)
    groups = []
    for key, items in raw.items():
        items = sorted(items, key=lambda m: m["depart_t"])
        start, current = None, None
        for m in items:
            if current is None or m["depart_t"] - start > TEAM_MERGE_S:
                current, start = [], m["depart_t"]
                groups.append((key, current))
            current.append(m)
    return groups


def move_value(moves, samples, model):
    """R12 (dwell 5 s only): {"rows": [{side, kind, from, to, n, player_moves, mean_delta, baseline, lift,
    ci, status}], "no_baseline": {"side kind": n}}. status is "ok" or "too few" (n < 10 team-moves)."""
    index = _baseline_index(samples, model)
    kinds: dict = defaultdict(lambda: {"diffs": [], "deltas": [], "bases": [], "players": 0, "dropped": 0, "matches": []})
    for (mid, _round, team, side, kind), items in _team_moves(moves):
        acc = kinds[(side, kind)]
        first = items[0]
        state = first["state_depart"]
        if state.get("decided"):
            acc["dropped"] += 1
            continue
        base = [d for (m2, t2, t, starts, d) in index.get(_state_key(side, state, first["depart_t"]), [])
                if m2 != mid and not any(abs(s - t) <= FUTURE_S for s in starts.get(kind, []))]
        if not base:
            acc["dropped"] += 1
            continue
        deltas = []
        for m in items:
            off, plant, win = m.get("clock_offset") or 0, m.get("t_plant"), m.get("winner")
            deltas.append(_p(model, side, team, m["state_later"], m["depart_t"] + FUTURE_S, plant, off, win)
                          - _p(model, side, team, m["state_depart"], m["depart_t"], plant, off, win))
        delta, baseline = sum(deltas) / len(deltas), sum(base) / len(base)
        acc["deltas"].append(delta)
        acc["bases"].append(baseline)
        acc["diffs"].append(delta - baseline)
        acc["matches"].append(mid)
        acc["players"] += len(items)
    rows, no_baseline = [], {}
    for (side, kind), acc in sorted(kinds.items(), key=lambda kv: tuple(str(x) for x in kv[0])):
        n = len(acc["diffs"])
        a, _, b = kind.partition(">")
        row = {"side": side, "kind": kind, "from": a, "to": b, "n": n, "player_moves": acc["players"],
               "mean_delta": None, "baseline": None, "lift": None, "ci": None,
               "status": "ok" if n >= MIN_TEAM_MOVES else "too few"}
        if acc["dropped"]:
            no_baseline[f"{side} {kind}"] = acc["dropped"]
        if n:
            row.update(mean_delta=sum(acc["deltas"]) / n, baseline=sum(acc["bases"]) / n)
        if n and row["status"] == "ok":
            shrink = n / (n + SHRINK_K)
            groups: dict = defaultdict(list)
            for mid, diff in zip(acc["matches"], acc["diffs"]):
                groups[mid].append(diff)

            def fn(sample, shrink=shrink):
                flat = [x for g in sample for x in g]
                return shrink * sum(flat) / len(flat) if flat else None

            row.update(lift=shrink * sum(acc["diffs"]) / n,
                       ci=stats_math.cluster_bootstrap_ci(fn, dict(groups), BOOTSTRAP_DRAWS, 0))
        rows.append(row)
    return {"rows": rows, "no_baseline": no_baseline}


# --- the report ------------------------------------------------------------------------------------------------

def _text(value):
    return str(value).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def _num(value, nd=3):
    return "-" if value is None or value != value else f"{value:.{nd}g}"


def _pct(value):
    return "-" if value is None else f"{100 * value:.0f}%"


def _table(lines, headers, records):
    records = list(records)
    if not records:
        lines.extend(["no rows", ""])
        return
    lines.extend(["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"])
    lines.extend("| " + " | ".join(_text(c) for c in r) + " |" for r in records)
    lines.append("")


def _class_rows(name, splits):
    rows = []
    for w in WINDOWS_S:
        c = splits["overall"][w]
        rows.append([name, "all", "", _wl(w), c["n"], *(_pct(c["shares"][k]) for k in ALL_CLASSES)])
    for split in ("by_map", "by_side", "by_phase"):
        for value, cells in splits[split].items():
            for w in WINDOWS_S:
                c = cells[w]
                rows.append([name, split[3:], value, _wl(w), c["n"], *(_pct(c["shares"][k]) for k in ALL_CLASSES)])
    return rows


def _first(move, key):
    if key in move:
        return move[key]
    return (move.get("timing") or {}).get(key)


def _trigger(move, lookback):
    return _wk(move.get("trigger"), lookback) or {}


def _by_dwell(moves):
    """[(dwell, its moves)], dwells ascending, moves without one last."""
    groups: dict = defaultdict(list)
    for m in moves:
        groups[m.get("dwell")].append(m)
    return sorted(groups.items(), key=lambda kv: (kv[0] is None, kv[0] or 0))


def _dw(dwell):
    return "-" if dwell is None else _wl(dwell)


def write_report(out, deaths=(), labels=None, spread_rows=(), moves=(), sequences=(), samples=(), model=None,
                 stayed=(), spacing=(), coverage=None):
    """Write report.md under the temp folder: coverage first, then the sight note, Part A, spread, Part B,
    triggers, timing, stayed-while-other-fell, value and the not-applicable weapons."""
    path = _output(out) / "report.md"
    tables = death_tables(deaths, labels, spacing)
    moves, lines = list(moves or ()), []
    lines += ["# Spacing report", "", "## Coverage", ""]
    cov = {**tables["coverage"], **(coverage or {})}
    unreachable = sum(r.get("unreachable_pairs") or 0 for r in spread_rows or ())
    if unreachable:
        cov["unreachable spread pairs"] = unreachable          # R7: pairs with no path either way, left out of the means
    _table(lines, ["item", "count"], sorted(cov.items()) if any(cov.values()) else [])
    lines += ["## Sight note", "", SIGHT_NOTE, ""]

    lines += ["## Part A: deaths", ""]
    head = ["player", "split", "value", "W (s)", "n", "traded", "tradeable, not traded", "untradeable", "n/a"]
    rows = [r for name, s in tables["players"].items() for r in _class_rows(name, s)]
    if tables["others"]["deaths"]:
        rows += _class_rows(OTHERS, tables["others"])
    _table(lines, head, rows)

    lines += ["### Teammates who could have traded and did not", ""]
    rows = [[name, _wl(w), c["count"], "; ".join(f"{k} {v}" for k, v in sorted(c["reasons"].items())),
             "; ".join(f"{k} {v}" for k, v in sorted(c["left"].items()))]
            for name, ws in sorted(tables["teammates"].items()) for w, c in sorted(ws.items())]
    _table(lines, ["teammate", "W (s)", "times", "reasons", "left"], rows)

    lines += ["### Friend pairs", ""]
    rows = [[f"{a} / {b}", _num(p["median_spacing_m"]), p["n_samples"], _wl(w), p["blame"][w], p["n"][w],
             _pct(p["tradeable_share"][w]), _pct(p["trade_rate"][w])]
            for (a, b), p in sorted(tables["pairs"].items()) for w in WINDOWS_S]
    _table(lines, ["pair", "median path m", "samples", "W (s)", "untradeable deaths", "deaths", "tradeable share",
                   "trade rate when tradeable"], rows)

    lines += ["## Team spread", ""]
    compare = spread_compare(spread_rows)
    rows = [[side, measure, c["won"]["n"], _num(c["won"]["median"]), c["lost"]["n"], _num(c["lost"]["median"]),
             _num(c["delta"]), f"[{_num(c['ci'][0])}, {_num(c['ci'][1])}]"]
            for side, ms in sorted(compare.items()) for measure, c in ms.items()]
    _table(lines, ["side", "measure", "won rounds", "won median", "lost rounds", "lost median", "difference",
                   "95% interval"], rows)

    lines += ["## Part B: moves", ""]
    mt = move_tables(moves, sequences)
    _table(lines, ["map", "side", "dwell (s)", "from", "to", "moves", "rounds"],
           [[c["map"], c["side"], c["dwell"], c["from"], c["to"], c["moves"], c["rounds"]] for c in mt["counts"]])
    lines += ["### Most common sequences", ""]
    _table(lines, ["map", "side", "sequence", "rounds"],
           [[m, s, seq, n] for m, sides in sorted(mt["top_sequences"].items(), key=lambda kv: str(kv[0]))
            for s, ranked in sorted(sides.items(), key=lambda kv: str(kv[0])) for seq, n in ranked])
    lines += ["### Sequences per round", ""]
    _table(lines, ["map", "side", "round", "player", "sequence"],
           [[r["map"], r["side"], r["round"], _label(labels, r["uuid"], r["slot"]), r["sequence"]]
            for r in mt["per_round"]])

    lines += ["## Triggers", ""]
    rows = []
    by_dwell = _by_dwell(moves)             # one physical move is a row at each dwell: never pool the dwells
    for lb in LOOKBACKS_S:
        for dwell, group in by_dwell:
            kinds = Counter(_trigger(m, lb).get("kind", "none") for m in group)
            for kind, n in sorted(kinds.items()):
                gaps = [m["depart_t"] - _trigger(m, lb)["t"] for m in group
                        if _trigger(m, lb).get("kind") == kind and _trigger(m, lb).get("t") is not None]
                rows.append([_wl(lb), _dw(dwell), kind, n, _num(median(gaps)) if gaps else "-"])
    _table(lines, ["lookback (s)", "dwell (s)", "trigger", "moves", "median trigger to depart (s)"], rows)

    lines += ["## Timing and plant classes", ""]
    rows = []
    for dwell, group in by_dwell:
        for cls, n in sorted(Counter(_first(m, "plant_class") for m in group).items(), key=lambda kv: str(kv[0])):
            mine = [m for m in group if _first(m, "plant_class") == cls]
            gaps = [_first(m, "depart_to_arrive") for m in mine if _first(m, "depart_to_arrive") is not None]
            fights = [_first(m, "first_fight_after_arrive_s") for m in mine
                      if _first(m, "first_fight_after_arrive_s") is not None]
            rows.append([_dw(dwell), cls, n, _num(median(gaps)) if gaps else "-", len(fights),
                         _num(median(fights)) if fights else "-"])
    _table(lines, ["dwell (s)", "plant class", "moves", "median depart to arrive (s)", "moves with a fight",
                   "median first fight (s)"], rows)

    lines += ["## Stayed while another fell", ""]
    counts: Counter = Counter()
    for row in stayed or ():
        for slot in row.get("slots") or []:
            counts[_label(labels, row.get("uuid"), slot)] += 1
    _table(lines, ["player", "rounds"], sorted(counts.items()))

    lines += ["## Value of moves", "",
              "Samples per map are small, so kinds are pooled across maps; only kinds with 10 or more team-moves "
              "show a lift.", ""]
    if model is None:
        lines += ["The win model is missing, so no value is computed (export it with clutch_review.py export-win).",
                  ""]
        value = {"rows": [], "no_baseline": {}}
    else:
        value = move_value(moves, samples, model)
        _table(lines, ["side", "from", "to", "team-moves", "player-moves", "mean change", "baseline", "lift",
                       "95% interval", "status"],
               [[r["side"], r["from"], r["to"], r["n"], r["player_moves"], _num(r["mean_delta"]),
                 _num(r["baseline"]), _num(r["lift"]),
                 "-" if r["ci"] is None else f"[{_num(r['ci'][0])}, {_num(r['ci'][1])}]", r["status"]]
                for r in value["rows"]])
        lines += ["### Dropped: no matched baseline", ""]
        _table(lines, ["side and kind", "dropped"], sorted(value["no_baseline"].items()))

    lines += ["## Not applicable weapons", ""]
    _table(lines, ["weapon", "deaths"], sorted(tables["na_weapons"].items()))
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# --- the CSVs --------------------------------------------------------------------------------------------------

def death_columns(windows=WINDOWS_S):
    return (["uuid", "round", "t", "link", "map", "side", "phase", "victim_label", "victim_agent", "killer", "weapon",
             "na", "traded", "traded_by_label", "traded_after_s", "trader_reach_s"]
            + [f"trader_in_reach_{_wl(w)}" for w in windows] + [f"class_{_wl(w)}" for w in windows]
            + ["reach_best_s", "nearest_label", "nearest_path_m"]
            + [f"disabled_in_reach_{_wl(w)}" for w in windows] + [f"could_have_{_wl(w)}" for w in windows])


def move_columns(lookbacks=LOOKBACKS_S):
    return (["uuid", "round", "link", "map", "side", "label", "agent", "dwell", "from", "to", "via", "depart_t",
             "arrive_t"]
            + [f"{p}_{_wl(lb)}" for lb in lookbacks for p in ("trigger", "trigger_t", "enemy_region")]
            + [f"trigger_to_depart_{_wl(lb)}" for lb in lookbacks]
            + ["depart_to_arrive", "arrive_vs_plant", "plant_class", "first_fight_after_arrive_s", "control"])


def write_csv(out, deaths, moves, labels=None, windows=WINDOWS_S, lookbacks=LOOKBACKS_S):
    """deaths.csv and moves.csv under the temp folder; people appear only as labels, opponents as "the enemy
    <agent>". Returns (deaths path, moves path)."""
    folder = _output(out)
    dpath, mpath = folder / "deaths.csv", folder / "moves.csv"
    with dpath.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=death_columns(windows))
        writer.writeheader()
        for d in deaths or ():
            u = d.get("uuid")
            row = {k: d.get(k) for k in ("uuid", "round", "t", "link", "map", "side", "phase", "victim_agent", "weapon",
                                          "na", "traded", "traded_after_s", "trader_reach_s", "reach_best_s",
                                          "nearest_path_m")}
            row.update(victim_label=_label(labels, u, d.get("victim"), d.get("victim_label")),
                       killer=_enemy(d.get("killer_agent")),
                       traded_by_label="" if d.get("traded_by") is None else _label(labels, u, d["traded_by"]),
                       nearest_label="" if d.get("nearest_slot") is None else _label(labels, u, d["nearest_slot"]))
            for w in windows:
                row[f"trader_in_reach_{_wl(w)}"] = _wk(d.get("trader_in_reach"), w)
                row[f"class_{_wl(w)}"] = _wk(d.get("classes"), w)
                row[f"disabled_in_reach_{_wl(w)}"] = _wk(d.get("disabled_in_reach"), w)
                row[f"could_have_{_wl(w)}"] = "; ".join(_label(labels, u, s) for s in _wk(d.get("could_have"), w) or [])
            writer.writerow(row)
    with mpath.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=move_columns(lookbacks))
        writer.writeheader()
        for m in moves or ():
            row = {k: m.get(k) for k in ("uuid", "round", "link", "map", "side", "agent", "dwell", "from", "to",
                                          "depart_t", "arrive_t")}
            row["label"] = _label(labels, m.get("uuid"), m.get("slot"), m.get("label"))
            row["via"] = " > ".join(str(v) for v in m.get("via") or [])
            for lb in lookbacks:
                trig = _trigger(m, lb)
                row[f"trigger_{_wl(lb)}"] = trig.get("kind")
                row[f"trigger_t_{_wl(lb)}"] = trig.get("t")
                row[f"enemy_region_{_wl(lb)}"] = trig.get("enemy_region")
                row[f"trigger_to_depart_{_wl(lb)}"] = (None if trig.get("t") is None
                                                       else round(m["depart_t"] - trig["t"], 6))
            for k in ("depart_to_arrive", "arrive_vs_plant", "plant_class", "first_fight_after_arrive_s"):
                row[k] = _first(m, k)
            row["control"] = any(_trigger(m, lb).get("control") for lb in lookbacks)
            writer.writerow(row)
    return dpath, mpath
