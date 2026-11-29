"""Momentum research: the report and the cache it reads.

    momentum_research.py export --out <cache.json.gz>
    momentum_research.py report --cache <cache.json.gz> --out <report.md> [--draws N]

`export` reads the match data from the database into a cache in batches of `BATCH_SIZE` matches (`DatabaseSource`; each batch is
a part file in `<out>.parts`, joined into `<out>` by streaming; SELECTs only). `report` loads the cache, runs the pre-declared analysis (momentum_rows,
momentum_stats; spec docs/superpowers/specs/2026-11-26-momentum-research-design.md) and writes one markdown file.

The cache is gzipped JSON `{"matches": [MatchData.to_dict(), ...], "friend_names": {player id: name}}`
(`write_cache` / `load_cache`).

Privacy (R7): `--cache`, `--out` and `--partial` paths inside this checkout are refused (exit 2). The report names
friends only, by the cache's friend names; strangers are used to fit but appear in no line, and no match id is
printed.

Work is split in units, one per (condition, K) (one per condition for the match-level ones); each unit's result is
saved to `<out>.partial.json` as soon as it is done, and a re-run skips units already there (the partial file is
ignored when the draws, seed, cache or CODE_VERSION differ). The final markdown is rendered from the stored
results alone, so a resumed run is byte-identical to a clean one. Delete the partial file to force a recompute.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import momentum_rows as mr  # noqa: E402
import momentum_stats as ms  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_SEED = 20261126
CODE_VERSION = 4  # 2: D9 sensitivity rows in the stored window results; 3: D10 per-friend floor, no stranger-only levels; 4: events, kills lead and previous economy from rounds the replay engine rejects, unknown events leave their windows out
DEFAULT_DRAWS = 1000

PRIMARY_EVENTS = ("multikill", "first_kill")
VARIANT_EVENTS = ("multikill_3k", "multikill_quick")
KS = (1, 2, 3)
AFTER_ROUND_K = 2
ENTERING_K = 1
PRIMARY_MEASURES = ("a", "b")
SECONDARY_MEASURES = ("kills", "first_blood")
HOLM_K = 2
FIXED_REFERENCE = {"session": 1, "time_of_day": "18-24", "first_half": "drew"}
SECOND_HALF_FROM = 13

MEASURE_LABEL = {"a": "a: duel win rate vs state", "b": "b: combined score",
                 "kills": "kills per round", "first_blood": "first-blood rate"}
MEASURE_UNIT = {"a": "pp", "b": "SD", "kills": "kills", "first_blood": "pp"}


# ------------------------------------------------------------------------------------------------ paths

def inside_repo(path) -> bool:
    """True if `path` is this checkout or under it (case-insensitive on Windows)."""
    p = os.path.normcase(os.path.realpath(str(path)))
    root = os.path.normcase(os.path.realpath(str(REPO_ROOT)))
    return p == root or p.startswith(root + os.sep)


# ------------------------------------------------------------------------------------------------ cache

def write_cache(path, matches, friend_names) -> None:
    """Gzipped JSON of the matches and the friends' names by player id."""
    payload = {"matches": [m.to_dict() for m in matches],
               "friend_names": {str(pid): name for pid, name in friend_names.items()}}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
        gz.write(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    os.replace(tmp, path)


def load_cache(path):
    """(matches, {friend player id: name}); names of players no match flags as a friend are dropped."""
    with gzip.open(path, "rt", encoding="utf-8") as f:
        raw = json.load(f)
    raw_matches = raw["matches"]
    matches = []
    for i in range(len(raw_matches)):  # drop each raw dict as its object is built: lowers the peak
        matches.append(mr.MatchData.from_dict(raw_matches[i]))
        raw_matches[i] = None
    friends = {pid for m in matches for pid, flag in m.is_friend.items() if flag}
    names = {int(k): v for k, v in raw["friend_names"].items() if int(k) in friends}
    return matches, names


BATCH_SIZE = 200


class DatabaseSource:
    """The database read for `export`: SELECTs only, on app.db's engine (DATABASE_URL from the wrapper).

    All database imports live in these methods, so `report` and the tests stay database-free."""

    def __init__(self):
        from app.db import engine
        self._engine = engine

    def _rows(self, sql: str, **params):
        from sqlalchemy import text
        with self._engine.connect() as conn:
            return conn.execute(text(sql), params).all()

    def friend_ids(self) -> set:
        """Every player on either side of a friendships row."""
        out: set = set()
        for owner, friend in self._rows("SELECT owner_player_id, friend_player_id FROM friendships"):
            out.update((owner, friend))
        return out

    def match_ids(self) -> list:
        return [r[0] for r in self._rows("SELECT id FROM matches ORDER BY id")]

    def names(self, player_ids) -> dict:
        """display_name of the given players (friends only: the caller passes no one else)."""
        ids = sorted(player_ids)
        if not ids:
            return {}
        return {r[0]: r[1] for r in self._rows("SELECT id, display_name FROM players WHERE id = ANY(:ids)", ids=ids)}

    def fetch(self, ids, friend_ids) -> list:
        """MatchData for the matches `ids`: one query per table."""
        ids = list(ids)
        matches = {}
        for r in self._rows("SELECT id, map_name, played_at, team1_rounds_won, team2_rounds_won FROM matches "
                            "WHERE id = ANY(:ids) ORDER BY id", ids=ids):
            matches[r[0]] = mr.MatchData(match_id=r[0], map_name=r[1], played_at=r[2], team1_rounds_won=r[3],
                                         team2_rounds_won=r[4], team1_mps=[], team2_mps=[], player_id={}, agent={},
                                         is_friend={})
        for mp_id, match_id, player_id, agent, team in self._rows(
                "SELECT id, match_id, player_id, agent, team::text FROM match_players WHERE match_id = ANY(:ids) "
                "ORDER BY id", ids=ids):
            m = matches[match_id]
            (m.team1_mps if team == "TEAM_1" else m.team2_mps).append(mp_id)
            m.player_id[mp_id] = player_id
            m.agent[mp_id] = agent
            m.is_friend[player_id] = player_id in friend_ids
        rounds = {}
        for r in self._rows("SELECT id, match_id, round_number, outcome, planted, plant_time, exploded, defused, "
                            "defuse_time FROM rounds WHERE match_id = ANY(:ids) ORDER BY match_id, round_number, id",
                            ids=ids):
            rd = mr.RoundData(round_id=r[0], round_number=r[2], outcome=r[3], planted=bool(r[4]), plant_time=r[5],
                              exploded=bool(r[6]), defused=bool(r[7]), defuse_time=r[8])
            rounds[r[0]] = rd
            matches[r[1]].rounds.append(rd)
        for rid, mp, k, d, a, loadout, remaining in self._rows(
                "SELECT s.round_id, s.match_player_id, s.kills, s.deaths, s.assists, s.loadout, s.remaining "
                "FROM round_player_stats s JOIN rounds r ON r.id = s.round_id WHERE r.match_id = ANY(:ids)",
                ids=ids):
            rounds[rid].stats[mp] = (k, d, a, loadout, remaining)
        for eid, rid, killer, victim, t in self._rows(
                "SELECT e.id, e.round_id, e.killer_match_player_id, e.death_match_player_id, e.event_time_seconds "
                "FROM kill_events e JOIN rounds r ON r.id = e.round_id WHERE r.match_id = ANY(:ids) "
                "ORDER BY e.round_id, e.event_time_seconds, e.id", ids=ids):
            rounds[rid].kill_events.append((eid, killer, victim, t))
        for rid, mp, impact, death_impact in self._rows(
                "SELECT i.round_id, i.match_player_id, i.impact, i.death_impact "
                "FROM impact_scores i JOIN rounds r ON r.id = i.round_id WHERE r.match_id = ANY(:ids)", ids=ids):
            rounds[rid].impact[mp] = (impact, death_impact)
        return [matches[i] for i in sorted(matches)]


def open_source():
    return DatabaseSource()


def _part_path(parts_dir: Path, first_id) -> Path:
    return parts_dir / f"{first_id}.json.gz"


def _read_part(path: Path):
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, EOFError):
        return None


def _write_part(path: Path, ids, matches) -> None:
    """Atomic: a part that exists is always whole."""
    tmp = path.with_name(path.name + ".tmp")
    payload = {"ids": list(ids), "matches": [m.to_dict() for m in matches]}
    with open(tmp, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
        gz.write(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    os.replace(tmp, path)


def _join_parts(out: Path, part_paths: list, friend_names: dict) -> None:
    """Stream the parts into `out` through one gzip stream, holding one batch at a time."""
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    with open(tmp, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
        gz.write(b'{"matches":[')
        first = True
        for path in part_paths:
            part = _read_part(path)
            for d in part["matches"]:
                gz.write(((b"" if first else b",") + json.dumps(d, separators=(",", ":")).encode("utf-8")))
                first = False
            del part
        names = {str(pid): name for pid, name in friend_names.items()}
        gz.write(b'],"friend_names":' + json.dumps(names, separators=(",", ":")).encode("utf-8") + b"}")
    os.replace(tmp, out)


# ------------------------------------------------------------------------------------------------ units

def all_units() -> list:
    """Every unit of work, in report order: (kind, name, K); K is 0 for the match-level conditions."""
    units = [("window", e, k) for e in PRIMARY_EVENTS + VARIANT_EVENTS for k in KS]
    units += [("window", e, AFTER_ROUND_K) for e in mr.AFTER_ROUND_NAMES]
    units += [("entering", n, ENTERING_K) for n in mr.ENTERING_NAMES]
    units += [("match", n, 0) for n in mr.MATCH_LEVEL_NAMES]
    return units


def unit_key(unit) -> str:
    return "|".join(str(x) for x in unit)


class Context:
    """Everything the units share: rows, events, the cross-fit measures."""

    def __init__(self, matches, draws: int):
        self.matches = matches
        self.draws = draws
        self.rows = []
        self.exclusions: Counter = Counter()
        self.events: dict = {n: set() for n in mr.EVENT_NAMES + mr.AFTER_ROUND_NAMES}
        self.entering: dict = {n: {} for n in mr.ENTERING_NAMES}
        self.entering_placebo: dict = {"full_buy_after_save": {}}
        # player-rounds where it cannot be known whether the event happened (their windows are left out)
        self.unknown: dict = {n: set() for n in mr.EVENT_NAMES + mr.AFTER_ROUND_NAMES}
        for m in matches:
            rows, excl = mr.build_player_rounds(m)
            self.rows += rows
            self.exclusions.update(excl)
            for name, found in mr.unknown_events(m).items():
                self.unknown[name] |= found
            for name, found in mr.events(rows, m).items():
                self.events[name] |= found
            for name, found in mr.after_round_events(rows, m).items():
                self.events[name] |= found
            for name, found in mr.entering_states(rows, m).items():
                self.entering[name].update(found)
            self.entering_placebo["full_buy_after_save"].update(
                mr.entering_placebo(rows, m)["full_buy_after_save"])
        self.by_mp = mr.group_by_match_player(self.rows)
        prep = ms.Prepared(self.rows)
        self.measures = {
            "a": ms.measure_a(prep), "b": ms.measure_b(prep), "kills": ms.kills_measure(),
            "first_blood": ms.first_blood_measure(self.events["first_kill"]),
        }
        self.friend_ids = sorted({pid for m in matches for pid, f in m.is_friend.items() if f})
        self.n_friend_rows = sum(1 for r in self.rows if r.is_friend)
        self._levels = None

    def levels(self) -> dict:
        """{condition: {(player id, match id): level}} for every friend and every other player seen in at least
        two matches (a player seen once adds nothing to a within-player fit)."""
        if self._levels is None:
            friends = set(self.friend_ids)
            by_player: dict = defaultdict(list)
            for m in self.matches:
                for pid in set(m.player_id.values()):
                    by_player[pid].append(m)
            out = {n: {} for n in mr.MATCH_LEVEL_NAMES}
            for pid, ms_of in by_player.items():
                if pid not in friends and len(ms_of) < 2:
                    continue
                for name, per_match in mr.match_conditions(ms_of, pid).items():
                    for mid, level in per_match.items():
                        if level is not None:
                            out[name][(pid, mid)] = level
            self._levels = out
        return self._levels


# ------------------------------------------------------------------------------------------------ one unit

def _nan() -> float:
    return float("nan")


def _empty(counts=None) -> dict:
    base = ms.summarise(_nan(), [])
    base.update(counts or {"n_events": 0, "n_window": 0, "n_comparison": 0, "n_duels": 0, "n_matches": 0})
    return base


def _counts(point: dict) -> dict:
    return {k: point[k] for k in ("n_events", "n_window", "n_comparison", "n_duels", "n_matches")}


def sensitivity_key(name: str, k: int, measure: str) -> str:
    """Seed key of a D9 sensitivity row: its own, so no other row's draws are reused."""
    return f"{name}|{k}|{measure}|friend|no_score_diff"


def _effect(ctx: Context, window: dict, comparison: dict, measure: str, key: str, events,
            drop_controls: tuple = ()) -> dict:
    stats = ms.match_stats(window, comparison, ctx.measures[measure], "friend", True, events=events,
                           drop_controls=drop_controls)
    point = ms.within_effect(stats)["friend"]
    if not math.isfinite(point["coef"]):
        return _empty(_counts(point))
    draws = ms.bootstrap(stats, ctx.draws, ms.seed_for(BASE_SEED, key))
    return {**ms.summarise(point["coef"], draws), **_counts(point)}


def _per_friend(ctx: Context, window: dict, comparison: dict, measure: str, key: str, events, pooled) -> dict:
    if not math.isfinite(pooled):
        return {}
    stats = ms.match_stats(window, comparison, ctx.measures[measure], "per_friend", True, events=events)
    return ms.per_friend_effects(stats, pooled, ctx.draws, ms.seed_for(BASE_SEED, key))


def _split_entering(ctx: Context, state: dict):
    """{(mp, round): bool} -> (window rows, comparison rows, outcome keys), each by match_player."""
    window: dict = defaultdict(list)
    comparison: dict = defaultdict(list)
    outcome = set()
    for (mp, n), flag in sorted(state.items()):
        row = ctx.by_mp[mp][n]
        if flag:
            window[mp].append(row)
            outcome.add((mp, n))
        else:
            comparison[mp].append(row)
    return dict(window), dict(comparison), outcome


def _dropped(window: dict, comparison: dict) -> dict:
    out: Counter = Counter()
    for mp in window:
        if not comparison.get(mp):
            out["no_comparison"] += 1
    for mp in comparison:
        if mp not in window:
            out["no_window"] += 1
    return dict(out)


def _compute_window(ctx: Context, unit) -> dict:
    _kind, name, k = unit
    events = ctx.events[name]
    found = mr.windows(events, ctx.by_mp, k, unknown=ctx.unknown[name])
    window, comparison = found
    res = {"kind": "window", "name": name, "K": k, "pooled": {}, "placebo": {}, "placebo_label": None,
           "friends": {}, "dropped": dict(found.dropped), "sensitivity": {}}
    for m in PRIMARY_MEASURES + SECONDARY_MEASURES:
        reason = ms.na_reason(name, m)
        if reason:
            res["pooled"][m] = {"na": reason}
            continue
        res["pooled"][m] = _effect(ctx, window, comparison, m, f"{name}|{k}|{m}|friend", events)
    placebo_w, placebo_c = mr.windows(events, ctx.by_mp, k, placebo=True, unknown=ctx.unknown[name])
    placebo_w, placebo_c = ms.drop_overlap(placebo_w, placebo_c)
    for m in PRIMARY_MEASURES:
        res["placebo"][m] = _effect(ctx, placebo_w, placebo_c, m, f"{name}|{k}|{m}|placebo", events)
        if name in PRIMARY_EVENTS:
            res["sensitivity"][m] = _effect(ctx, window, comparison, m, sensitivity_key(name, k, m), events,
                                            drop_controls=("score_diff",))
            res["friends"][m] = _per_friend(ctx, window, comparison, m, f"{name}|{k}|{m}|per_friend", events,
                                            res["pooled"][m]["est"])
    return res


def _compute_entering(ctx: Context, unit) -> dict:
    _kind, name, k = unit
    window, comparison, outcome = _split_entering(ctx, ctx.entering[name])
    res = {"kind": "entering", "name": name, "K": k, "pooled": {}, "placebo": {}, "placebo_label": None,
           "friends": {}, "dropped": _dropped(window, comparison)}
    for m in PRIMARY_MEASURES + SECONDARY_MEASURES:
        res["pooled"][m] = _effect(ctx, window, comparison, m, f"{name}|{k}|{m}|friend", outcome)
    if name in ctx.entering_placebo:
        pw, pc, pout = _split_entering(ctx, ctx.entering_placebo[name])
        pw, pc = ms.drop_overlap(pw, pc)
        for m in PRIMARY_MEASURES:
            res["placebo"][m] = _effect(ctx, pw, pc, m, f"{name}|{k}|{m}|placebo", pout)
    else:
        res["placebo_label"] = mr.NO_PLACEBO[name]
    return res


def _level_json(name: str, level) -> dict:
    if isinstance(level, tuple):
        return {"text": "", "squad": [int(x) for x in level]}
    if name == "session" and level == mr.SESSION_CAP:
        return {"text": f"{level}+", "squad": None}
    return {"text": str(level), "squad": None}


def _reference(name: str, match_rows, level_of):
    if name in FIXED_REFERENCE:
        return FIXED_REFERENCE[name]
    count = Counter(level_of[(r[1], r[0])] for r in match_rows if r[2] and (r[1], r[0]) in level_of)
    if not count:
        return None
    return sorted(count.items(), key=lambda kv: (-kv[1], str(kv[0])))[0][0]


def _compute_match(ctx: Context, unit) -> dict:
    _kind, name, _k = unit
    level_of = ctx.levels()[name]
    source = ctx.rows
    if name == "first_half":
        source = [r for r in ctx.rows if r.round_number >= SECOND_HALF_FROM]
    per_measure = {m: ms.match_outcomes(source, ctx.measures[m]) for m in PRIMARY_MEASURES + SECONDARY_MEASURES}
    reference = _reference(name, per_measure["a"], level_of)
    counts = ms.match_level_counts(per_measure["a"], level_of, reference)
    found: dict = {}
    for m, match_rows in per_measure.items():
        point = ms.match_level_effect(match_rows, level_of, reference)
        boot = ms.match_level_bootstrap(match_rows, level_of, reference, ctx.draws,
                                        ms.seed_for(BASE_SEED, f"{name}|0|{m}|friend"))
        for j, (level, est) in enumerate(point.items()):
            eff = ms.summarise(est, boot[:, j]) if math.isfinite(est) else ms.summarise(_nan(), [])
            found.setdefault(level, {})[m] = eff
    levels = []
    for level in sorted(found, key=str):
        c = counts.get(level, {"n_matches": 0, "n_players": 0})
        if c["n_matches"] == 0:  # a level only strangers hold: not stored, not printed, not in the BH family
            continue
        levels.append({"level": _level_json(name, level), "n_matches": c["n_matches"],
                       "n_players": c["n_players"],
                       "pooled": {m: found[level].get(m, _empty()) for m in per_measure}})
    return {"kind": "match", "name": name, "K": 0, "reference": _level_json(name, reference),
            "levels": levels, "dropped": {}}


def compute_unit(ctx: Context, unit) -> dict:
    """The stored result of one unit (plain data)."""
    kind = unit[0]
    if kind == "window":
        return _compute_window(ctx, unit)
    if kind == "entering":
        return _compute_entering(ctx, unit)
    return _compute_match(ctx, unit)


def _plain(o):
    if hasattr(o, "item"):
        return o.item()
    if isinstance(o, (set, tuple)):
        return list(o)
    raise TypeError(f"not serialisable: {type(o)}")


def _roundtrip(res: dict) -> dict:
    return json.loads(json.dumps(res, default=_plain))


# ------------------------------------------------------------------------------------------------ the partial file

def _cache_digest(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _load_partial(path: Path, header: dict) -> dict:
    if not path.exists():
        return {}
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if {k: stored.get(k) for k in header} != header:
        print("partial file is from another run (draws, seed, cache or code differ): ignored", file=sys.stderr)
        return {}
    return stored.get("units", {})


def _save_partial(path: Path, header: dict, units: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({**header, "units": units}, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


# ------------------------------------------------------------------------------------------------ rendering

def _num(x, spec: str = "+.2f") -> str:
    if x is None or (isinstance(x, float) and not math.isfinite(x)):
        return "n/a"
    return format(x, spec)


def _effect_cell(e, m: str) -> str:
    if e is None:
        return "n/a"
    if "na" in e:
        return e["na"]
    if not math.isfinite(e["est"]):
        return "n/a"
    return f"{_num(e['est'])} {MEASURE_UNIT[m]}"


def _ci_cell(e) -> str:
    if e is None or "na" in e or not math.isfinite(e.get("lo", _nan())):
        return "n/a"
    return f"[{_num(e['lo'])}, {_num(e['hi'])}]"


def _p_cell(e) -> str:
    if e is None or "na" in e:
        return "n/a"
    return e["p_label"]


def _shrunk_cell(f: dict, m: str) -> str:
    s = f.get("shrunk")
    if s is None or not math.isfinite(s):
        return "n/a"
    return f"{_num(s)} {MEASURE_UNIT[m]}"


def _n_cells(e) -> list:
    if e is None or "n_events" not in e:
        return ["–"] * 5
    return [str(e[k]) for k in ("n_events", "n_window", "n_comparison", "n_duels", "n_matches")]


def _name_of(names: dict, pid) -> str:
    return names.get(int(pid), f"friend #{pid}")


def _level_text(lv: dict, names: dict) -> str:
    if lv is None:
        return "(none)"
    if lv["squad"] is not None:
        return " + ".join(_name_of(names, p) for p in lv["squad"]) or "(no friends)"
    return lv["text"]


def _table(header: list, rows: list) -> list:
    out = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return out


N_HEAD = ["n events", "window rounds", "comparison rounds", "duels", "matches"]


def _tag(res: dict) -> str:
    return f"K={res['K']}"


def _expl_entries(results: dict) -> list:
    """The exploratory family in report order: one entry per (condition, level or K, measure a/b)."""
    out = []
    for unit in all_units():
        res = results.get(unit_key(unit))
        if res is None:
            continue
        name = res["name"]
        if res["kind"] == "match":
            for lv in res["levels"]:
                for m in PRIMARY_MEASURES:
                    out.append({"id": (unit_key(unit), lv["level"]["text"], str(lv["level"]["squad"]), m),
                                "res": res, "level": lv, "measure": m, "eff": lv["pooled"][m]})
        elif name in mr.AFTER_ROUND_NAMES or res["kind"] == "entering":
            for m in PRIMARY_MEASURES:
                out.append({"id": (unit_key(unit), "", "", m), "res": res, "level": None, "measure": m,
                            "eff": res["pooled"][m]})
    return out


def _adjusted_cells(effs: list, correct) -> list:
    """Display strings of `correct` (holm or bh) over the effects' raw p. A raw p of 0 ("< 1/draws") enters the
    correction as 1/draws, so its adjusted value is an upper bound and prints as "< x", never a bare 0."""
    ps, bounded = [], []
    for e in effs:
        p = e["p"]
        zero = math.isfinite(p) and p == 0 and e.get("n_draws", 0) > 0
        ps.append(1.0 / e["n_draws"] if zero else p)
        bounded.append(zero)
    return [("< " if z else "") + _num(v, ".3g") if math.isfinite(v) else "n/a"
            for v, z in zip(correct(ps), bounded)]


def _bh_map(results: dict) -> tuple:
    entries = _expl_entries(results)
    q = _adjusted_cells([e["eff"] for e in entries], ms.bh)
    return entries, {e["id"]: v for e, v in zip(entries, q)}


def _holm_map(results: dict) -> dict:
    members = [(e, m) for e in PRIMARY_EVENTS for m in PRIMARY_MEASURES]
    effs = [results[f"window|{e}|{HOLM_K}"]["pooled"][m] for e, m in members]
    return {(e, m): v for (e, m), v in zip(members, _adjusted_cells(effs, ms.holm))}


def _window_row(res: dict, m: str, holm=None, with_placebo: bool = True) -> list:
    e = res["pooled"][m]
    row = [res["name"], str(res["K"]), m, _effect_cell(e, m), _ci_cell(e), _p_cell(e)]
    if holm is not None:
        row.append(holm.get((res["name"], m), "n/a") if res["K"] == HOLM_K else "–")
    if with_placebo:
        if res["placebo_label"]:
            row += [res["placebo_label"], "–"]
        else:
            pe = res["placebo"].get(m)
            row += [_effect_cell(pe, m), _ci_cell(pe)]
    return row + _n_cells(e)


def render(results: dict, meta: dict, names: dict) -> str:
    L: list = []
    add = L.append
    add("# Momentum research report")
    add("")
    add("Local report. Friends only: strangers are used to fit the models and appear in no line. "
        "No match ids are printed.")
    add("")
    add(f"- Matches: {meta['n_matches']}; friends: {meta['n_friends']}; friend player-rounds: "
        f"{meta['n_friend_rows']}.")
    add(f"- Bootstrap: cluster by match, {meta['draws']} draws per interval; seed = base {BASE_SEED} plus a stable "
        "hash of each condition's key. The 95% CI is the 2.5 and 97.5 percentiles of the draws; raw p is 2 times "
        "the share of draws at or past 0 on the other side of the estimate (capped at 1; \"< x\" means no draw "
        "crossed 0).")
    add("- Units: measure a is the state-adjusted duel win rate in percentage points (pp); measure b is the "
        "combined per-round score in SD units; kills per round in kills; first-blood rate in pp.")
    add("- Placebo: the same model on the rounds just before the event (K rounds), which the event cannot have "
        "caused; it sits beside each effect with its own CI. A forward effect with a placebo of similar size and "
        "sign is not a momentum effect. Conditions defined by the rounds before them, and match-level "
        "conditions, have no placebo (the reason is printed in the placebo column).")
    add("- Primary measures drop event rounds from both the outcome and the comparison set. With no true effect "
        "that keeps the comparison unbiased, but it shrinks any true effect toward 0 (it never inflates one).")
    add("")

    add("## Counts per condition")
    add("")
    rows = []
    for unit in all_units():
        res = results.get(unit_key(unit))
        if res is None:
            continue
        if res["kind"] == "match":
            if not res["levels"]:
                rows.append([res["name"], "–", "(no level besides the reference)"] + ["–"] * 5)
            for lv in res["levels"]:
                rows.append([res["name"], "–", _level_text(lv["level"], names), "–", "–", "–", "–",
                             f"{lv['n_matches']} ({lv['n_players']} players)"])
        else:
            rows.append([res["name"], str(res["K"]), "–"] + _n_cells(res["pooled"]["a"]))
    L += _table(["Condition", "K", "Level"] + N_HEAD, rows)
    add("")
    add("n events: friends' events (outcome rounds for entering-state conditions); window rounds: their outcome "
        "rounds kept; comparison rounds: the same player-matches' comparison rounds; duels: duels in the window "
        "rounds; matches: matches with friend window rows (match-level: friend matches at the level).")
    add("")

    holm = _holm_map(results)
    add("## Primary conditions (multikill, first_kill; Holm over K=2)")
    add("")
    rows = []
    for e in PRIMARY_EVENTS:
        for k in KS:
            for m in PRIMARY_MEASURES:
                rows.append(_window_row(results[f"window|{e}|{k}"], m, holm))
    L += _table(["Event", "K", "Measure", "Effect", "95% CI", "raw p", "Holm p (K=2)", "Placebo effect",
                 "Placebo 95% CI"] + N_HEAD, rows)
    add("")
    add("Holm family: multikill and first_kill, times measures a and b, at K=2 (four tests). Other K are "
        "reported without correction.")
    add("")

    add("## Multikill variants (no correction)")
    add("")
    add("multikill_3k: three or more enemy kills in the round; multikill_quick: a quick double (two kills within "
        "2.0 s) with fewer than three kills. K=1, 2 and 3 are all shown; none is corrected for multiple tests.")
    add("")
    rows = []
    for e in VARIANT_EVENTS:
        for k in KS:
            for m in PRIMARY_MEASURES:
                rows.append(_window_row(results[f"window|{e}|{k}"], m))
    L += _table(["Event", "K", "Measure", "Effect", "95% CI", "raw p", "Placebo effect", "Placebo 95% CI"]
                + N_HEAD, rows)
    add("")

    add("## Score-difference sensitivity (uncorrected)")
    add("")
    add("The headline above keeps the declared controls, score difference included. Each primary condition is "
        "refitted here with every control except the score difference. These rows are labelled uncorrected: they "
        "are in neither the Holm family nor the BH family, and have their own seed keys. Note: in simulation the "
        "declared controls lean about +0.5 point under no effect, because the score carries the player's own "
        "earlier rounds; compare each row with its headline row.")
    add("")
    rows = []
    for e in PRIMARY_EVENTS:
        for k in KS:
            res = results[f"window|{e}|{k}"]
            for m in PRIMARY_MEASURES:
                s = res["sensitivity"][m]
                rows.append([e, str(k), m, _effect_cell(s, m) + " (uncorrected)", _ci_cell(s), _p_cell(s)]
                            + _n_cells(s))
    L += _table(["Event", "K", "Measure", "Effect without score difference", "95% CI", "raw p"] + N_HEAD, rows)
    add("")

    entries, qmap = _bh_map(results)
    add("## Exploratory conditions (BH q-values)")
    add("")
    rows = []
    for unit in all_units():
        res = results.get(unit_key(unit))
        if res is None:
            continue
        name = res["name"]
        if res["kind"] == "match":
            if not res["levels"]:
                rows.append([name, f"(none besides reference {_level_text(res['reference'], names)})", "–",
                             "n/a", "n/a", "n/a", "n/a", mr.NO_PLACEBO[name], "–"] + ["–"] * 5)
                continue
            for lv in res["levels"]:
                for m in PRIMARY_MEASURES:
                    eid = (unit_key(unit), lv["level"]["text"], str(lv["level"]["squad"]), m)
                    eff = lv["pooled"][m]
                    rows.append([name, f"{_level_text(lv['level'], names)} vs {_level_text(res['reference'], names)}",
                                 m, _effect_cell(eff, m), _ci_cell(eff), _p_cell(eff), qmap.get(eid, "n/a"),
                                 mr.NO_PLACEBO[name], "–", "–", "–", "–", "–", str(lv["n_matches"])])
        elif name in mr.AFTER_ROUND_NAMES or res["kind"] == "entering":
            for m in PRIMARY_MEASURES:
                eid = (unit_key(unit), "", "", m)
                eff = res["pooled"][m]
                if res["placebo_label"]:
                    pl = [res["placebo_label"], "–"]
                else:
                    pl = [_effect_cell(res["placebo"].get(m), m), _ci_cell(res["placebo"].get(m))]
                rows.append([name, _tag(res), m, _effect_cell(eff, m), _ci_cell(eff), _p_cell(eff),
                             qmap.get(eid, "n/a")] + pl + _n_cells(eff))
    L += _table(["Condition", "Level / K", "Measure", "Effect", "95% CI", "raw p", "BH q", "Placebo effect",
                 "Placebo 95% CI"] + N_HEAD, rows)
    add("")
    add("Every exploratory condition is shown, nulls included. Entering-state conditions are K=1: the outcome "
        "round is the round in that state, compared with the player-match's other rounds (full buy after a save: "
        "its other full-buy rounds). Match-level conditions compare the friend's matches at a level with their "
        "reference level, within player; they are fitted with a player fixed effect over all matches, and the "
        "other players' levels enter as separate dummies that are never reported.")
    add("")
    refs = ", ".join(
        f"{n}: {_level_text(results[f'match|{n}|0']['reference'], names)}" for n in mr.MATCH_LEVEL_NAMES
        if f"match|{n}|0" in results)
    add(f"Reference levels: {refs}. Session 4 stands for 4 or more; time of day is America/Los_Angeles; first "
        "half: the outcome is the second-half rounds only (round 13 on, overtime included); squad: friends on "
        "the player's team, squads of at least 20 of the player's matches (others pooled as \"other\").")
    add("")
    add("Caveat, kills_ahead and kills_behind: the state (kills minus deaths so far) is built from the player's "
        "own earlier rounds. After demeaning within the player-match, the rounds spent ahead look worse than they "
        "are (kills_ahead is biased downward) and the rounds spent behind look better than they are (kills_behind "
        "is biased upward). Together they bias toward a negative effect of being ahead in kills. The bias can be "
        "large, so read neither the size nor the sign of these two rows as an effect of being ahead or behind.")
    add("")

    add("## Secondary measures (no correction)")
    add("")
    add("kills per round and first-blood rate, on the same window and comparison sets as the primary table. "
        "No placebo and no multiple-test correction. Kills per round after a multikill is biased downward: the "
        "outcome rounds can never hold the event round, so a three-kill round cannot be among them. First-blood "
        "rate after a first kill is 0 by construction and is not reported.")
    add("")
    rows = []
    for unit in all_units():
        res = results.get(unit_key(unit))
        if res is None:
            continue
        if res["kind"] == "match":
            for lv in res["levels"]:
                for m in SECONDARY_MEASURES:
                    eff = lv["pooled"][m]
                    rows.append([res["name"], f"{_level_text(lv['level'], names)} vs "
                                 f"{_level_text(res['reference'], names)}", MEASURE_LABEL[m],
                                 _effect_cell(eff, m), _ci_cell(eff), _p_cell(eff), "–", "–", "–", "–",
                                 str(lv["n_matches"])])
            continue
        for m in SECONDARY_MEASURES:
            eff = res["pooled"][m]
            rows.append([res["name"], _tag(res), MEASURE_LABEL[m], _effect_cell(eff, m), _ci_cell(eff),
                         _p_cell(eff)] + _n_cells(eff))
    L += _table(["Condition", "Level / K", "Measure", "Effect", "95% CI", "raw p"] + N_HEAD, rows)
    add("")

    add("## Per friend (primary conditions)")
    add("")
    add("Each friend's own effect with its bootstrap CI, and the same estimate shrunk toward the pooled friend "
        "effect (empirical Bayes: tau^2 = max(0, variance of the estimates - mean of their variances); "
        "shrunk = pooled + tau^2/(tau^2 + v) x (estimate - pooled)). A friend gets a CI and a shrunk estimate "
        f"only with at least {ms.PER_FRIEND_MIN_MATCHES} matches holding their outcome rounds for that condition "
        "(the matches column); below that the raw figure and counts are shown, CI and shrunk are n/a, and the "
        "friend is left out of tau^2. A raw figure with no observation behind it (measure a with no duel in the "
        "window) is n/a. Friends with no window rows are left out.")
    add("")
    rows = []
    for e in PRIMARY_EVENTS:
        for k in KS:
            res = results[f"window|{e}|{k}"]
            for m in PRIMARY_MEASURES:
                per = res["friends"].get(m, {})
                for pid in sorted(per, key=lambda p: (_name_of(names, p), int(p))):
                    f = per[pid]
                    rows.append([_name_of(names, pid), e, str(k), m, _effect_cell(f, m), _ci_cell(f),
                                 _shrunk_cell(f, m)] + _n_cells(f))
    L += _table(["Friend", "Event", "K", "Measure", "Raw effect", "95% CI", "Shrunk effect"] + N_HEAD, rows)
    add("")

    add("## Correction families")
    add("")
    add("Holm family (primary, K=2): " + ", ".join(f"{e} x {m}" for e in PRIMARY_EVENTS for m in PRIMARY_MEASURES)
        + ".")
    add("")
    add(f"BH family (exploratory, {len(entries)} tests; every row of the exploratory table, measures a and b "
        "counted separately): after-round events at K=2, entering-state conditions at K=1, and each match-level "
        "level against its reference level once:")
    add("")
    members: dict = defaultdict(int)
    for en in entries:
        members[en["res"]["name"]] += 1
    for name, n in members.items():
        add(f"- {name}: {n}")
    add("")
    add("Not in a family (reported without correction): multikill_3k, multikill_quick, K=1 and K=3 of the "
        "primary events, the secondary measures, every placebo, and the score-difference sensitivity rows.")
    add("")

    add("## Exclusions by reason")
    add("")
    add("Counts include every player in the data and are not broken down by person.")
    add("")
    rows = [[reason, str(n)] for reason, n in sorted(meta["exclusions"].items())]
    L += _table(["Row building: reason", "count"], rows or [["(none)", "0"]])
    add("")
    rows = []
    for unit in all_units():
        res = results.get(unit_key(unit))
        if res is None:
            continue
        for reason, n in sorted(res["dropped"].items()):
            rows.append([res["name"], _tag(res), reason, str(n)])
    L += _table(["Player-matches left out: condition", "K", "reason", "count"], rows or [["(none)", "–", "–", "0"]])
    add("")
    return "\n".join(L) + "\n"


# ------------------------------------------------------------------------------------------------ commands

def _refuse(path, what: str) -> bool:
    if inside_repo(path):
        print(f"refused: {what} {path} is inside the repository (R7); give a path outside it", file=sys.stderr)
        return True
    return False


def cmd_report(args) -> int:
    cache, out = Path(args.cache), Path(args.out)
    partial = Path(str(out) + ".partial.json")
    if _refuse(cache, "--cache") or _refuse(out, "--out") or _refuse(partial, "the partial file"):
        return 2
    if not cache.exists():
        print(f"no such cache: {cache}", file=sys.stderr)
        return 1
    matches, names = load_cache(cache)
    print(f"loaded {len(matches)} matches; building rows", file=sys.stderr, flush=True)
    ctx = Context(matches, args.draws)
    header = {"version": CODE_VERSION, "draws": args.draws, "seed": BASE_SEED, "cache": _cache_digest(cache)}
    done = _load_partial(partial, header)
    units = all_units()
    results: dict = {}
    for i, unit in enumerate(units, 1):
        key = unit_key(unit)
        if key in done:
            results[key] = done[key]
            print(f"[{i}/{len(units)}] {key}: skipped (already in the partial file)", file=sys.stderr, flush=True)
            continue
        print(f"[{i}/{len(units)}] {key}", file=sys.stderr, flush=True)
        results[key] = _roundtrip(compute_unit(ctx, unit))
        out.parent.mkdir(parents=True, exist_ok=True)
        _save_partial(partial, header, {k: results[k] for k in results})
    meta = {"n_matches": len(matches), "n_friends": len(ctx.friend_ids), "n_friend_rows": ctx.n_friend_rows,
            "draws": args.draws, "exclusions": dict(ctx.exclusions)}
    text = render(results, meta, names)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, out)
    print(f"wrote {out}", file=sys.stderr)
    return 0


def cmd_export(args) -> int:
    out = Path(args.out)
    parts_dir = Path(str(out) + ".parts")
    if _refuse(out, "--out") or _refuse(parts_dir, "the parts folder"):
        return 2
    source = open_source()
    friend_ids = source.friend_ids()
    all_ids = source.match_ids()
    batches = [all_ids[i:i + BATCH_SIZE] for i in range(0, len(all_ids), BATCH_SIZE)]
    parts_dir.mkdir(parents=True, exist_ok=True)
    part_paths = []
    for n, ids in enumerate(batches, 1):
        path = _part_path(parts_dir, ids[0])
        part_paths.append(path)
        stored = _read_part(path) if path.exists() else None
        if stored is not None and stored.get("ids") == ids:
            print(f"[{n}/{len(batches)}] {len(ids)} matches: skipped (part already written)", file=sys.stderr,
                  flush=True)
            continue
        _write_part(path, ids, source.fetch(ids, friend_ids))
        print(f"[{n}/{len(batches)}] {len(ids)} matches: written", file=sys.stderr, flush=True)
    names = source.names(friend_ids)
    _join_parts(out, part_paths, names)
    print(f"wrote {out}", file=sys.stderr)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p_export = sub.add_parser("export", help="read the match data into a cache file")
    p_export.add_argument("--out", required=True)
    p_report = sub.add_parser("report", help="write the markdown report from a cache file")
    p_report.add_argument("--cache", required=True)
    p_report.add_argument("--out", required=True)
    p_report.add_argument("--draws", type=int, default=DEFAULT_DRAWS)
    args = parser.parse_args(argv)
    return cmd_export(args) if args.command == "export" else cmd_report(args)


if __name__ == "__main__":
    sys.exit(main())
