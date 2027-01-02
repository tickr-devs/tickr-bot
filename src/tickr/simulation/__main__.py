"""`python -m tickr.simulation import`: day files for the history simulation (importer.py)."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from tickr import config
from tickr.research.errors import ResearchError
from tickr.research.sealed import check_command
from tickr.simulation.errors import SimulationRefused
from tickr.simulation.importer import Inputs, import_days
from tickr.simulation.settings import load_settings

TOOL = "simulation"
# Every step of the parser; each is named in one [sealed] list of config/research.toml.
COMMANDS = frozenset({f"{TOOL} import"})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m tickr.simulation")
    parser.add_argument("--config", type=Path, default=Path("config/bot.toml"),
                        help="bot.toml; simulation.toml is read from beside it")
    steps = parser.add_subparsers(dest="step", required=True)
    step = steps.add_parser("import", help="build day files from whole-market minute files")
    for name in ("bars", "splits", "types", "out"):
        step.add_argument(f"--{name}", type=Path, required=True)
    step.add_argument("--from", dest="first", type=date.fromisoformat, required=True)
    step.add_argument("--to", dest="last", type=date.fromisoformat, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        check_command(f"{TOOL} {args.step}", COMMANDS)
        settings = load_settings(config.beside(args.config, None, "simulation.toml"))
        wrote = import_days(settings, Inputs(args.bars, args.splits, args.types), args.first,
                            args.last, args.out, lambda line: print(line, flush=True))
    except (SimulationRefused, ResearchError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(f"wrote {wrote} day files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
