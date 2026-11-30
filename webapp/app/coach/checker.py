"""Decides whether a point the model wrote may be published (docs/superpowers/specs/2026-10-12-ai-coach-design.md,
"The checker"). Plain code over the run log: a claim stands only on answers the model actually got, about the
round it is talking about, and only on the measured values in them."""

from __future__ import annotations

import json
from pathlib import Path
import re

from app.coach import knowledge, query
from app.coach.snapfile import SnapshotError
from app.services.agent_roles import role_of

NO_KNOWLEDGE_NOTE = "no team-knowledge data"
POLARITIES = ("good", "improve")
KNEW_WINDOW_S = 30.0        # a mistake's knew answer must be this recent; a first value, reviewed with the owner
AREA_WHERE_WINDOW_S = 1.0   # a where answer can place players up to one second before a moment
SPAN_MAX_S = 10.0           # the longest an instance's t..t1 may run; a first value
BODY_MAX = 4000             # longer text is refused before the regexes run
TITLE_MAX = 160            # app/services/coach.py validate_payload's limit, checked here so it can be repaired

_APP_DIR = Path(__file__).parents[1]
_GUN_CATEGORIES = {row["name"].casefold(): (row["name"], row["category"]) for row in json.loads(
    (_APP_DIR / "replays" / "guns.json").read_text(encoding="utf-8")
)["archetypes"].values()}
# Stored shots have no category; Chamber's ability guns also appear in the hearing table.
_ABILITY_GUN_NAMES = frozenset({name for name, (_, category) in _GUN_CATEGORIES.items()
                              if category == "ability"} | {"headhunter", "tour de force"})
_HEARING_GUNS = json.loads((_APP_DIR / "control" / "hearing.json").read_text(encoding="utf-8"))["guns"]
_FIGHT_FLAGS = frozenset({"fight_fact", "gun_handover", "off_range_fight"})
_GUN_HEDGE = re.compile(r"\b(?:likely|probably|may|might|could)\b", re.IGNORECASE)
_GUN_CLASS_WORDS = {"sidearm": "sidearm", "pistol": "sidearm", "smg": "smg", "shotgun": "shotgun",
                    "rifle": "rifle", "sniper": "sniper_rifle", "sniper rifle": "sniper_rifle",
                    "sniper-rifle": "sniper_rifle", "machine gun": "machine_gun", "machine-gun": "machine_gun",
                    "lmg": "machine_gun", "close-range gun": "close_range", "close range gun": "close_range",
                    "close-range-gun": "close_range"}

# The keys of a query answer or a flag whose numbers are measurements. Everything else (slot, u, v, yaw, round)
# is an identifier or a coordinate and grounds nothing.
_TIME_KEYS = frozenset({"t", "t0", "t1", "first_seen", "last_seen", "died_at", "decided_at", "trigger",
                         "since", "until"})
_SHARE_KEYS = frozenset({"a", "b", "contested", "none"})
_MEASURED = _TIME_KEYS | _SHARE_KEYS | frozenset({
    "metres", "impact", "kill_impact", "death_impact", "damage", "econ", "trade_credit", "kills", "deaths",
    "assists", "seconds", "hits", "nearest_teammate_m", "after_s", "teammates_alive", "own",
    "enemy", "enemies_seen", "hold_s", "metres_min", "metres_max", "loadout", "remaining",
    "spike_left_s", "value", "enemies_affected", "teammates_hit", "teammate_died_affected", "sight_line_s",
    "sight_lines", "life_s", "radius_m", "waiting_s", "points", "before_s", "kills_with",
    "cleared_m2", "located", "held_back_s", "ability_pct", "ability_n"})
# A number written with a unit is held to answers of that kind: "20 m" must be a distance, never a time or a
# round that happens to be 20 (PR 132 review, finding 1).
_METRE_KEYS = frozenset({"metres", "nearest_teammate_m", "metres_min", "metres_max", "radius_m"})
_SECOND_KEYS = _TIME_KEYS | frozenset({"seconds", "after_s", "hold_s", "spike_left_s", "sight_line_s", "life_s",
                                       "waiting_s", "before_s", "held_back_s"})
# A util fact's landing area names where that cast landed, so it grounds the name like a timely `where`.
_AREA_KEYS = frozenset({"area", "landed_area"})
SEEN_SLACK_S = 1.0          # a distance to an enemy counts in a mistake if they were in view this close to it

_CLOCK = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})(?![\d:])")
_FIFTY = re.compile(r"(?<![\w/])50\s?/\s?50(?![\w/])")                 # "a 50/50" is a figure of speech
_ROUND = re.compile(r"(?<!\w)round\s+#?(\d+)(?!\.?\d)", re.IGNORECASE)
_ROUNDS = re.compile(r"(?<!\w)rounds\s+(\d+(?:\s*(?:,\s*(?:and\s+)?|and\s+|&\s*)\d+)*)(?!\.?\d)", re.IGNORECASE)
_TALLY = re.compile(r"(?<![\w.#])(\d+)\s+(?:times?|instances?|moments?|rounds?)(?!\w)", re.IGNORECASE)
_FIGURE = r"(\d+(?:\.\d+)?)"
_UNIT = r"(m²|m|metres?|meters?|s|secs?|seconds?)(?!\w)"
_UNIT_RANGE = re.compile(r"(?<![\w.#])" + _FIGURE + r"\s?(?:to|and|-|–)\s?" + _FIGURE + r"\s?" + _UNIT, re.IGNORECASE)
_UNIT_ONE = re.compile(r"(?<![\w.#])" + _FIGURE + r"\s?" + _UNIT, re.IGNORECASE)
# P4 review F1: a unit written against the digits ("5m", "3s", "2vs1") must not hide the number from the check.
_COUNT_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
_COUNT = r"(\d|one|two|three|four|five)"
_VERSUS = re.compile(r"(?<!\w)" + _COUNT + r"\s?-?\s?(?:versus|against|vs|v|on)\.?\s?-?\s?" + _COUNT + r"(?!\w)",
                     re.IGNORECASE)
_ORDINAL = re.compile(r"(?<![\w.#])\d+(?:st|nd|rd|th)(?!\w)", re.IGNORECASE)
_PERCENTILE = re.compile(r"(?<![\w.#])(?:(\d+(?:\.\d+)?)(?:st|nd|rd|th)?\s+percentile\b|"
                         r"percentile\s+(\d+(?:\.\d+)?)(?!\w))", re.IGNORECASE)
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_NUMBER = re.compile(r"(?<![\w.#])\d+(?:\.\d+)?(?!\.?\d|#)")
# A sign counts only where it is clearly a signed figure: at the start, after ( = : or "of/was/is/at/by/gained/lost".
# "alone -121.2 m" is a dash, not a sign.
_SIGNED = re.compile(r"(?:^|[(=:]\s?|(?<!\w)(?:of|was|is|at|by|gained|lost)\s)([+\-−])(\d+(?:\.\d+)?)(%?)(?!\d)",
                     re.IGNORECASE)
_NUMBER_WORDS = (r"zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|"
                 r"sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|"
                 r"hundred|thousand|dozen|half\s+a")
# Only measurements (a distance, a duration) must be written as figures. A spelled-out count ("two kills", "one
# round") passes unchecked: the owner would rather a loose point be published than an honest one refused.
_WORD_UNIT = re.compile(
    r"(?<!\w)(?:" + _NUMBER_WORDS + r")\s+(?:metres?|meters?|m|seconds?|secs?|s)(?!\w)", re.IGNORECASE)
_TAGGED = re.compile(r"[^\s,;:()\"'#]+#\w+")          # a name before the #: "#1 job" is not a player

# R11: compounds must win over their tokens; a trailing underscore denotes a reason prefix.
_ABILITY_REASONS = {
    "recon dart": ("recon",),
    "recon bolt": ("recon",),
    "camera dart": ("camera_dart",),
    "drone dart": ("drone_dart",),
    "haunt": ("haunt",),
    "recon": ("recon",),
    "knife": ("knife_",),
    "flash": ("skye_",),
    "drone": ("drone_dart", "tejo_drone"),
    "dart": ("drone_dart", "camera_dart"),
}
_ABILITY = re.compile(r"\b(?:" + "|".join(map(re.escape, _ABILITY_REASONS)) + r")\b", re.IGNORECASE)
_LOCATING = r"\b(?:locat\w*|reveal\w*|found|scann\w*|spotted)\b"
_ACTIVE_LOCATING = re.compile(_LOCATING, re.IGNORECASE)
_PASSIVE_LOCATING = re.compile(_LOCATING + r"\s+by\s+(?:(?:the|your|a)\s+)?$", re.IGNORECASE)
_PASSIVE_AUXILIARY = re.compile(r"\b(?:was|were|is|are|been|being)\s+(?:\w+\s+){0,2}$", re.IGNORECASE)
_ENEMY_OBJECT = re.compile(
    r"\s+(?P<articles>(?:(?:an?|the|your|whole|entire|other)\s+)*)"
    r"(?:(?P<count>one|two|three|four|five|\d+|both|all)\s+(?:of\s+)?(?:the\s+)?)?"
    r"(?P<object>(?:enemy\s+)?team|enem(?:y|ies)|players?|opponents?|someone|anyone|them|people|everyone|both|all)\b",
    re.IGNORECASE)
_AGENT_OBJECT = re.compile(r"\s+the\s+([\w/]+)\b", re.IGNORECASE)
_CLAUSE = re.compile(r"[.!?;,\n]+|\b(?:but|yet|however)\b|\s+(?:and|then)\s+", re.IGNORECASE)
_NEGATED = re.compile(r"\b(?:not|never|no\s+one|nobody|nothing|none|without|no\s+enem(?:y|ies))\b|n['\u2019]t\b",
                      re.IGNORECASE)


def _ability_object(text: str) -> tuple[int | None, str | None] | None:
    """The minimum count or named agent asserted by a locating verb's object."""
    enemy = _ENEMY_OBJECT.match(text)
    if enemy:
        count, obj = enemy["count"], enemy["object"].lower()
        if count:
            minimum = int(count) if count.isdigit() else {**_COUNT_WORDS, "both": 2, "all": 5}[count.lower()]
        elif (obj in ("team", "enemy team", "everyone", "all")
              or re.search(r"\b(?:whole|entire)\b", enemy["articles"], re.IGNORECASE)):
            minimum = 5
        elif obj in ("enemies", "players", "opponents", "people", "both"):
            minimum = 2
        else:
            minimum = None if obj == "them" else 1
        return minimum, None
    agent = _AGENT_OBJECT.match(text)
    if agent and (role_of(agent[1].title()) or role_of(agent[1].upper())):
        return None, agent[1].casefold()
    return None


def _ability_claims(text: str) -> dict[str, list[tuple[int | None, str | None]]]:
    """An ability locating enemies, retaining every count/target and local negation."""
    claims = {}
    for clause in _CLAUSE.split(text):
        for match in _ABILITY.finditer(clause):
            for verb in _ACTIVE_LOCATING.finditer(clause, match.end()):
                before = " ".join(clause[:verb.start()].split()[-3:])
                after = clause[verb.end():]
                obj = _ability_object(after)
                if not _NEGATED.search(before) and obj is not None:
                    claims.setdefault(match.group().lower(), []).append(obj)
            verb = _PASSIVE_LOCATING.search(clause[:match.start()])
            if (verb and _PASSIVE_AUXILIARY.search(clause[:verb.start()])
                    and not _NEGATED.search(" ".join(clause[:verb.start()].split()[-3:]))):
                claims.setdefault(match.group().lower(), []).append((None, None))
    return claims


def _has_ability_signal(entries: list[dict], ability: str, side: str, t: float, t1=None) -> list[dict]:
    """Cited location signals for this ability, side and moment (never exclusions)."""
    signals = []
    for entry in entries:
        if entry["cmd"] != "knew" or entry["result"].get("side") != side or not _in_moment(entry, t, t1):
            continue
        for signal in entry["result"].get("signals") or []:
            if signal.get("class") not in ("found", "roughly_placed"):
                continue
            when = signal.get("t")
            if (isinstance(when, bool) or not isinstance(when, (int, float))
                    or not t - KNEW_WINDOW_S <= when <= float(t1 if t1 is not None else t)):
                continue
            asked = entry["result"].get("t")
            if isinstance(asked, (int, float)) and when > asked:
                continue
            reason = signal.get("reason", "")
            if any(reason.startswith(r) if r.endswith("_") else reason == r for r in _ABILITY_REASONS[ability]):
                signals.append(signal)
    return signals


def _supports_ability_claim(signals: list[dict], claim: tuple[int | None, str | None], snap) -> bool:
    count, target = claim
    names = {s["name"] for s in signals if isinstance(s.get("name"), str) and s["name"].strip()}
    if not signals or (count is not None and len(names) < count):
        return False
    if target is None:
        return True
    for name in names:
        try:
            slot = snap.slot_of(name)
        except SnapshotError:
            continue
        if str(snap.context["players"][str(slot)].get("agent", "")).casefold() == target:
            return True
    return False


def _plain(value):
    """As the value reads after a trip through the log file."""
    return json.loads(json.dumps(value))


def trusted_log(log: dict[str, dict], snap, flags: dict[str, dict]) -> dict[str, dict]:
    """The log entries this process can reproduce. The log file lives where the model works, so it is not
    believed: a query entry counts only if asking again gives the same answer, and a flag entry only if it is
    the flag the runner logged under that id."""
    out = {}
    for log_id, entry in log.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("result"), dict):
            continue
        if not isinstance(entry.get("cmd"), str):
            continue
        if entry["cmd"] == "flag":
            # the whole entry must be the one the runner logged: the round is read from args, which are writable
            ours = {key: entry.get(key) for key in ("cmd", "args", "result")}
            good = log_id in flags and _plain(flags[log_id]) == ours
        else:
            try:
                good = _plain(query.answer(snap, entry["cmd"], entry.get("args"))) == entry["result"]
            except Exception:                       # a hostile line must make the entry untrusted, not crash
                good = False
        if good:
            out[log_id] = entry
    return out


class _Cited:
    """What the cited answers measured, by kind. `rounds`, `tallies` and the instance times in `seconds` are the
    point's own figures: they ground "round 7", "3 times" and "at 20 s", never a bare number or a distance."""

    def __init__(self):
        self.numbers: list[float] = []
        self.shares: list[float] = []
        self.times: list[float] = []
        self.metres: list[float] = []
        self.square_metres: list[float] = []
        self.percentiles: list[float] = []
        self.seconds: list[float] = []
        self.pairs: set[tuple[int, int]] = set()
        self.areas: set[tuple[tuple[str, ...], str, int, float | None, int]] = set()
        self.moments: dict[int, tuple[int, float, float]] = {}
        self.rounds: set[int] = set()
        self.tallies: set[int] = set()

    def merge(self, other: "_Cited") -> None:
        for name in ("numbers", "shares", "times", "metres", "square_metres", "percentiles", "seconds"):
            getattr(self, name).extend(getattr(other, name))
        self.pairs |= other.pairs
        self.areas |= other.areas
        self.rounds |= other.rounds
        self.tallies |= other.tallies
        self.moments.update(other.moments)


def _collect(value, key, cited: _Cited, source: tuple[str, int, float | None, int], hidden: frozenset) -> None:
    """`hidden`: players whose place this answer may not ground (an enemy the side could not see)."""
    if isinstance(value, bool):
        return
    if isinstance(value, (int, float)):
        if key in _MEASURED:
            cited.numbers.append(float(value))
        if key == "ability_pct":
            cited.percentiles.append(float(value))
        if key in _SHARE_KEYS:
            cited.shares.append(float(value))
        if key in _TIME_KEYS:
            cited.times.append(float(value))
        if key in _METRE_KEYS:
            cited.metres.append(float(value))
        if key == "cleared_m2":
            cited.square_metres.append(float(value))
        if key in _SECOND_KEYS:
            cited.seconds.append(float(value))
    elif isinstance(value, str):
        if key == "area":
            cited.areas.add(((value,), *source))
    elif isinstance(value, dict):
        if key in {"ability_pct", "ability_n"}:
            # Metric names label ranks and counts here, not areas or durations.
            for item in value.values():
                _collect(item, key, cited, source, hidden)
            return
        if key in _AREA_KEYS and isinstance(value.get("name"), str):
            path = value.get("path")
            names = tuple(name for name in path if isinstance(name, str)) if isinstance(path, list) else ()
            names = names or (value["name"],)
            also = value.get("also")
            if isinstance(also, list):
                names += tuple(name for name in also if isinstance(name, str))
            cited.areas.add((names, *source))
            return
        place_hidden = value.get("alive") is True and value.get("name") in hidden
        for k, item in value.items():
            if not (place_hidden and k == "area"):
                _collect(item, k, cited, source, hidden)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect(item, key, cited, source, hidden)


def _unseen_enemy(snap, n: int, side: str, name, t: float) -> bool:
    """True when `name` is a living enemy of `side` whom that side did not have in view around second t."""
    try:
        slot = snap.slot_of(name)
    except Exception:                               # noqa: BLE001 - not a player of this match: nothing to hide
        return False
    view = snap.view(n)
    if view.side(slot) == side or not view.alive(slot, t):
        return False
    knew = (snap.control(n) or {}).get("knew")
    if not knew:
        return False
    for moment in (t, max(0.0, t - SEEN_SLACK_S), min(view.t_end, t + SEEN_SLACK_S)):
        if any(e["slot"] == slot and e["in_view"] for e in knowledge.known_enemies(knew, side, moment, view)):
            return False
    return True


def _pairs(entry: dict) -> set[tuple[int, int]]:
    """The NvM counts an answer supports: the living players per side in a `where`, or a flag's alive_before."""
    result, out = entry["result"], set()
    if entry["cmd"] == "where":
        alive = {"A": 0, "B": 0}
        for p in result.get("players") or []:
            if p.get("alive") and p.get("side") in alive:
                alive[p["side"]] += 1
        out |= {(alive["A"], alive["B"]), (alive["B"], alive["A"])}
    for key in ("alive_before", "alive"):
        before = result.get(key)
        if isinstance(before, dict) and "own" in before and "enemy" in before:
            out |= {(before["own"], before["enemy"]), (before["enemy"], before["own"])}
    return out


def _round_of(entry: dict):
    """The round an entry is about: every query's and every flag's first argument."""
    try:
        return int(entry["args"][0])
    except (IndexError, KeyError, TypeError, ValueError, OverflowError):
        return None


def _in_moment(entry: dict, t: float, t1) -> bool:
    """P4 review F3: an answer asked for one second (where, distance, knew: a top-level `t`) is evidence only
    for an instance that second belongs to, from KNEW_WINDOW_S before it starts to its end. Flags and answers
    over a span (timeline, control) carry no single second and are tied to the round only."""
    asked = entry["result"].get("t")
    if entry.get("cmd") == "flag" or isinstance(asked, bool) or not isinstance(asked, (int, float)):
        return True
    return t - KNEW_WINDOW_S <= float(asked) <= float(t1 if t1 is not None else t)


def _matches(x: float, numbers: list[float], shares: list[float]) -> bool:
    # P4 review F2: the text's number carries no sign ("Impact of -250" reads as 250), so compare sizes.
    return (any(abs(x - abs(y)) < 0.051 or (float(x).is_integer() and round(abs(y)) == x) for y in numbers)
            or any(abs(y * 100 - x) < 0.51 for y in shares))          # a share of 0.5 may be written 50


def _strip_names(text: str, names: dict) -> str:
    """The text without this match's player names, full and without the tag, longest first, so a name with a
    space or a digit in it is not read as prose or as a number."""
    known = set()
    for name in names.values():
        if name:
            short = name.split("#")[0]
            # a name that is only digits is left in when written without its tag: it must not hide a number
            known |= {name} if short.strip().isdigit() else {name, short}
    for name in sorted((k for k in known if k.strip()), key=len, reverse=True):
        text = re.sub(r"(?<!\w)" + re.escape(name) + r"(?!\w)", " ", text, flags=re.IGNORECASE)
    return text


def _near(x: float, pool: list[float]) -> bool:
    return any(abs(x - abs(y)) < 0.051 or (float(x).is_integer() and round(abs(y)) == x) for y in pool)


def _grounded_areas(cited: _Cited, moment_index: int | None = None) -> set[str]:
    names = set()
    for path, cmd, n, asked, index in cited.areas:
        if moment_index is not None and index != moment_index:
            continue
        round_number, start, end = cited.moments[index]
        timely_where = (cmd == "where" and asked is not None and n == round_number
                        and start - AREA_WHERE_WINDOW_S <= asked <= end)
        if cmd in ("knew", "util_fact") or timely_where:
            names.update(path)
    return names


def _area_problems(text: str, grounded: set[str], area_names, improve: bool) -> list[str]:
    problems = []
    if area_names:
        # The view lists longer names first. One mention of Top Mid does not also mention Mid.
        patterns = []
        for area in area_names:
            escaped = re.escape(area)
            if re.fullmatch(r"[ABC](?: site)?", area, flags=re.IGNORECASE):
                site = re.escape(area[0])
                escaped = rf"(?i:{site}[ -]site|site[ -]{site})"
            patterns.append("(" + escaped + ")")
        mentioned = {area_names[match.lastindex - 1] for match in re.finditer(
            r"(?<![\w-])(?:" + "|".join(patterns) + r")(?![\w-])", text,
        )}
        for area in area_names:
            if area in mentioned and area not in grounded:
                problems.append(f"the area {area} is not in a cited answer"
                                + (" (an enemy's place counts only while your side could see them)" if improve else ""))
    return problems


def _gun_vocabulary(snap) -> dict[str, tuple[str, str | None]]:
    vocabulary = dict(_GUN_CATEGORIES)
    excluded = _ABILITY_GUN_NAMES | {"knife"}
    # These hearing-table firearms have no archetype row in guns.json yet.
    hearing_categories = {"operator": "sniper_rifle", "outlaw": "sniper_rifle", "compact pistol": "sidearm"}
    for name in _HEARING_GUNS:
        vocabulary.setdefault(name.casefold(), (name, hearing_categories.get(name.casefold())))
    for n in snap.round_numbers:
        for row in snap.view(n).blob.get("util") or []:
            name = row.get("gun")
            if row.get("k") != "shot" or not isinstance(name, str) or not name.strip():
                continue
            vocabulary.setdefault(name.casefold(), (name, None))
    return {name: value for name, value in vocabulary.items() if name not in excluded}


def _gun_problems(point, moments, improve: bool, snap, slot: int) -> list[str]:
    """R10: captions use their own fights; shared text may cite any instance's usable fights."""
    from app.replays.guns import is_close_range

    if not improve or not moments:
        return []
    vocabulary = _gun_vocabulary(snap)
    categories = _GUN_CLASS_WORDS
    claims = {**vocabulary, **{word: (word, category) for word, category in categories.items()}}
    ordinary_words = {"classic", "ghost", "judge", "guardian", "phantom", "marshal", "operator", "outlaw",
                      "stinger", "frenzy", "spectre", "sheriff", "bulldog", "bandit", "warden", "shorty"}
    names = re.compile(r"\b(?:" + "|".join(re.escape(name) for name in sorted(
        claims, key=len, reverse=True)) + r")\b", re.IGNORECASE)
    all_fights, texts = [], []
    for label, n, t, t1, side, caption, entries in moments:
        fights = []
        for entry in entries:
            result = entry["result"]
            is_fight = entry["cmd"] == "fight" or (
                entry["cmd"] == "flag" and result.get("kind") in _FIGHT_FLAGS)
            start = result.get("t0")
            if (is_fight and result.get("subject") == slot and type(start) in (int, float)
                    and start <= (t1 if t1 is not None else t)):
                fights.append(result)
        all_fights.extend(fights)
        texts.append((label, side, caption, fights))
    texts.extend((key, moments[0][4], str(point.get(key) or ""), all_fights) for key in ("title", "body"))

    def matches(value, gun):
        if not isinstance(value, str):
            return False
        if gun not in categories:
            return value.casefold() == gun
        canonical, category = vocabulary.get(value.casefold(), (value, None))
        if categories[gun] == "close_range":
            return is_close_range(canonical)
        return category is not None and category == categories[gun]

    problems = []
    for label, side, text, fights in texts:
        text = _strip_names(text, snap.names)
        for sentence in re.finditer(r"[^.!?\n]+", text):
            sentence = sentence.group()
            for match in names.finditer(sentence):
                gun = match.group().casefold()
                if gun in ordinary_words and not match.group()[0].isupper():
                    continue
                canonical, category = claims[gun]
                prefix = sentence[:match.start()].casefold()
                preceding = re.findall(r"\b\w+\b", prefix)
                own_words = preceding and (preceding[-1] == "your" or "you" in preceding[-3:])
                owners = list(re.finditer(r"\b(?:you|your)\b", prefix))
                ownership = prefix[owners[-1].end():] if owners else prefix
                # A stripped player's name still leaves its possessive suffix.
                enemy_owned = re.search(r"\b(?:their|his|her|its|enemy|enemies|opponents?)\b|['\u2019]s\b",
                                        ownership)
                if own_words and not enemy_owned and any(matches(f.get("my_gun"), gun) or matches(
                        (f.get("death") or {}).get("dropped_gun"), gun) for f in fights):
                    continue
                supported = False
                for fight in fights:
                    known = fight.get("known") or {}
                    # RV3-b: a held gun cannot reveal what killed the player; use tracker.gg's weapon.
                    lost = fight.get("won") is False or ("won" not in fight and fight.get("death") is not None)
                    killed_by = lost and matches(fight.get("kill_weapon"), gun)
                    # Knowledge at t0 describes enemy_gun, never a later held gun.
                    observed = matches(fight.get("enemy_gun"), gun) and known.get("how") in ("seen", "heard")
                    guessed = (known.get("how") == "econ_guess" and category == "sidearm"
                               and known.get("gun_class") == "sidearm" and _GUN_HEDGE.search(sentence))
                    if killed_by or observed or guessed:
                        supported = True
                        break
                if not supported:
                    problem = f"{label}: names the enemy's {canonical}, which side {side} had not seen or heard by then"
                    if problem not in problems:
                        problems.append(problem)
    return problems


def _held_at_death_problems(point, moments, snap, slot: int) -> list[str]:
    """Check non-firearm death claims; shared text uses all fights, captions only their moment."""
    pattern = re.compile(r"\b(?:with|had)\s+(?:your|the)\s+"
                         r"([^\s.!?]+(?:[ \t]+[^\s.!?]+){0,2}?)\s+out\b(?!\s+of\b)", re.IGNORECASE)

    firearms = set(_gun_vocabulary(snap)) | set(_GUN_CLASS_WORDS)

    def claims(text):
        items = []
        for sentence in re.findall(r"[^.!?\n]+", text):
            if not re.search(r"\b(?:died|dies|death|killed|dying)\b", sentence, re.IGNORECASE):
                continue
            items.extend(match.group(1).strip().casefold() for match in pattern.finditer(sentence)
                         if match.group(1).strip().casefold() not in firearms)
            if re.search(r"\bdied\s+unarmed\b|\bwith\s+nothing\s+in\s+your\s+hands\b", sentence, re.IGNORECASE):
                items.append("unarmed")
        return items

    def supported_items(entries):
        items = set()
        for entry in entries:
            fight = entry["result"]
            is_fight = entry["cmd"] == "fight" or (
                entry["cmd"] == "flag" and fight.get("kind") in _FIGHT_FLAGS)
            death = fight.get("death") or {}
            lost = fight.get("won") is False or ("won" not in fight and bool(death))
            item = death.get("out_at_death")
            if is_fight and fight.get("subject") == slot and lost and isinstance(item, str):
                items.add(item.casefold())
        return items

    shared = {item for key in ("title", "body") for item in claims(str(point.get(key) or ""))}
    supported = supported_items(entry for *_, entries in moments for entry in entries)
    problems = []
    for item in sorted(shared - supported):
        problems.append(f"title/body: held-at-death claim {item!r} has no cited lost fight "
                        "with that out_at_death in any cited round")
    for label, n, _, _, _, caption, entries in moments:
        supported = supported_items(entries)
        for item in sorted(set(claims(caption)) - supported):
            problems.append(f"{label}: held-at-death claim {item!r} has no cited lost fight "
                            f"with that out_at_death in round {n}")
    return problems


def _text_problems(text, cited: _Cited, names, area_names=(), improve: bool = False) -> list[str]:
    problems = _area_problems(text, _grounded_areas(cited), area_names, improve)
    numbers, shares, times, pairs = cited.numbers, cited.shares, cited.times, cited.pairs
    text = _strip_names(text, names)
    for token in _TAGGED.findall(text):
        problems.append(f"{token} is not a player of this match")
    text = _FIFTY.sub(" ", _TAGGED.sub(" ", text))
    for match in _CLOCK.finditer(text):
        seconds = int(match.group(1)) * 60 + int(match.group(2))
        if not any(abs(seconds - y) <= 1.0 for y in times):
            problems.append(f"the time {match.group(0)} is not within a second of any cited time")
    text = _CLOCK.sub(" ", text)
    for match in _VERSUS.finditer(text):
        counts = tuple(int(g) if g.isdigit() else _COUNT_WORDS[g.lower()] for g in match.groups())
        # "a 1v1" names a duel, the playbook's own word for it, not how many were alive
        if counts != (1, 1) and counts not in pairs:
            problems.append(f"the count {match.group(0)} matches no cited where answer or flag")
    text = _VERSUS.sub(" ", text)
    for match in _PERCENTILE.finditer(text):
        figure = next(g for g in match.groups() if g is not None)
        if not _near(float(figure), cited.percentiles):
            problems.append(f"the percentile {figure} is not an ability_pct in a cited answer")
    text = _PERCENTILE.sub(" ", text)
    text = _THOUSANDS.sub("", _ORDINAL.sub(" ", text))      # "2nd" is not a measurement; "12,000" is 12000
    # The point's own figures, each only in its own form: "round 7", "rounds 4, 9 and 15", "3 times".
    for match in list(_ROUND.finditer(text)) + list(_ROUNDS.finditer(text)):
        for digits in re.findall(r"\d+", match.group(1)):
            if int(digits) not in cited.rounds:
                problems.append(f"round {digits} is not the round of any instance of this point")
    text = _ROUNDS.sub(" ", _ROUND.sub(" ", text))
    text = _TALLY.sub(lambda m: " " if int(m.group(1)) in cited.tallies else m.group(0), text)

    def unit_problem(figure: str, unit: str) -> None:
        if unit.lower() == "m²":
            values, kind = cited.square_metres, "cleared area"
        elif unit.lower().startswith("m"):
            values, kind = cited.metres, "distance"
        else:
            values, kind = cited.seconds, "time or duration"
        if not _near(float(figure), values):
            problems.append(f"the number {figure} {unit} is not a {kind} in a cited answer")

    for match in _UNIT_RANGE.finditer(text):
        unit_problem(match.group(1), match.group(3))
        unit_problem(match.group(2), match.group(3))
    text = _UNIT_RANGE.sub(" ", text)
    for match in _UNIT_ONE.finditer(text):
        unit_problem(match.group(1), match.group(2))
    for match in _WORD_UNIT.finditer(text):
        problems.append(f"'{match.group(0)}': write the figure, so it can be checked against an answer")
    for match in _SIGNED.finditer(text):
        # Step 5b: "+250 Impact" must not ride on a cited -250; an explicit sign has to match a cited value's.
        negative, size = match.group(1) != "+", float(match.group(2))
        if match.group(3):                       # a signed percentage is a share, times 100
            agrees = any(abs(abs(y) * 100 - size) < 0.51 and (y < 0) == negative for y in shares)
        else:
            agrees = any((abs(abs(y) - size) < 0.051 or (size.is_integer() and round(abs(y)) == size))
                         and (y < 0) == negative for y in numbers)
        if not agrees:
            problems.append(f"the signed number {match.group(0)} has the opposite sign in every cited answer")
    text = _UNIT_ONE.sub(" ", text)                         # checked above, against answers of their own kind
    for match in _NUMBER.finditer(text):
        if not _matches(float(match.group(0)), numbers, shares):
            problems.append(f"the number {match.group(0)} is not a measured value in a cited answer")
    return problems


def shape_problems(point, snap, themes: tuple[str, ...]) -> list[str]:
    """What stops a point from being stored and shown at all, its evidence aside. The owner wants three points a
    side even when some are weak, so a point whose evidence fails after its repair is still published if it has
    none of these (app/coach/runner.py)."""
    if not isinstance(point, dict):
        return ["the point is not an object"]
    problems = []
    if point.get("polarity") not in POLARITIES:
        problems.append(f"polarity must be one of {POLARITIES}")
    if point.get("theme") not in themes:
        problems.append(f"theme {point.get('theme')!r} is not in the playbook's themes {themes}")
    for key in ("title", "body"):
        if not isinstance(point.get(key), str) or not point[key].strip():
            problems.append(f"{key} is empty")
    if isinstance(point.get("title"), str) and len(point["title"].strip()) > TITLE_MAX:
        problems.append(f"title is over {TITLE_MAX} characters")
    instances = point.get("instances")
    if not isinstance(instances, list) or not instances:
        return problems + ["the point has no instances"]
    captions = []
    for i, inst in enumerate(instances):
        label = f"instance {i + 1}"
        if not isinstance(inst, dict):
            problems.append(f"{label} is not an object")
            continue
        captions.append(str(inst.get("caption") or ""))
        n = inst.get("round")
        if isinstance(n, bool) or not isinstance(n, int) or n not in snap.round_numbers:
            problems.append(f"{label}: round {n!r} is not a round of this match")
            continue
        end = snap.view(n).t_end
        spans = [inst.get("t")] + ([inst["t1"]] if inst.get("t1") is not None else [])
        if any(not isinstance(v, (int, float)) or isinstance(v, bool) or not 0 <= v <= end for v in spans):
            problems.append(f"{label}: a time is outside round {n} (0 to {end})")
    text = " ".join([str(point.get("title") or ""), str(point.get("body") or "")] + captions)
    if len(text) > BODY_MAX:
        problems.append(f"the text is over {BODY_MAX} characters")
    return problems


def _check_instances(point: dict, items: list, log: dict[str, dict], snap, slot: int):
    """The per-instance rules for `items`, a list of (global_index, instance). The index labels the instance
    and keys its moment, so a trend can check one match's instances apart from the rest. Returns (problems,
    cited, moments, round_evidence, per_instance); per_instance[index] holds only that instance's own answers."""
    problems = []
    polarity = point.get("polarity")
    cited = _Cited()
    cited.tallies.add(len(items))
    per_instance: dict[int, _Cited] = {}
    round_evidence = {}
    moments = []
    for i, inst in items:
        label = f"instance {i + 1}"
        if not isinstance(inst, dict):
            problems.append(f"{label} is not an object")
            continue
        caption = str(inst.get("caption") or "")
        n, t = inst.get("round"), inst.get("t")
        if isinstance(n, bool) or not isinstance(n, int):
            problems.append(f"{label}: round must be a whole number, got {n!r}")
            continue
        if n not in snap.round_numbers:
            problems.append(f"{label}: round {n} is not in this match")
            continue
        end = snap.view(n).t_end
        spans = [t] + ([inst["t1"]] if inst.get("t1") is not None else [])
        if any(not isinstance(v, (int, float)) or isinstance(v, bool) or not 0 <= v <= end for v in spans):
            problems.append(f"{label}: a time is outside round {n} (0 to {end})")
            continue
        if len(spans) > 1 and not t <= spans[1] <= t + SPAN_MAX_S:
            problems.append(f"{label}: t1 must be within {SPAN_MAX_S:g} s after t")
            continue
        own = _Cited()
        own.rounds.add(n)
        own.moments[i] = (n, t, spans[-1])
        own.times.extend(float(v) for v in spans)          # "0:20"
        own.seconds.extend(float(v) for v in spans)        # "at 20 s", "from 20 to 25 s": never a bare number
        side = snap.view(n).side(slot)
        guarded = polarity == "improve" and "team_knowledge" not in snap.gaps(n)
        ids = inst.get("evidence")
        if not isinstance(ids, list) or any(not isinstance(log_id, str) for log_id in ids):
            problems.append(f"{label}: evidence must be a list of log ids")
            ids = []
        elif not ids:
            problems.append(f"{label}: cites no evidence")
        entries = []
        for log_id in ids:
            entry = log.get(log_id)
            if entry is None:
                problems.append(f"{label}: {log_id} is not in this run's log, or its answer could not be reproduced")
            elif "error" in entry["result"]:
                problems.append(f"{label}: {log_id} is an error answer, not evidence")
            elif _round_of(entry) != n:
                problems.append(f"{label}: {log_id} is about round {_round_of(entry)}, not round {n}")
            elif not _in_moment(entry, t, inst.get("t1")):
                problems.append(f"{label}: {log_id} was asked for second {entry['result']['t']}, outside this "
                                f"moment ({max(0.0, t - KNEW_WINDOW_S)} to {inst.get('t1') or t})")
            else:
                entries.append(entry)
                result, hidden = entry["result"], frozenset()
                # A mistake is judged on what the side could know: an enemy they could not see grounds no
                # distance and no place (PR 132 review, finding 3). `knew` gives their last sighting instead.
                if guarded and entry["cmd"] == "distance" and "metres" in result:
                    unseen = [name for name in (result.get("a"), result.get("b"))
                              if _unseen_enemy(snap, n, side, name, float(result["t"]))]
                    if unseen:
                        problems.append(f"{label}: {log_id} measures to {unseen[0]}, whom side {side} could not "
                                        f"see at {result['t']}; a mistake cannot rest on it")
                        continue
                if guarded and entry["cmd"] == "where":
                    hidden = frozenset(p.get("name") for p in result.get("players") or [] if isinstance(p, dict)
                                       and _unseen_enemy(snap, n, side, p.get("name"), float(result["t"])))
                asked = result.get("t")
                cmd = entry["cmd"]
                if cmd == "flag":
                    if result.get("kind") == "util_fact":
                        cmd = "util_fact"
                    elif result.get("kind") in _FIGHT_FLAGS:
                        cmd = "fight_fact"
                # A one-shot victim is still alive at the geometry time just before the kill.
                # Keep gun knowledge and counts usable when the enemy's distance was unseen.
                if (guarded and cmd in ("fight", "fight_fact") and "metres" in result and "g" in result
                        and _unseen_enemy(snap, n, side, result.get("enemy"), float(result["g"]))):
                    result = {key: value for key, value in result.items() if key != "metres"}
                source = (cmd, n, asked if type(asked) in (int, float) else None, i)
                _collect(result, None, own, source, hidden)
                own.pairs |= _pairs(entry)
        cited.merge(own)
        cited.tallies.add(len(cited.rounds))
        per_instance[i] = own
        round_evidence.setdefault(n, []).extend(entries)
        moments.append((label, n, t, inst.get("t1"), side, caption, entries))
        if polarity == "improve":
            if "team_knowledge" in snap.gaps(n):
                if NO_KNOWLEDGE_NOTE not in caption.lower():
                    problems.append(f"{label}: round {n} has no team-knowledge data; the caption must say "
                                    f"'({NO_KNOWLEDGE_NOTE})'")
            else:
                if not any(e["cmd"] == "knew" and "enemies" in e["result"] and e["result"].get("side") == side
                           and t - KNEW_WINDOW_S <= float(e["result"]["t"]) <= t for e in entries):
                    problems.append(f"{label}: a mistake must cite a knew answer for side {side} in round {n}, "
                                    f"asked for a time from {max(0.0, t - KNEW_WINDOW_S)} to {t}")
    return problems, cited, moments, round_evidence, per_instance


def _ability_problems(point, moments, round_evidence, snap, shared: bool = True, captions: bool = True) -> list[str]:
    """Title/body claims apply to each moment; captions apply only to their own instance."""
    claims = _ability_claims("\n".join([str(point.get("title") or ""), str(point.get("body") or "")])) if shared else {}
    problems = []
    for label, n, t, t1, side, caption, entries in moments:
        caption_claims = _ability_claims(caption) if captions else {}
        for ability in sorted(claims.keys() | caption_claims.keys()):
            supported = True
            for requirements, evidence in ((claims.get(ability, []), round_evidence[n]),
                                            (caption_claims.get(ability, []), entries)):
                if requirements:
                    signals = _has_ability_signal(evidence, ability, side, t, t1)
                    if not all(_supports_ability_claim(signals, claim, snap) for claim in requirements):
                        supported = False
                        break
            if not supported:
                problems.append(f"{label}: says {ability} located enemies in round {n}, "
                                "but no cited knew signal shows it")
    return problems


def _check_shared_claims(point, moments, round_evidence, snap, slot: int) -> list[str]:
    """What the title and body claim, per moment: abilities, guns, the item held at death."""
    improve = point.get("polarity") == "improve"
    return (_ability_problems(point, moments, round_evidence, snap, captions=False)
            + _gun_problems(point, moments, improve, snap, slot)
            + _held_at_death_problems(point, moments, snap, slot))


def _check_caption_claims(moments, round_evidence, snap) -> list[str]:
    """What each caption claims about abilities, against its own instance's answers only."""
    return _ability_problems({}, moments, round_evidence, snap, shared=False)


def check_point(point: dict, log: dict[str, dict], snap, themes: tuple[str, ...], slot: int) -> list[str]:
    if not isinstance(point, dict):
        return ["the point is not an object"]
    problems = []
    polarity = point.get("polarity")
    if polarity not in POLARITIES:
        problems.append(f"polarity must be one of {POLARITIES}")
    if point.get("theme") not in themes:
        problems.append(f"theme {point.get('theme')!r} is not in the playbook's themes {themes}")
    for key in ("title", "body"):
        if not isinstance(point.get(key), str) or not point[key].strip():
            problems.append(f"{key} is empty")
    if isinstance(point.get("title"), str) and len(point["title"].strip()) > TITLE_MAX:
        problems.append(f"title is over {TITLE_MAX} characters")
    instances = point.get("instances") if isinstance(point.get("instances"), list) else []
    if not instances:
        problems.append("the point has no instances")
    found, cited, moments, round_evidence, _ = _check_instances(point, list(enumerate(instances)), log, snap, slot)
    problems += found
    captions = [str(inst.get("caption") or "") for inst in instances if isinstance(inst, dict)]
    text = " ".join([str(point.get("title") or ""), str(point.get("body") or "")] + captions)
    if len(text) > BODY_MAX:
        return problems + [f"the text is over {BODY_MAX} characters"]
    # Title/body claims apply to each moment; captions apply only to their own instance.
    problems += _ability_problems(point, moments, round_evidence, snap)
    area_names = snap.view(snap.round_numbers[0]).area_names() if snap.round_numbers else []
    improve = polarity == "improve"
    point_text = " ".join(str(point.get(key) or "") for key in ("title", "body"))
    problems += _area_problems(point_text, _grounded_areas(cited), area_names, improve)
    for i, inst in enumerate(instances):
        if isinstance(inst, dict):
            problems += _area_problems(str(inst.get("caption") or ""), _grounded_areas(cited, i), area_names, improve)
    problems += _gun_problems(point, moments, improve, snap, slot)
    problems += _held_at_death_problems(point, moments, snap, slot)
    return problems + _text_problems(text, cited, snap.names)


_TREND_POLARITIES = ("good", "improve", "changed")
_SMALL = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
          "nine": 9, "ten": 10}
_SMALL_NUMBER = r"(\d+|" + "|".join(_SMALL) + r")"
_OF_MATCHES = re.compile(r"(?<![\w.#])" + _SMALL_NUMBER + r"\s+(?:of|out\s+of)\s+(?:the\s+)?" + _SMALL_NUMBER
                         + r"\s+matches(?!\w)", re.IGNORECASE)
_ALL_MATCHES = re.compile(r"(?<![\w.#])(?:across\s+)?all\s+(?:of\s+)?(?:the\s+)?" + _SMALL_NUMBER + r"\s+matches(?!\w)",
                          re.IGNORECASE)
_IN_MATCHES = re.compile(r"(?<![\w.#])in\s+" + _SMALL_NUMBER + r"\s+matches(?!\w)", re.IGNORECASE)
_N_MATCHES = re.compile(r"(?<![\w.#])(?:(?:over|across)\s+)?" + _SMALL_NUMBER + r"\s+matches(?!\w)", re.IGNORECASE)
# "match 3", "matches 1, 2 and 5", "matches 1-3", "match 1 to match 5": a reference to a match by its number
_REF_SEP = r"(?:\s*,\s*(?:and\s+)?|\s+and\s+|\s+to\s+|\s*[-–]\s*)"
_MATCH_REF = re.compile(r"(?<![\w.#])(?:matches\s+#?\d+(?!\.\d)(?:" + _REF_SEP + r"#?\d+(?!\.\d))*"
                        r"|match\s+#?\d+(?!\.\d)(?:" + _REF_SEP + r"match(?:es)?\s+#?\d+(?!\.\d))*)", re.IGNORECASE)
_MOMENTS = re.compile(r"(?<![\w.#])" + _SMALL_NUMBER + r"\s+moments?(?!\w)", re.IGNORECASE)
TREND_MIN_MATCHES = 3


def _small(word: str) -> int:
    return int(word) if word.isdigit() else _SMALL[word.lower()]


def _count_problems(text: str, k: int, m: int, n: int, own: int | None = None) -> tuple[list[str], str]:
    """The text's own counts, checked against the trend: "<a> of|out of [the] <b> matches" (a = K, b = n),
    "all <b> matches" (b = n and K = n), "in <a> matches" and a bare "<a> matches" (a = K), "<a> moments"
    (a = M), and a reference to a match by number ("match 3": from 1 to n, and in a caption `own`, the
    instance's own match). Each phrase is replaced by a space so the number check never sees it."""
    problems = []

    def all_matches(found):
        if _small(found.group(1)) != n or k != n:
            problems.append(f"the count '{found.group(0)}' is wrong: the trend is in {k} of {n} matches")
        return " "

    def bare_matches(found):
        if _small(found.group(1)) != k:
            problems.append(f"the count '{found.group(0)}' is wrong: the trend is in {k} matches")
        return " "

    def reference(found):
        for digits in re.findall(r"\d+", found.group(0)):
            if not 1 <= int(digits) <= n:
                problems.append(f"match {int(digits)} is not one of the {n} matches")
            elif own is not None and int(digits) != own:
                problems.append(f"match {int(digits)} is not this moment's own match, which is match {own}")
        return " "

    def of_matches(found):
        a, b = _small(found.group(1)), _small(found.group(2))
        if a != k or b != n:
            problems.append(f"the count '{found.group(0)}' is wrong: the trend is in {k} of {n} matches")
        return " "

    def in_matches(found):
        if _small(found.group(1)) != k:
            problems.append(f"the count '{found.group(0)}' is wrong: the trend is in {k} matches")
        return " "

    def moments(found):
        if _small(found.group(1)) != m:
            problems.append(f"the count '{found.group(0)}' is wrong: the trend has {m} moments")
        return " "

    text = _OF_MATCHES.sub(of_matches, text)
    text = _ALL_MATCHES.sub(all_matches, text)
    text = _IN_MATCHES.sub(in_matches, text)
    text = _N_MATCHES.sub(bare_matches, text)
    text = _MATCH_REF.sub(reference, text)
    return problems, _MOMENTS.sub(moments, text)


def _bare_number_problems(text: str, values: list[float], names: dict) -> tuple[list[str], str]:
    """A changed trend's bare numbers are checked against the measure's per-match values only, then removed.
    A figure with a unit, a time, a round, a count like 2v1 or a percentile is left for `_text_problems`."""
    text = _strip_names(text, names)
    protected = []
    for pattern in (_UNIT_RANGE, _UNIT_ONE, _CLOCK, _VERSUS, _ORDINAL, _PERCENTILE, _ROUND, _ROUNDS, _FIFTY, _TAGGED):
        protected += [found.span() for found in pattern.finditer(text)]
    problems, out, last = [], [], 0
    for found in _NUMBER.finditer(text):
        start, end = found.span()
        if any(a <= start < b for a, b in protected):
            continue
        out.append(text[last:start])
        last = end
        if not any(abs(float(found.group(0)) - v) < 0.051 for v in values):
            problems.append(f"the number {found.group(0)} is not the measure's value in any match")
    out.append(text[last:])
    return problems, " ".join(out) if len(out) > 1 else text


def _cite_problems(ids, k_expected, n: int, logs: dict, label: str, strip: bool):
    """Parse each cited id; returns (problems, raw ids that belong to match k_expected, or all when None)."""
    from app.coach import trends

    problems, raw = [], []
    for log_id in ids:
        parsed = trends.parse_cite(log_id)
        if parsed is None:
            problems.append(f"{label}: {log_id!r} is not a cited id like m1-q3")
        elif not 1 <= parsed[0] <= n:
            problems.append(f"{label}: {log_id} is from match {parsed[0]}, which is not one of the {n} matches")
        elif k_expected is not None and parsed[0] != k_expected:
            problems.append(f"{label}: {log_id} is from match {parsed[0]}, not match {k_expected}")
        elif parsed[1] not in logs.get(parsed[0], {}):
            problems.append(f"{label}: {log_id} is not in match {parsed[0]}'s log, or its answer could not be "
                            "reproduced")
        else:
            raw.append(parsed[1])
    return problems, raw


def _direction_problems(direction, sign: int, values: list) -> list[str]:
    """Better or worse is the newer half's mean against the older half's (an odd N's middle match is in neither)."""
    half = len(values) // 2
    older, newer = values[:half], values[len(values) - half:]
    if not older:
        return []
    old_mean, new_mean = sum(older) / len(older), sum(newer) / len(newer)
    if old_mean == new_mean:
        return [f"no change: older mean {old_mean:g}, newer mean {new_mean:g}"]
    actual = "better" if (new_mean - old_mean) * sign > 0 else "worse"
    if direction in ("better", "worse") and direction != actual:
        return [f"the figures say {actual}, not {direction}: older mean {old_mean:g}, newer mean {new_mean:g}"]
    return []


def check_trend(trend: dict, runs: dict, logs: dict, themes: tuple[str, ...], n: int) -> list[str]:
    """A trend across n matches: `runs[k]` is the match's MatchRun, `logs[k]` its trusted log. Every instance is
    held to the single-match rules against its own match, text to the union of what the trend cites."""
    from app.coach import trends

    if not isinstance(trend, dict):
        return ["the trend is not an object"]
    problems = []

    def add(found):
        for problem in found:
            if problem not in problems:
                problems.append(problem)

    def cited_ids(k, found):
        """The single-match rules name a log id as q5; the model cited it as m<k>-q5, and must reply in that form."""
        return [re.sub(r"(?<![\w-])q(\d+)\b", rf"{trends.cite(k, 'q')}\1", p) for p in found]

    polarity = trend.get("polarity")
    changed = polarity == "changed"
    if polarity not in _TREND_POLARITIES:
        problems.append(f"polarity must be one of {_TREND_POLARITIES}")
    if changed:
        if trend.get("direction") not in ("better", "worse"):
            problems.append("a changed trend needs a direction, better or worse")
    elif "direction" in trend:
        problems.append("only a changed trend has a direction")
    if trend.get("theme") not in themes:
        problems.append(f"theme {trend.get('theme')!r} is not in the playbook's themes {themes}")
    for key in ("title", "body"):
        if not isinstance(trend.get(key), str) or not trend[key].strip():
            problems.append(f"{key} is empty")
    if isinstance(trend.get("title"), str) and len(trend["title"].strip()) > TITLE_MAX:
        problems.append(f"title is over {TITLE_MAX} characters")
    instances = trend.get("instances") if isinstance(trend.get("instances"), list) else []
    if not instances:
        problems.append("the trend has no instances")

    # Which match each instance belongs to, and its evidence with the match prefix taken off.
    by_match: dict[int, list] = {}
    captions, instance_match = {}, {}
    for i, inst in enumerate(instances):
        label = f"instance {i + 1}"
        if not isinstance(inst, dict):
            problems.append(f"{label} is not an object")
            continue
        captions[i] = str(inst.get("caption") or "")
        k = inst.get("match")
        if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= n or k not in runs:
            problems.append(f"{label}: match must be a whole number from 1 to {n}, got {k!r}")
            continue
        ids = inst.get("evidence")
        if not isinstance(ids, list) or any(not isinstance(log_id, str) for log_id in ids):
            problems.append(f"{label}: evidence must be a list of log ids")
            raw = []
        else:
            found, raw = _cite_problems(ids, k, n, logs, label, True)
            problems += found
            if not ids:
                problems.append(f"{label}: cites no evidence")
        instance_match[i] = k
        by_match.setdefault(k, []).append((i,{key: value for key, value in inst.items() if key != "match"}
                                           | {"evidence": raw}))
    matches = sorted(by_match)
    K, M = len(matches), sum(len(items) for items in by_match.values())

    improve = polarity == "improve" or (changed and trend.get("direction") == "worse")
    point = {**trend, "polarity": "improve" if improve else "good"}
    merged, per_instance, instance_names, instance_areas = _Cited(), {}, {}, {}
    all_names: dict = {}
    all_areas: list[str] = []
    pooled = []
    for k in matches:
        run, log = runs[k], logs.get(k, {})
        found, cited, moments, round_evidence, own = _check_instances(point, by_match[k], log, run.snap, run.slot)
        add(cited_ids(k, found))
        merged.merge(cited)
        per_instance.update(own)
        area_names = run.snap.view(run.snap.round_numbers[0]).area_names() if run.snap.round_numbers else []
        for i, _ in by_match[k]:
            instance_names[i], instance_areas[i] = run.snap.names, area_names
        all_names.update({(k, slot): name for slot, name in run.snap.names.items()})
        all_areas += [area for area in area_names if area not in all_areas]
        shared = _check_shared_claims(point, moments, round_evidence, run.snap, run.slot)
        add(cited_ids(k, [p for p in shared if not p.startswith(("title", "body"))]))
        # the claim itself is the key: a message's per-match detail (the side) must not tell matches apart
        pooled.append({re.sub(r"which side \w+ had", "which your side had", p)
                       for p in shared if p.startswith(("title", "body"))})
        add(cited_ids(k, _check_caption_claims(moments, round_evidence, run.snap)))
    if pooled:
        add(sorted(set.intersection(*pooled)))              # a shared claim fails only if no match supports it
    all_areas.sort(key=len, reverse=True)

    text = " ".join([str(trend.get("title") or ""), str(trend.get("body") or "")] + list(captions.values()))
    if len(text) > BODY_MAX:
        return problems + [f"the text is over {BODY_MAX} characters"]

    evidence = trend.get("evidence")
    counts_ids: dict[int, dict] = {}
    if evidence is not None:
        if not isinstance(evidence, list) or any(not isinstance(log_id, str) for log_id in evidence):
            problems.append("evidence must be a list of log ids")
        else:
            found, _ = _cite_problems(evidence, None, n, logs, "evidence", False)
            problems += found
            for log_id in evidence:
                parsed = trends.parse_cite(log_id)
                entry = logs.get(parsed[0], {}).get(parsed[1]) if parsed and 1 <= parsed[0] <= n else None
                if entry and entry["cmd"] == "flag" and entry["result"].get("kind") == "match_counts" \
                        and entry["result"].get("match") == parsed[0]:
                    counts_ids[parsed[0]] = entry["result"]

    title_body = " ".join(str(trend.get(key) or "") for key in ("title", "body"))
    found, title_body = _count_problems(title_body, K, M, n)
    add(found)
    if changed:
        if K < 2:
            problems.append(f"a changed trend needs instances in at least 2 matches, got {K}")
        measure = trend.get("measure")
        values = []
        if measure not in trends.MEASURES:
            problems.append(f"measure {measure!r} is not one of the per-match counts {trends.MEASURES}")
        elif measure not in trends.MEASURE_SIGN:
            problems.append(f"{measure} has no better or worse direction; pick a measure from "
                            f"{tuple(trends.MEASURE_SIGN)}")
        else:
            for k in range(1, n + 1):
                value = counts_ids.get(k, {}).get(measure)
                if k not in counts_ids or isinstance(value, bool) or not isinstance(value, (int, float)):
                    problems.append(f"the evidence is missing the counts of match {k}")
                else:
                    values.append(value)
            if len(values) == n:
                trend["measure_values"] = values
                add(_direction_problems(trend.get("direction"), trends.MEASURE_SIGN[measure], values))
        found, title_body = _bare_number_problems(title_body, [float(v) for v in values], all_names)
        add(found)
    elif K < TREND_MIN_MATCHES:
        problems.append(f"seen in only {K} matches; a trend needs {TREND_MIN_MATCHES}")
    add(_text_problems(title_body, merged, all_names, all_areas, improve))
    for i, caption in captions.items():
        if i not in per_instance:
            continue
        found, rest = _count_problems(caption, K, M, n, instance_match[i])
        add(f"instance {i + 1} caption: {p}" for p in found + _text_problems(
            rest, per_instance[i], instance_names[i], instance_areas[i], improve))
    return problems
