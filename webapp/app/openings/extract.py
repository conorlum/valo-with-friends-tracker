"""Per-round opener extraction: where each player starts a round, and what their opening looked like.

Pure: standard library plus the area table and the replay formats. Blob times are seconds since barrier drop.
"""
from __future__ import annotations

import math
from typing import Callable

from app.coach import areas
from app.replays import control_format as cf
from app.replays import format as fmt

CAP_S = 40.0
HOLD_S = 1.0
SPAWN_SUPERS = frozenset({"Attacker Side", "Defender Side"})
SPAWN_LABEL = "Spawn"
SPAWN_LABEL_IN_AREA = "\0spawn-area"  # internal run label for samples inside the team's start area
SPAWN_RADIUS_M = 5.0
OPENER_REVISION = 2

_SAMPLE_EVERY = 4  # every 4th sample: 0.25 s at 16 Hz
_MERGE_CAST_S = 0.5


def region_lookup(asset_key, map_name, painted_table, callout_table) -> Callable:
    """(u, v, z) -> super region or None. Paint and callouts are read once; lookups are memoised per cell."""
    # A later layout's paint is keyed by asset key and its callouts may or may not exist: each falls back alone.
    paint_key = asset_key if asset_key in (painted_table or {}) else map_name
    callout_key = asset_key if areas.callouts(asset_key, callout_table) else map_name
    memo: dict = {}

    def lookup(u, v, z=None):
        mkey = (areas.cell_at(u, v), z // 10 if z is not None else None)
        if mkey in memo:
            return memo[mkey]
        found = areas.area_at(paint_key, u, v, z, table=callout_table, painted_table=painted_table)
        if found is None:
            found = areas._nearest_label(callout_key, u, v, callout_table)
        label = found["super"] if found else None
        memo[mkey] = label
        return label

    return lookup


def positions(blob: dict, slot: int) -> list[tuple]:
    """[(t, u, v, z|None)] every 4th sample of the slot's track, for 0 <= t <= CAP_S."""
    out = []
    hz = blob["hz"]
    for segment in (blob.get("tracks") or {}).get(str(slot), []):
        for i, (t, u, v, _yaw, z) in enumerate(fmt.decode_segment_z(segment, hz)):
            if i % _SAMPLE_EVERY == 0 and 0 <= t <= CAP_S:
                out.append((t, u, v, z))
    out.sort(key=lambda s: s[0])
    return out


def _sides(blob: dict) -> dict:
    return {p["slot"]: p.get("side") for p in blob.get("players") or []}


def own_contact(blob: dict, slot: int) -> tuple[float, str]:
    """The player's first cross-team damage or kill, or death, within CAP_S: (t, kind), else (CAP_S, "none")."""
    sides = _sides(blob)
    best = (CAP_S, "none")

    def consider(t, kind):
        nonlocal best
        if t is None or not 0 <= t <= CAP_S:
            return
        if best[1] == "none" or t < best[0]:
            best = (t, kind)

    for row in blob.get("util") or []:
        if row.get("k") != "damage":
            continue
        by, target = row.get("by"), row.get("target")
        if slot not in (by, target) or by == target:
            continue
        if sides.get(by) is not None and sides.get(by) == sides.get(target):
            continue
        consider(row.get("t"), "damage")
    for row in blob.get("kills") or []:
        if row.get("victim") == slot:  # a self-kill is a death
            consider(row.get("t"), "death")
        elif row.get("killer") == slot:
            consider(row.get("t"), "kill")
    for interval in (blob.get("alive") or {}).get(str(slot), []):
        if len(interval) >= 3 and interval[2] == "kill":
            consider(interval[1], "death")
    return best


def start_points(blob: dict) -> dict[str, list[tuple]]:
    """{side group: [(u, v)]}: each player's first position at or after barrier drop. No samples, no point."""
    out: dict[str, list[tuple]] = {}
    for player in blob.get("players") or []:
        group = player.get("side")
        if group is None:
            continue
        samples = positions(blob, player["slot"])
        if samples:
            out.setdefault(group, []).append((samples[0][1], samples[0][2]))
    return out


def opener(samples, region_of, in_spawn=None) -> tuple[str | None, float | None]:
    """The first non-spawn region held for at least HOLD_S: (label, entered_at); ("Spawn", None) if none.
    A sample where `in_spawn(u, v)` is true counts as spawn, whatever region it is in."""
    kept = sorted((s for s in samples if 0 <= s[0] <= CAP_S), key=lambda s: s[0])
    if not kept:
        return None, None
    runs: list[list] = []  # [label, first_t, last_t]
    for t, u, v, z in kept:
        label = region_of(u, v, z)
        if label is None:
            continue
        if in_spawn is not None and in_spawn(u, v):
            label = SPAWN_LABEL_IN_AREA
        if runs and runs[-1][0] == label:
            runs[-1][2] = t
        else:
            runs.append([label, t, t])
    step = 1.0 / 4.0
    runs = [r for r in runs if r[2] - r[1] + step >= HOLD_S]
    merged: list[list] = []
    for r in runs:
        if merged and merged[-1][0] == r[0]:
            merged[-1][2] = r[2]
        else:
            merged.append(list(r))
    for label, first, _last in merged:
        if label not in SPAWN_SUPERS and label != SPAWN_LABEL_IN_AREA:
            return label, first
    return SPAWN_LABEL, None


def first_duel(blob: dict, slot: int) -> str | None:
    rows = [r for r in blob.get("kills") or [] if slot in (r.get("killer"), r.get("victim"))]
    if not rows:
        return None
    first = min(rows, key=lambda r: r["t"])
    return "death" if first.get("victim") == slot else "kill"


def util_casts(blob: dict, slot: int, end_t: float) -> int:
    times = []
    for row in blob.get("util") or []:
        # t == 0 is util already standing at barrier drop (placed in the buy phase), not a cast in the opening
        if row.get("by") != slot or not 0 < row.get("t", -1) <= end_t:
            continue
        k = row.get("k")
        if k == "ability" and row.get("kind") != "Bomb" or k in ("flash", "nearsight"):
            times.append(row["t"])
    count, last = 0, None
    for t in sorted(times):
        if last is None or t - last > _MERGE_CAST_S:
            count += 1
        last = t
    return count


def control_margin(summary: dict, group: str, sections=("r0", "r1")) -> float | None:
    by_key = {s["key"]: s for s in summary.get("sections") or []}
    if any(k not in by_key for k in sections):
        return None
    cells = summary["cells"]
    mine, theirs = (range(1, 4), range(4, 7)) if group == "A" else (range(4, 7), range(1, 4))
    seconds = 0.0
    net = 0.0
    for key in sections:
        sec = by_key[key]
        secs = float(sec.get("seconds") or 0.0)
        seconds += secs
        totals = cf.decode_totals(sec["totals"], cells, secs)
        net += sum(sum(totals[s]) for s in mine) - sum(sum(totals[s]) for s in theirs)
    if not seconds or not cells:
        return None
    return net / (cells * seconds)


def _spawn_test(points, uv_per_unit):
    limit_uv = SPAWN_RADIUS_M * 100.0 * uv_per_unit  # metres = uv / uv_per_unit / 100

    def in_spawn(u, v):
        return any(math.hypot(u - pu, v - pv) <= limit_uv for pu, pv in points)
    return in_spawn


def round_openers(blob: dict, region_of, uv_per_unit=None) -> dict[int, dict]:
    out = {}
    starts = start_points(blob) if uv_per_unit else {}
    for player in blob.get("players") or []:
        slot = player["slot"]
        points = starts.get(player.get("side"))
        in_spawn = _spawn_test(points, uv_per_unit) if points else None
        label, entered = opener(positions(blob, slot), region_of, in_spawn)
        contact_t, kind = own_contact(blob, slot)
        out[slot] = {"opener": label, "entered_at": entered, "contact_t": contact_t, "contact_kind": kind,
                     "first_duel": first_duel(blob, slot), "util_casts": util_casts(blob, slot, contact_t)}
    return out
