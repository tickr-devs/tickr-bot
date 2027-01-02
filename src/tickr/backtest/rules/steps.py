"""`python -m tickr.backtest rules-import`: day files for the backtest of rules (importer.py).
`python -m tickr.backtest rules-run`: the results of one set of rules, day by day (store.py).
`python -m tickr.backtest rules-assistant`: answers the questions to the AI until stopped
(assistant.py)."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
from datetime import date
from pathlib import Path
from typing import Any

from tickr import config
from tickr.backtest.days import list_days
from tickr.backtest.errors import BacktestRefused
from tickr.backtest.rules.book import RuleBook, load_book, parse_rules
from tickr.backtest.rules.importer import Inputs, import_days
from tickr.backtest.rules.settings import Settings, load_settings
from tickr.backtest.rules.store import ResultStore, backtest
from tickr.research.errors import ResearchError
from tickr.research.sealed import refuse_sealed

IMPORT, RUN, ASSISTANT = "rules-import", "rules-run", "rules-assistant"
STEPS = (IMPORT, RUN, ASSISTANT)


def add_steps(steps: Any) -> None:
    """Adds them to the parser of `python -m tickr.backtest`."""
    step = steps.add_parser(IMPORT, help="build day files from whole-market minute files")
    for name in ("bars", "splits", "types", "out"):
        step.add_argument(f"--{name}", type=Path, required=True)
    _range(step)
    step = steps.add_parser(RUN, help="backtest the day files of a range that have no result")
    for name in ("days", "results", "rules"):
        step.add_argument(f"--{name}", type=Path, required=True,
                          **({"help": "a JSON file (book.py)"} if name == "rules" else {}))
    _range(step)
    steps.add_parser(ASSISTANT, help="answer the questions to the AI until stopped")


def _range(step: argparse.ArgumentParser) -> None:
    step.add_argument("--from", dest="first", type=date.fromisoformat, required=True)
    step.add_argument("--to", dest="last", type=date.fromisoformat, required=True)


def _run(args: argparse.Namespace, settings: Settings, book: RuleBook) -> int:
    try:
        raw = json.loads(args.rules.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise BacktestRefused("rules_invalid", type(exc).__name__) from exc
    rules = parse_rules(raw, book)
    if args.first > args.last:
        raise BacktestRefused("range_invalid", f"{args.first}..{args.last}")
    refuse_sealed("--from..--to", first=args.first, last=args.last)
    wanted = [d for d in list_days(args.days) if args.first <= d <= args.last]
    if not wanted:
        raise BacktestRefused("day_missing", f"{args.first}..{args.last}")
    store = ResultStore(args.results, settings.runs.results_mb)
    return backtest(args.days, store, rules, book, wanted)


def _assistant(args: argparse.Namespace, settings: Settings, book: RuleBook) -> None:
    from tickr.backtest.rules.ai_client import AnthropicAi
    from tickr.backtest.rules.assistant import Assistant

    os.nice(settings.runs.run_niceness)  # its calculations never starve the bot
    cfg = config.load(args.config)
    folder = cfg.root / cfg.run.data_dir / cfg.api.backtest_dir
    try:
        client, cause = AnthropicAi(settings.ai), None
    except BacktestRefused as exc:
        client, cause = None, exc.cause
    worker = Assistant(folder, (cfg.root / cfg.session.calendar_file).parent, settings, book,
                       client)
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: worker.ended.set())
    if cause is None:
        worker.serve()
        return
    # It stays up with the cause on record: a restart would not bring the key.
    print(f"off: {cause}", flush=True)
    worker.chat.write_state(cause)
    worker.ended.wait()


def main(args: argparse.Namespace) -> int:
    try:
        settings = load_settings(config.beside(args.config, args.settings, "backtest.toml"))
        if args.step in (RUN, ASSISTANT):
            book = load_book(config.beside(args.config, None, "backtest-rules.toml"))
            if args.step == ASSISTANT:
                _assistant(args, settings, book)
                return 0
            print(f"backtested {_run(args, settings, book)} days")
            return 0
        sessions = config.load(args.config).market_data.history_sessions
        wrote = import_days(settings.days, Inputs(args.bars, args.splits, args.types), args.first,
                            args.last, args.out, sessions, lambda line: print(line, flush=True))
    except (BacktestRefused, ResearchError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(f"wrote {wrote} day files")
    return 0
