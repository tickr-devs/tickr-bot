"""`python -m tickr.simulation import`: day files for the history simulation (importer.py).
`python -m tickr.simulation run`: the results of one set of rules, day by day (store.py)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from tickr import config
from tickr.research.errors import ResearchError
from tickr.research.sealed import check_command, refuse_sealed
from tickr.simulation.days import list_days
from tickr.simulation.errors import SimulationRefused
from tickr.simulation.importer import Inputs, import_days
from tickr.simulation.rules import RuleBook, load_book, parse_rules
from tickr.simulation.settings import Settings, load_settings
from tickr.simulation.store import ResultStore, simulate

TOOL = "simulation"
# Every step of the parser; each is named in one [sealed] list of config/research.toml.
COMMANDS = frozenset({f"{TOOL} import", f"{TOOL} run"})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m tickr.simulation")
    parser.add_argument("--config", type=Path, default=Path("config/bot.toml"),
                        help="bot.toml; simulation.toml and simulation-rules.toml are read from "
                             "beside it")
    steps = parser.add_subparsers(dest="step", required=True)
    step = steps.add_parser("import", help="build day files from whole-market minute files")
    for name in ("bars", "splits", "types", "out"):
        step.add_argument(f"--{name}", type=Path, required=True)
    _range(step)
    step = steps.add_parser("run", help="simulate the day files of a range that have no result")
    for name in ("days", "results", "rules"):
        step.add_argument(f"--{name}", type=Path, required=True,
                          **({"help": "a JSON file (rules.py)"} if name == "rules" else {}))
    _range(step)
    return parser


def _range(step: argparse.ArgumentParser) -> None:
    step.add_argument("--from", dest="first", type=date.fromisoformat, required=True)
    step.add_argument("--to", dest="last", type=date.fromisoformat, required=True)


def _run(args: argparse.Namespace, settings: Settings, book: RuleBook) -> int:
    try:
        raw = json.loads(args.rules.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise SimulationRefused("rules_invalid", type(exc).__name__) from exc
    rules = parse_rules(raw, book)
    if args.first > args.last:
        raise SimulationRefused("range_invalid", f"{args.first}..{args.last}")
    refuse_sealed("--from..--to", first=args.first, last=args.last)
    wanted = [d for d in list_days(args.days) if args.first <= d <= args.last]
    if not wanted:
        raise SimulationRefused("day_missing", f"{args.first}..{args.last}")
    store = ResultStore(args.results, settings.runs.results_mb)
    return simulate(args.days, store, rules, book, wanted)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        check_command(f"{TOOL} {args.step}", COMMANDS)
        settings = load_settings(config.beside(args.config, None, "simulation.toml"))
        if args.step == "run":
            book = load_book(config.beside(args.config, None, "simulation-rules.toml"))
            print(f"simulated {_run(args, settings, book)} days")
            return 0
        wrote = import_days(settings.days, Inputs(args.bars, args.splits, args.types), args.first,
                            args.last, args.out, lambda line: print(line, flush=True))
    except (SimulationRefused, ResearchError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(f"wrote {wrote} day files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
