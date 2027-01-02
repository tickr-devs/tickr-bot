"""Command line: `python -m tickr.backtest <step> ...`. See docs/backtest.md.

Fetch steps read Massive's market data (read-only) and need its API key (`[massive]
api_key_variable`); `select`, `run` and `lab` are offline.

`run` and `select` refuse the sealed exam window (research/sealed.py). `lab` is `run` as the API
starts it for the app's Lab, over the recent days of the nightly folder; the fetch steps store any
day (`fetch-all` seeds the nightly folder), and `run` refuses a folder that holds a sealed one.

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
from tickr.backtest.rules import steps as rules
from tickr.backtest.sessions import sessions_before
from tickr.backtest.settings import BacktestSettings, load_settings
from tickr.backtest.universe import (
    CAP_FILE,
    POOL_FILE,
    REFUSED_FILE,
    active_screen,
    drop_unpriced,
    read_pool,
    select_all,
    select_liquid,
    select_pool,
    write_caps,
    write_pool,
    write_refused,
)
from tickr.calendar import CalendarRefused, MarketDay, SessionCalendar
from tickr.config import Config, ConfigError
from tickr.data.base import MarketDataError
from tickr.lock import NIGHTLY_LOCK_FILE, AlreadyRunning, SingleInstanceLock
from tickr.replay.errors import ReplayError, SettingsError
from tickr.replay.settings import load_settings as load_replay_settings
from tickr.research.errors import ResearchError
from tickr.research.sealed import check_command, refuse_sealed

TOOL = "backtest"  # the steps are named `backtest <step>` in the [sealed] lists


def _calendar(cfg: Config) -> SessionCalendar:
    return SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)


def _history(cfg: Config, settings: BacktestSettings, raw: Path) -> fetch.HistorySource:
    return massive.history(cfg, settings, _calendar(cfg), raw_dir=raw)


RULE_GAINERS = "gainers"
RULE_LIQUID = "liquid"
RULE_ALL = "all"


def _daily_window(cfg: Config, first: date, last: date) -> list[MarketDay]:
    """The sessions `select` reads: first..last and the earlier one it compares with."""
    return fetch.daily_window(_calendar(cfg), first, last,
                              cfg.market_data.history_max_lookback_days)


def step_select(cfg: Config, settings: BacktestSettings, out: Path, first: date,
                last: date, rule: str = RULE_GAINERS, daily: Path | None = None) -> Path:
    window = _daily_window(cfg, first, last)
    rows, refused = drop_unpriced(fetch.load_daily((daily or out) / fetch.DAILY_DIR))
    sessions = [d.ny_date for d in window]
    if rule == RULE_ALL:
        pool, caps = select_all(rows, sessions, settings.all_min_price_usd)
    elif rule == RULE_LIQUID:
        pool, caps = select_liquid(rows, sessions, settings.liquid_top_count,
                                   settings.liquid_min_price_usd)
    else:
        pool, caps = select_pool(rows, sessions, settings.gainer_change_percent,
                                 active_screen(cfg),
                                 settings.max_pool_per_day)
    path = out / POOL_FILE
    write_pool(pool, path)
    write_caps(caps, out / CAP_FILE)
    write_refused(refused, out / REFUSED_FILE)
    if refused:
        print(f"{len(refused)} symbols left out for non-positive daily prices -> {REFUSED_FILE}")
    bound = [c for c in caps if c.dropped]
    if bound and rule in (RULE_LIQUID, RULE_ALL):
        print(f"{sum(c.dropped for c in bound)} chosen symbol-days had no bar on the day")
    elif bound:
        print(f"pool cap {settings.max_pool_per_day} bound on {len(bound)} sessions, "
              f"{sum(c.dropped for c in bound)} symbol-days dropped (look-ahead: raise the cap)")
    days = len({e.session_date for e in pool})
    print(f"pool: {len(pool)} symbol-days over {days} sessions, "
          f"{len({e.symbol for e in pool})} symbols -> {path}")
    return path


def runs_from_pool(cfg: Config, out: Path, history_sessions: int) -> dict[str, list]:
    calendar = _calendar(cfg)
    pool = read_pool(out / POOL_FILE)
    if not pool:
        raise BacktestError("pool is empty")
    first, last = min(e.session_date for e in pool), max(e.session_date for e in pool)
    lookback = cfg.market_data.history_max_lookback_days
    before = sessions_before(calendar, first, history_sessions, lookback) \
        if history_sessions else []
    window = before + fetch.sessions_between(calendar, first, last)
    days_by_symbol: dict[str, set[date]] = {}
    for entry in pool:
        days_by_symbol.setdefault(entry.symbol, set()).add(entry.session_date)
    return {s: fetch.needed_runs(days, window, history_sessions)
            for s, days in days_by_symbol.items()}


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
    for name, needs_window in (("fetch-universe", False), ("fetch-daily", True),
                               ("select", True), ("fetch-minutes", False), ("fetch-all", True)):
        step = sub.add_parser(name)
        step.add_argument("--out", type=Path, required=True, help="data directory")
        if needs_window:
            step.add_argument("--first", type=date.fromisoformat, required=True)
            step.add_argument("--last", type=date.fromisoformat, required=True)
        if name == "select":
            step.add_argument("--rule", choices=(RULE_GAINERS, RULE_LIQUID, RULE_ALL),
                              default=RULE_GAINERS,
                              help="gainers (default), liquid: top previous-day dollar volume, "
                                   "or all: every symbol above a minimum price")
            step.add_argument("--daily", type=Path,
                              help="data directory whose daily/ to read (default: --out)")
    nightly = sub.add_parser("nightly", help="add the newest completed sessions to a rolling "
                             "folder (docs/backtest.md, Nightly)")
    nightly.add_argument("--out", type=Path, required=True,
                         help="rolling folder (current/, staging/, raw/, nightly.json)")
    nightly.add_argument("--seed", type=Path, default=None,
                         help="a fetch-all folder to start from when current/ does not exist")
    for name, text in (("run", "replay the fetched pool; refuses the sealed exam window"),
                       ("lab", "the same replay for the app's Lab (started by the API)")):
        run = sub.add_parser(name, help=text)
        run.add_argument("--out", type=Path, required=True, help="data directory (fetched)")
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
    rules.add_steps(sub)
    return parser


# Every step of the parser; each is named in one [sealed] list of config/research.toml.
COMMANDS = frozenset(f"{TOOL} {step}" for step in (
    "fetch-universe", "fetch-daily", "select", "fetch-minutes", "fetch-all", "nightly", "run",
    "lab", *rules.STEPS))


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        check_command(f"{TOOL} {args.step}", COMMANDS)
        if args.step in rules.STEPS:
            return rules.main(args)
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
        if args.step == "select":
            window = _daily_window(cfg, args.first, args.last)
            refuse_sealed("--first..--last", first=window[0].ny_date, last=args.last)
            step_select(cfg, settings, out, args.first, args.last, args.rule, args.daily)
            return 0
        if args.step == "nightly":
            from datetime import UTC, datetime

            from tickr.backtest.nightly import RAW, refuse_unfit_settings, run_nightly

            # A second start (the unit restarted while its container went on) would clear the
            # folder the first one is building: it is refused before it reads or writes anything.
            with SingleInstanceLock(out / NIGHTLY_LOCK_FILE):
                refuse_unfit_settings(cfg, settings, out, lambda: datetime.now(UTC))
                history = _history(cfg, settings, out / RAW)
                outcome = run_nightly(history, _calendar(cfg), cfg, settings,
                                      replay_settings.history_sessions, out, args.seed,
                                      lambda: datetime.now(UTC))
            print(f"nightly: done, data ends {outcome.last_day}, {outcome.requests} requests")
            return 0
        source = fetch.Steady(_history(cfg, settings, out / "raw"), settings)
        if args.step in ("fetch-universe", "fetch-all"):
            symbols = fetch.fetch_universe(source, cfg, settings, out)
        if args.step in ("fetch-daily", "fetch-all"):
            if args.step == "fetch-daily":
                symbols = [r["symbol"] for r in fetch.read_lines(out / fetch.UNIVERSE_FILE)]
            fetch.fetch_daily(source, _calendar(cfg), cfg, settings, symbols, args.first,
                              args.last, out)
        if args.step == "fetch-all":
            step_select(cfg, settings, out, args.first, args.last)
        if args.step in ("fetch-minutes", "fetch-all"):
            runs = runs_from_pool(cfg, out, replay_settings.history_sessions)
            fetch.fetch_minutes(source, cfg, settings, runs, out)
        print(f"{args.step}: done, {source.requests} requests")
    except AlreadyRunning as exc:
        print(f"backtest refused: another nightly fetch holds {exc}; it goes on", file=sys.stderr)
        return 2
    except (BacktestError, MarketDataError, ConfigError, CalendarRefused,
            ReplayError, SettingsError, ResearchError, OSError, tomllib.TOMLDecodeError) as exc:
        print(f"backtest refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
