"""Command line: `python -m tickr.backtest <step> ...`. See docs/backtest.md.

`nightly` reads Massive's market data (read-only) and needs its API key (`[massive]
api_key_variable`); `run` and `lab` are offline.

`lab` replays the folder `nightly` keeps: it is `run` as the API starts it for the app's Lab. `run`
refuses a folder that holds a day of the sealed exam window (research/sealed.py), so it reads only
folders fetched before that window: `nightly` keeps the newest days, which are sealed.

`replay` is the engine under `run` on bar files named on the command line (replay/steps.py).

The `rules-` steps try a set of rules instead of a strategy (rules/steps.py)."""

from __future__ import annotations

import argparse
import sys
import tomllib
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from tickr import config
from tickr.backtest import fetch, massive
from tickr.backtest.errors import BacktestError
from tickr.backtest.replay import steps as replay
from tickr.backtest.replay.errors import ReplayError, SettingsError
from tickr.backtest.replay.settings import load_settings as load_replay_settings
from tickr.backtest.rules import steps as rules
from tickr.backtest.settings import BacktestSettings, load_settings
from tickr.calendar import CalendarRefused, SessionCalendar
from tickr.config import Config, ConfigError
from tickr.data.barfile import BarFileError
from tickr.data.base import MarketDataError
from tickr.lock import NIGHTLY_LOCK_FILE, AlreadyRunning, SingleInstanceLock
from tickr.research.errors import ResearchError
from tickr.research.sealed import check_command

TOOL = "backtest"  # the steps are named `backtest <step>` in the [sealed] lists


def _calendar(cfg: Config) -> SessionCalendar:
    return SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)


def _history(cfg: Config, settings: BacktestSettings, raw: Path) -> fetch.HistorySource:
    return massive.history(cfg, settings, _calendar(cfg), raw_dir=raw)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m tickr.backtest",
                                     description="SIMULATED backtest of a strategy or of a set of "
                                                 "rules over past days.")
    parser.add_argument("--config", type=Path, default=Path("config/bot.toml"))
    parser.add_argument("--settings", type=Path, default=None,
                        help="backtest settings (default: backtest.toml beside --config)")
    parser.add_argument("--replay-settings", type=Path, default=None,
                        help="replay settings (default: replay.toml beside --config)")
    sub = parser.add_subparsers(dest="step", required=True)
    nightly = sub.add_parser("nightly", help="add the newest completed sessions to a rolling "
                             "folder (docs/backtest.md, Nightly)")
    nightly.add_argument("--out", type=Path, required=True,
                         help="rolling folder (current/, staging/, raw/, nightly.json)")
    for name, text in (("run", "replay the fetched pool; refuses the sealed exam window"),
                       ("lab", "the same replay for the app's Lab (started by the API)")):
        run = sub.add_parser(name, help=text)
        run.add_argument("--out", type=Path, required=True,
                         help="data directory (`lab`: the nightly folder's current/; `run`: one "
                              "without a sealed day)")
        run.add_argument("--results", type=Path, required=True, help="output directory")
        run.add_argument("--strategy", required=True, help="strategy module exposing create()")
        run.add_argument("--values", type=Path, required=True, help="strategy.toml for create()")
        run.add_argument("--last-sessions", type=int, default=None,
                         help="replay only the pool days of the latest N sessions (ending at "
                              "the pool's last day)")
        run.add_argument("--end-day", type=date.fromisoformat, default=None,
                         help="with --last-sessions: the window ends at this pool day instead "
                              "of the pool's last day (--last-sessions 1 --end-day D replays "
                              "day D)")
    replay.add_step(sub)
    rules.add_steps(sub)
    return parser


# Every step of the parser; each is named in one [sealed] list of config/research.toml.
COMMANDS = frozenset(f"{TOOL} {step}" for step in ("nightly", "run", "lab", replay.REPLAY,
                                                *rules.STEPS))


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        check_command(f"{TOOL} {args.step}", COMMANDS)
        if args.step in rules.STEPS:
            return rules.main(args)
        if args.step == replay.REPLAY:
            return replay.main(args)
        cfg = config.load(args.config)
        settings = load_settings(config.beside(args.config, args.settings, "backtest.toml"))
        replay_settings = load_replay_settings(
            config.beside(args.config, args.replay_settings, "replay.toml"),
            cfg.market_data.history_sessions)
        out: Path = args.out
        if args.step in ("run", "lab"):
            from tickr.backtest.run import run_backtest

            run_backtest(cfg, settings, replay_settings, out, args.results, args.strategy,
                         args.values, args.last_sessions, args.end_day,
                         live=args.step == "lab")
            return 0
        from datetime import UTC, datetime

        from tickr.backtest.nightly import RAW, refuse_unfit_settings, run_nightly

        # A second start (the unit restarted while its container went on) would clear the
        # folder the first one is building: it is refused before it reads or writes anything.
        with SingleInstanceLock(out / NIGHTLY_LOCK_FILE):
            refuse_unfit_settings(cfg, settings, out, lambda: datetime.now(UTC))
            history = _history(cfg, settings, out / RAW)
            outcome = run_nightly(history, _calendar(cfg), cfg, settings,
                                  replay_settings.history_sessions, out,
                                  lambda: datetime.now(UTC))
        print(f"nightly: done, data ends {outcome.last_day}, {outcome.requests} requests")
    except AlreadyRunning as exc:
        print(f"backtest refused: another nightly fetch holds {exc}; it goes on", file=sys.stderr)
        return 2
    except (BacktestError, BarFileError, MarketDataError, ConfigError, CalendarRefused,
            ReplayError, SettingsError, ResearchError, OSError, tomllib.TOMLDecodeError) as exc:
        print(f"backtest refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
