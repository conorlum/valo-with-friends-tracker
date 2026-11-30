"""Label page and agreement for the spacing research (W6, pure).

`sample` picks 40 deaths (10 per class at W = 3 s) and 20 moves (dwell 5 s, spread over from>to kinds), seeded,
friends' deaths first. `build_page` writes a local `label.html` (and `label_items.json`) under the system temp
folder only; items carry safe fields only (roster-or-"player <k>" labels, "the enemy <agent>", no raw names).
`agreement` scores the exported labels.json. Rules: the build folder's PLAN.md (D10, R13, R14).

`sample` takes the labels as a parameter: `labels={uuid: {slot: roster name or "player <k>"}}`. A victim whose
label is a roster name is a friend. `build_page` puts `site` (default: the probe's public SITE, copied here because
importing peek_probe pulls in application modules) in front of each item's `/replays/<uuid>?round=<n>&t=<s>` link.
A move item's computed class is its kind ("<from>><to>"); the class select offers the kinds in the sample.
"""

from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
import random
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

from clutch_stats import _output  # noqa: E402

SITE = "https://valowithfriendstracker.onrender.com"  # same value as peek_probe.SITE
PLACEHOLDER = "__ITEMS_JSON__"
TEMPLATE = Path(__file__).with_name("spacing_label.template.html")
CLASSES = ("traded", "tradeable_not_traded", "untradeable", "na")
SAMPLE_W = 3.0
DEATHS_PER_CLASS = 10
MOVES_TOTAL = 20
MOVE_DWELL_S = 5.0
_STRANGER = re.compile(r"^player \d+$")


def _get(mapping, key):
    if not mapping:
        return None
    if key in mapping:
        return mapping[key]
    for k in (str(float(key)), str(key)):
        if k in mapping:
            return mapping[k]
    return None


def _label(labels, uuid, slot):
    names = (labels or {}).get(uuid) or {}
    name = names.get(slot)
    if name is None and slot is not None:
        name = names.get(str(slot))
    if name is None:
        return "player ?" if slot is None else f"player {slot}"
    return name


def _is_friend(label):
    return not _STRANGER.match(label) and label != "player ?"


def _rel_link(row):
    if row.get("link"):
        return row["link"]
    t = row.get("t", row.get("depart_t", 0))
    return f"/replays/{row['uuid']}?round={row['round']}&t={t}"


def _pick(rows, n, rng):
    """Friends first, each group in seeded random order; rows are (is_friend, item)."""
    friends = [i for f, i in rows if f]
    others = [i for f, i in rows if not f]
    rng.shuffle(friends)
    rng.shuffle(others)
    return (friends + others)[:n]


def _death_item(i, d, cls, labels):
    uuid = d["uuid"]
    figures = {k: d.get(k) for k in ("map", "side", "phase", "weapon", "traded_after_s", "reach_best_s",
                                      "nearest_path_m")}
    figures["t"] = d.get("t")
    killer = d.get("killer_agent")
    return {
        "key": f"death:{uuid}:{d['round']}:{d['i'] if d.get('i') is not None else 't' + str(d.get('t'))}", "kind": "death", "uuid": uuid, "round": d["round"], "t": d.get("t"),
        "link": _rel_link(d),
        "labels": {"victim": _label(labels, uuid, d.get("victim")),
                   "nearest": "" if d.get("nearest_slot") is None else _label(labels, uuid, d["nearest_slot"]),
                   "killer": f"the enemy {killer}" if killer else "the enemy"},
        "computed": cls, "options": list(CLASSES), "figures": figures,
    }


def _move_item(m, labels):
    uuid = m["uuid"]
    kind = f"{m.get('from')}>{m.get('to')}"
    figures = {k: m.get(k) for k in ("map", "side", "dwell", "via", "depart_t", "arrive_t")}
    return {
        "key": f"move:{uuid}:{m['round']}:{m.get('slot')}:{m.get('depart_t')}", "kind": "move", "uuid": uuid,
        "round": m["round"], "t": m.get("depart_t"), "link": _rel_link(m),
        "labels": {"mover": _label(labels, uuid, m.get("slot"))},
        "computed": kind, "figures": figures,
    }


def sample(deaths, moves, seed=0, labels=None):
    rng = random.Random(seed)
    items = []
    by_class = defaultdict(list)
    for i, d in enumerate(deaths):
        cls = _get(d.get("classes"), SAMPLE_W)
        if cls in CLASSES:
            friend = _is_friend(_label(labels, d["uuid"], d.get("victim")))
            by_class[cls].append((friend, _death_item(i, d, cls, labels)))
    for cls in CLASSES:
        items += _pick(by_class.get(cls, []), DEATHS_PER_CLASS, rng)

    by_kind = defaultdict(list)
    for m in moves:
        if m.get("dwell", MOVE_DWELL_S) != MOVE_DWELL_S:
            continue
        friend = _is_friend(_label(labels, m["uuid"], m.get("slot")))
        item = _move_item(m, labels)
        by_kind[item["computed"]].append((friend, item))
    kinds = sorted(by_kind, key=lambda k: (-len(by_kind[k]), k))
    pools = {k: _pick(by_kind[k], len(by_kind[k]), rng) for k in kinds}
    chosen = []
    while len(chosen) < MOVES_TOTAL and any(pools.values()):
        for k in kinds:
            if pools[k] and len(chosen) < MOVES_TOTAL:
                chosen.append(pools[k].pop(0))
    kind_options = list(kinds)
    for item in chosen:
        item["options"] = kind_options
    return items + chosen


def build_page(items, out, site=None):
    folder = _output(out)
    base = (site or SITE).rstrip("/")
    safe = []
    for item in items:
        row = dict(item)
        if not str(row["link"]).startswith(("http://", "https://")):
            row["link"] = base + row["link"]
        safe.append(row)
    data = json.dumps(safe, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    (folder / "label_items.json").write_text(json.dumps(safe, ensure_ascii=False, indent=1, allow_nan=False),
                                             encoding="utf-8")
    page = folder / "label.html"
    page.write_text(TEMPLATE.read_text(encoding="utf-8").replace(PLACEHOLDER, data), encoding="utf-8")
    return page


def agreement(items, labels):
    computed = {i["key"]: i["computed"] for i in items}
    tally = defaultdict(lambda: [0, 0])
    disagreements = []
    n = ok = 0
    for lab in labels:
        cls = computed.get(lab["key"])
        if cls is None:
            continue
        agree = bool(lab.get("agree"))
        n += 1
        ok += agree
        tally[cls][0] += 1
        tally[cls][1] += agree
        if not agree:
            disagreements.append({"key": lab["key"], "computed": cls, "chosen": lab.get("class"),
                                  "note": lab.get("note", "")})
    return {"overall": ok / n if n else None, "n": n,
            "by_class": {c: {"n": t[0], "agree": t[1] / t[0]} for c, t in sorted(tally.items())},
            "disagreements": disagreements}


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--items", required=True, help="label_items.json")
    ap.add_argument("--labels", required=True, help="labels.json exported from the page")
    args = ap.parse_args(argv)
    items = json.loads(Path(args.items).read_text(encoding="utf-8"))
    labels = json.loads(Path(args.labels).read_text(encoding="utf-8"))
    out = agreement(items, labels)
    print(f"overall agreement: {out['overall']} over {out['n']} labels")
    for cls, cell in out["by_class"].items():
        print(f"  {cls}: {cell['agree']:.2f} (n={cell['n']})")
    for d in out["disagreements"]:
        print(f"  DISAGREE {d['key']}: computed {d['computed']}, chosen {d['chosen']}: {d['note']}")


if __name__ == "__main__":
    main()
