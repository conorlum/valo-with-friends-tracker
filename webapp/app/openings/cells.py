"""Person and team cells from opener rows: the one place cells are built (DB-free).

A row is one player's opener in one round (the `replay_openers` columns) plus `player_id`, `impact` (float or
None) and `replay_uuid`. Output is JSON-ready. Team output carries labels and counts only, never a player id.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from statistics import median

from app.openings import model
from app.services import stats_math

UNKNOWN = "?"
TOP_OPENERS = 4
TOP_DEFAULTS = 3
LINKS_PER_OPENER = 3


def _key(r) -> tuple:
    return (r["replay_id"], r["round_number"], r["slot"])


def with_context(rows, context_rows=None) -> list[dict]:
    """Each row with `prev` ("won"/"lost"/"?") and `last` (the opener, or "?") from the same slot's round n-1 in
    the same replay and on the same side. Rows with no opener are dropped. `context_rows` (default: `rows`) is
    where the previous round is looked up."""
    rows = list(rows)
    index = {_key(r): r for r in (rows if context_rows is None else context_rows)}
    out = []
    for r in rows:
        if r.get("opener") is None:
            continue
        before = index.get((r["replay_id"], r["round_number"] - 1, r["slot"]))
        prev = last = UNKNOWN
        if before is not None and before.get("side") == r.get("side"):
            prev = {True: "won", False: "lost"}.get(before.get("team_won"), UNKNOWN)
            last = before.get("opener") or UNKNOWN
        out.append({**r, "prev": prev, "last": last})
    return out


def _record(r, label=None) -> dict:
    return {"match": r["match_id"], "label": r["opener"] if label is None else label,
            "ctx": (r["round_type"], r["prev"], r["last"])}


def _lomo(records) -> tuple[list[int], list]:
    """(indices of `records` in the order lomo scores them, its results): the two are aligned, or the results
    are empty when lomo did not return one result per record."""
    order = []
    for match in sorted({r["match"] for r in records}, key=str):
        order.extend(i for i, r in enumerate(records) if r["match"] == match)
    results = model.lomo([records[i] for i in order])
    if len(results) != len(order) or any(res["actual"] != records[i]["label"] for res, i in zip(results, order)):
        return order, []
    return order, results

def _num(value):
    return None if value is None or value != value else float(value)


def _figures(results) -> dict:
    s = model.scores(results)
    lo, hi = model.ci(results, "b_top1")
    return {"b_top1": s["b_top1"], "b_lo": _num(lo), "b_hi": _num(hi), "a_top1": s["a_top1"],
            "b_top2": s["b_top2"], "a_top2": s["a_top2"], "b_logloss": s["b_logloss"],
            "a_logloss": s["a_logloss"], "b_brier": s["b_brier"], "a_brier": s["a_brier"]}


def _matters(result):
    if result is None:
        return None
    return {k: (_num(v) if k in ("diff", "lo", "hi") else v) for k, v in result.items()}


def _person_cell(asset_key, side, rows) -> dict:
    records = [_record(r) for r in rows]
    counts = Counter(r["opener"] for r in rows)
    ranked = sorted(counts, key=lambda k: (-counts[k], k))
    openers = []
    for label in ranked[:TOP_OPENERS]:
        mine = sorted((r for r in rows if r["opener"] == label), key=lambda r: (str(r["replay_uuid"]), r["round_number"]))
        openers.append({"label": label, "share": counts[label] / len(rows), "n": counts[label],
                        "links": [f"/replays/{r['replay_uuid']}?round={r['round_number']}"
                                  for r in mine[:LINKS_PER_OPENER]]})
    cell = {"asset_key": asset_key, "side": side, "rounds": len(rows),
            "matches": len({r["match_id"] for r in rows}), "eligible": model.eligible(records), "openers": openers}
    if not cell["eligible"]:
        return cell
    order, results = _lomo(records)
    if not results:
        cell["eligible"] = False
        return cell
    cell.update(_figures(results))
    cell["entropy_bits"] = model.entropy_bits([r["label"] for r in records])
    contacts = [r["contact_t"] for r in rows if r.get("contact_t") is not None]
    casts = [r["util_casts"] for r in rows if r.get("util_casts") is not None]
    cell["median_contact_t"] = float(median(contacts)) if contacts else None
    cell["median_util_casts"] = float(median(casts)) if casts else None
    called = {i: res["b_top1"] for i, res in zip(order, results)}
    usual = ranked[0]
    facts = []
    for i, r in enumerate(rows):
        facts.append({
            "match": r["match_id"], "round_type": r["round_type"], "usual": r["opener"] == usual,
            "called": called[i],
            "win": None if r.get("team_won") is None else float(bool(r["team_won"])),
            "duel": None if r.get("first_duel") is None else float(r["first_duel"] == "kill"),
            "impact": _num(r.get("impact"))})
    cell["matters"] = {split: {outcome: _matters(model.matters(facts, outcome, split))
                               for outcome in ("win", "duel", "impact")} for split in ("usual", "called")}
    return cell


def person_cells(rows) -> list[dict]:
    """One cell per (asset_key, side) for one person's rows, most rounds first."""
    groups: dict = defaultdict(list)
    for r in with_context(rows):
        groups[(r["asset_key"], r["side"])].append(r)
    out = [_person_cell(asset, side, grp) for (asset, side), grp in groups.items()]
    out.sort(key=lambda c: (-c["rounds"], c["asset_key"], str(c["side"])))
    return out


def _rate(groups: dict) -> dict | None:
    """Mean of 0/1 values with a match-cluster bootstrap CI; groups maps match -> values."""
    groups = {k: v for k, v in groups.items() if v}
    if not groups:
        return None

    def mean(sample):
        flat = [x for g in sample for x in g]
        return sum(flat) / len(flat) if flat else None

    lo, hi = stats_math.cluster_bootstrap_ci(mean, groups, draws=model.BOOT_DRAWS, seed=0)
    n = sum(len(v) for v in groups.values())
    return {"n": n, "rate": sum(sum(v) for v in groups.values()) / n, "lo": _num(lo), "hi": _num(hi)}


def _team_rounds(rows, viewer_ids) -> dict:
    by_team: dict = defaultdict(list)
    for r in rows:
        by_team[(r["replay_id"], r["round_number"], r["team_group"])].append(r)
    out = {}
    for key, grp in by_team.items():
        if len(grp) != 5 or not any(r["player_id"] in viewer_ids for r in grp):
            continue
        if any(r.get("opener") is None for r in grp):
            continue
        first = grp[0]
        out[key] = {"replay_id": key[0], "round_number": key[1], "group": key[2], "match_id": first["match_id"],
                    "asset_key": first["asset_key"], "side": first["side"], "team_won": first["team_won"],
                    "round_type": first["round_type"], "default": model.team_default([r["opener"] for r in grp]),
                    "margin": next((r["control_margin"] for r in grp if r.get("control_margin") is not None), None),
                    "rows": grp}
    return out


def _team_context(trounds: dict) -> None:
    for t in trounds.values():
        before = trounds.get((t["replay_id"], t["round_number"] - 1, t["group"]))
        t["prev"] = t["last"] = UNKNOWN
        if before is not None and before["side"] == t["side"]:
            t["prev"] = {True: "won", False: "lost"}.get(before["team_won"], UNKNOWN)
            t["last"] = before["default"]


def _friends_called(cell_rounds, rows, circle_ids) -> tuple[int, int, int]:
    """(friends called, friends predicted, team-rounds with a predicted friend): each friend LOMO-predicted from
    their own rows in this cell, the previous round looked up among all their rows."""
    wanted = {(t["replay_id"], t["round_number"], t["group"]) for t in cell_rounds}
    asset, side = cell_rounds[0]["asset_key"], cell_rounds[0]["side"]
    mine: dict = defaultdict(list)
    for r in rows:
        if r["player_id"] in circle_ids and (r["replay_id"], r["round_number"], r["team_group"]) in wanted:
            mine[r["player_id"]].append(r)
    context: dict = defaultdict(list)
    for r in rows:
        if r["player_id"] in circle_ids and r["asset_key"] == asset and r["side"] == side:
            context[r["player_id"]].append(r)
    called: dict = {}
    for player, own in mine.items():
        ctx_rows = with_context(own, context[player])
        order, results = _lomo([_record(r) for r in ctx_rows])
        for i, res in zip(order, results):
            r = ctx_rows[i]
            called[(player, r["replay_id"], r["round_number"], r["team_group"])] = res["b_top1"]
    predicted = len(called)
    hits = sum(1 for v in called.values() if v)
    rounds = len({k[1:] for k in called})
    return hits, predicted, rounds


def team_cells(rows, viewer_ids, circle_ids) -> list[dict]:
    """Cells for the viewer's own team in the viewer's rounds, per (asset_key, side)."""
    rows = list(rows)
    viewer_ids, circle_ids = set(viewer_ids), set(circle_ids)
    trounds = _team_rounds(rows, viewer_ids)
    _team_context(trounds)
    groups: dict = defaultdict(list)
    for t in trounds.values():
        groups[(t["asset_key"], t["side"])].append(t)
    out = []
    for (asset, side), cell_rounds in groups.items():
        cell_rounds.sort(key=lambda t: (t["replay_id"], t["round_number"]))
        records = [{"match": t["match_id"], "label": t["default"], "ctx": (t["round_type"], t["prev"], t["last"])}
                   for t in cell_rounds]
        counts = Counter(t["default"] for t in cell_rounds)
        ranked = sorted(counts, key=lambda k: (-counts[k], k))
        repeats = [t["default"] == t["last"] for t in cell_rounds if t["last"] != UNKNOWN]
        cell = {"asset_key": asset, "side": side, "rounds": len(cell_rounds),
                "matches": len({t["match_id"] for t in cell_rounds}), "eligible": model.eligible(records),
                "defaults": [{"label": k, "n": counts[k]} for k in ranked[:TOP_DEFAULTS]],
                "repeat_share": sum(repeats) / len(repeats) if repeats else None}
        if cell["eligible"]:
            _order, results = _lomo(records)
            if not results:
                cell["eligible"] = False
            else:
                cell.update(_figures(results))
                hits, predicted, with_friends = _friends_called(cell_rounds, rows, circle_ids)
                cell["friends_called"] = hits
                cell["friends_predicted"] = predicted
                cell["called_per_round"] = hits / with_friends if with_friends else None
                margins = [t for t in cell_rounds if t["margin"] is not None]
                cell["ahead_share"] = sum(1 for t in margins if t["margin"] > 0) / len(margins) if margins else None
                for name, test in (("ahead", lambda m: m > 0), ("behind", lambda m: m < 0)):
                    per_match: dict = defaultdict(list)
                    for t in margins:
                        if test(t["margin"]) and t["team_won"] is not None:
                            per_match[t["match_id"]].append(float(bool(t["team_won"])))
                    cell[name] = _rate(per_match)
        out.append(cell)
    out.sort(key=lambda c: (-c["rounds"], c["asset_key"], str(c["side"])))
    return out
