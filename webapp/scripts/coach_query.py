"""One coach question about a round, answered from a local snapshot and logged. No database, no network.

    $PY scripts/coach_query.py --run <dir> where <round> <t>
    $PY scripts/coach_query.py --run <dir> knew <round> <t> <A|B|player>
    $PY scripts/coach_query.py --run <dir> distance <round> <t> <player> <player>
    $PY scripts/coach_query.py --run <dir> control <round> <t0> <t1> "<area>"
    $PY scripts/coach_query.py --run <dir> timeline <round> [<t0> <t1>]
    $PY scripts/coach_query.py --run <dir> impact <round> <player>

<dir> holds the snapshot and receives <dir>/log.jsonl. Prints JSON with the call's log id. Times are seconds into
the round. Always exits 0: an error is an answer (`{"id", "error"}`), so the caller reads it instead of retrying
blind."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

WEBAPP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WEBAPP_ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run", required=True, type=Path, action="append")
    parser.add_argument("--trend", action="store_true",
                        help="a trend run: the first word after -- is the match number k, then the command")
    parser.add_argument("command")
    parser.add_argument("args", nargs="*")
    args = parser.parse_args()
    if len(args.run) != 1:
        print("refused: --run may be given only once", file=sys.stderr)
        return 2
    args.run = args.run[0]
    from app.coach import query, snapfile as snapshot

    if args.trend:
        print(json.dumps(_trend(args.run, args.command, args.args, query, snapshot)))
        return 0
    print(json.dumps(query.run(snapshot.load(args.run), args.run, args.command, args.args)))
    return 0


def _trend(run: Path, word: str, rest: list[str], query, snapshot) -> dict:
    """`./q <k> <command> <args...>`: match k's own snapshot and log, the answer's id prefixed `m<k>-`.
    `./q <k> round <n>` reads the round from the match's brief.json: not logged, not evidence."""
    from app.coach import trends

    if not (word.isascii() and word.isdigit() and int(word) >= 1):
        return {"error": f"the match number must be a whole number from 1, not {word!r}"}
    k = int(word)
    directory = run / trends.MATCHES_DIR / str(k)
    if not (directory / snapshot.FILE).exists():
        return {"error": f"there is no match {k} in this run"}
    if not rest:
        return {"error": f"give a command after the match number: ./q {k} <command> <args>"}
    command, command_args = rest[0], rest[1:]
    if command == "round":
        if len(command_args) != 1 or not (command_args[0].isascii() and command_args[0].isdigit()):
            return {"error": f"wrong arguments for round: {command_args}. Use ./q {k} round <number>"}
        brief = json.loads((directory / trends.BRIEF_FILE).read_text(encoding="utf-8"))
        for entry in brief["rounds"]:
            if entry["round"] == int(command_args[0]):
                return entry
        return {"error": f"round {command_args[0]} is not in match {k}"}
    answer = query.run(snapshot.load(directory), directory, command, command_args)
    return {**answer, "id": trends.cite(k, answer["id"])}


if __name__ == "__main__":
    raise SystemExit(main())
