"""The run of a strategy over past days: every stock of the backtest's days (`days`) that rose
enough, each replayed on its own day through the replay engine with the strategy behind the gainer
gate (gate.py), one process per day.

A stock-day is skipped, with its cause in `skipped.csv`, when one of the `history_sessions`
sessions before the day has no bars of it (`SESSION_WITHOUT_BARS`): live, the bot refuses a symbol
whose prior-session history is incomplete, so it never trades it. One whose replay the engine
refuses (a bad bar, such as a 0.01 USD print that makes the synthetic bid non-positive) is skipped
as `REPLAY_REFUSED`; the run never stops for one bar.

The sealed exam window (research/sealed.py) refuses the whole run: a sealed day in the window or a
sealed session before one of its days. Only `live=True` (the Lab) reads it.
"""

from __future__ import annotations

import csv
import importlib
import tomllib
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path

from tickr.backtest import report
from tickr.backtest.days import (
    BACKTEST_DAYS,
    Bar,
    Sessions,
    Stock,
    each_with_before,
    read_header,
    strategy_days,
)
from tickr.backtest.errors import BacktestError
from tickr.backtest.gate import GainerGate
from tickr.backtest.replay.clock import calendar_clock
from tickr.backtest.replay.engine import ReplayResult, replay
from tickr.backtest.replay.errors import ReplayError
from tickr.backtest.replay.report import write_all
from tickr.backtest.replay.settings import ReplaySettings
from tickr.backtest.sessions import sessions_before, sessions_between
from tickr.backtest.settings import BacktestSettings
from tickr.calendar import NEW_YORK, SessionCalendar
from tickr.config import Config
from tickr.research.sealed import refuse_sealed
from tickr.strategy.base import SizingLimits, Strategy
from tickr.types import Bar as MinuteBar

SKIPPED_FILE = "skipped.csv"
MINUTES_PER_HOUR = 60
PERCENT = Decimal(100)


@dataclass(frozen=True)
class Task:
    day: date
    folder: Path
    live: bool
    strategy_module: str
    values: dict
    change_percent: Decimal
    calendar_dir: Path
    cfg: Config
    settings: ReplaySettings


@dataclass(frozen=True)
class DayOutcome:
    symbols: tuple[str, ...]  # the stocks that rose enough, replayed or skipped
    parts: tuple[ReplayResult, ...]  # one per replayed stock
    skipped: tuple[dict[str, str], ...]


def factory(module_name: str, values: dict) -> Callable[[], Strategy]:
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise BacktestError(f"strategy module {module_name} cannot be imported: {exc}") from exc
    create = getattr(module, "create", None)
    if not callable(create):
        raise BacktestError(f"strategy module {module_name} has no create(values)")
    try:
        create(values)
    except ValueError as exc:
        raise BacktestError(f"strategy values refused by {module_name}: {exc}") from exc
    return lambda: create(values)


def replay_bars(symbol: str, day: date, bars: tuple[Bar, ...]) -> Iterator[MinuteBar]:
    """A day file's bars as the replay engine reads them."""
    for b in bars:
        start = datetime.combine(day, time(*divmod(b.minute, MINUTES_PER_HOUR)), NEW_YORK)
        o, h, low, c = (Decimal(repr(p)) for p in (b.open, b.high, b.low, b.close))
        yield MinuteBar(symbol, start.astimezone(UTC), o, h, low, c, Decimal(b.volume))


def rose_enough(stock: Stock, change_percent: Decimal) -> bool:
    high = Decimal(repr(max(b.high for b in stock.bars)))
    return (high / Decimal(repr(stock.previous_close)) - 1) * PERCENT >= change_percent


def run_day(task: Task) -> DayOutcome:
    """The day's stocks, one replay each (see the module docstring)."""
    create = factory(task.strategy_module, task.values)
    calendar = SessionCalendar.load(task.calendar_dir)
    clock = calendar_clock(calendar, task.cfg.session,
                           task.cfg.strategy.extended_hours_strategies)
    count = task.settings.history_sessions
    wanted = [d.ny_date for d in sessions_before(
        calendar, task.day, count, task.cfg.market_data.history_max_lookback_days)] \
        if count else []
    symbols: list[str] = []
    parts: list[ReplayResult] = []
    skipped: list[dict[str, str]] = []

    def one(stock: Stock, before: Sessions) -> ReplayResult:
        series = tuple(b for day, bars in [*((d, before[d]) for d in wanted),
                                           (task.day, stock.bars)]
                       for b in replay_bars(stock.symbol, day, bars))
        return replay(lambda: GainerGate(create(), [(stock.symbol, task.day)],
                                         task.change_percent, clock),
                      {stock.symbol: series}, task.settings, clock, SizingLimits.of(task.cfg.risk))

    held = read_header(task.folder, task.day, live=task.live).min_high_percent
    if task.change_percent < Decimal(repr(held)):
        raise BacktestError(f"{task.day}: its file holds only stocks up {held}%, [backtest] "
                            f"gainer_change_percent asks for {task.change_percent}")
    for stock, before in each_with_before(task.folder, task.day, live=task.live):
        if not rose_enough(stock, task.change_percent):
            continue
        symbols.append(stock.symbol)
        missing = [d.isoformat() for d in wanted if d not in before]
        cause = f"SESSION_WITHOUT_BARS: {' '.join(missing)}" if missing else None
        if cause is None:
            try:
                parts.append(one(stock, before))
            except ReplayError as exc:
                cause = f"REPLAY_REFUSED: {exc}"
        if cause is not None:
            skipped.append({"symbol": stock.symbol, "session_date": task.day.isoformat(),
                            "cause": cause})
    return DayOutcome(tuple(symbols), tuple(parts), tuple(skipped))


def last_sessions(calendar: SessionCalendar, days: list[date], count: int,
                  max_lookback_days: int, end: date | None = None) -> list[date]:
    """The `count` latest open sessions that end at the last of `days` (or at `end`, which must be
    one of them), oldest first. Sessions without a file stay counted: the window is calendar
    sessions."""
    if count <= 0:
        raise BacktestError(f"--last-sessions must be positive, got {count}")
    if end is not None and end not in days:
        raise BacktestError(f"--end-day {end.isoformat()} is not a day of the backtest")
    last = max(days) if end is None else end
    before = sessions_before(calendar, last, count - 1, max_lookback_days) if count > 1 else []
    return [d.ny_date for d in before] + [last]


def run_backtest(cfg: Config, settings: BacktestSettings, replay_settings: ReplaySettings,
                 root: Path, results: Path, strategy_module: str, values_path: Path,
                 last_session_count: int | None = None, end_day: date | None = None,
                 live: bool = False) -> None:
    """`root`: the backtest's folder, as the nightly job keeps it."""
    calendar_dir = (cfg.root / cfg.session.calendar_file).parent
    calendar = SessionCalendar.load(calendar_dir)
    with open(values_path, "rb") as handle:
        values = tomllib.load(handle)
    factory(strategy_module, values)  # refuse bad values before any work
    folder = root / BACKTEST_DAYS
    if end_day is not None and last_session_count is None:
        raise BacktestError("--end-day needs --last-sessions")
    if end_day is not None and not live:
        refuse_sealed("--end-day", days=[end_day])
    days = strategy_days(folder, live=live)
    if not days:
        raise BacktestError(f"no day of the backtest can be replayed in {root.name}/"
                            f"{BACKTEST_DAYS}")
    window: list[date] | None = None
    if last_session_count is not None:
        window = last_sessions(calendar, days, last_session_count,
                               cfg.market_data.history_max_lookback_days, end_day)
        days = [d for d in days if d in set(window)]
    # The hold-out splits on these dates, fixed before any symbol is chosen or refused.
    sessions = window if window is not None else [
        d.ny_date for d in sessions_between(calendar, days[0], days[-1])]
    if not live:
        refuse_sealed("the replayed window", days=sessions)
    tasks = [Task(day, folder, live, strategy_module, values, settings.gainer_change_percent,
                  calendar_dir, cfg, replay_settings) for day in days]
    print(f"run: {len(tasks)} days, {settings.workers} workers")
    with ProcessPoolExecutor(max_workers=settings.workers) as executor:
        outcomes = list(executor.map(run_day, tasks))
    parts = [part for o in outcomes for part in o.parts]
    skipped = [row for o in outcomes for row in o.skipped]
    if not parts:
        raise BacktestError(f"none of {sum(len(o.symbols) for o in outcomes)} stock-days could be "
                            "replayed")
    merged = merge(parts)
    results.mkdir(parents=True, exist_ok=True)
    write_all(merged, results, replay_settings.output_decimal_places)
    with open(results / SKIPPED_FILE, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=("symbol", "session_date", "cause"))
        writer.writeheader()
        writer.writerows(skipped)
    recent = None
    if window is not None:
        replayed = sum(1 for o in outcomes if o.parts)
        recent = report.LastSessions(len(window), window[0], window[-1], len(window) - replayed)
    stock_days = [(task.day, symbol) for task, o in zip(tasks, outcomes, strict=True)
                  for symbol in o.symbols]
    text = report.write_report(merged, stock_days, len(parts), skipped, cfg, settings,
                               replay_settings, results, sessions, recent)
    print(text)


def merge(parts: list[ReplayResult]) -> ReplayResult:
    verdicts: dict[str, int] = {}
    for part in parts:
        for verdict, count in part.verdict_counts.items():
            verdicts[verdict] = verdicts.get(verdict, 0) + count
    first = parts[0]
    return ReplayResult(
        strategy=first.strategy, version=first.version,
        trades=tuple(sorted((t for p in parts for t in p.trades),
                            key=lambda t: (t.entry_time, t.symbol))),
        signals=tuple(sorted((s for p in parts for s in p.signals),
                             key=lambda s: (s.bar_start, s.symbol))),
        verdict_counts=dict(sorted(verdicts.items())),
        sessions=sum(p.sessions for p in parts), bars=sum(p.bars for p in parts))
