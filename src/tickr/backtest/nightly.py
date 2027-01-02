"""`python -m tickr.backtest nightly`: add the newest completed sessions to the backtest's days
(`days`), for the Lab's replay. SIMULATED inputs only; the bot never reads them. See
docs/backtest.md, "Nightly".

Layout under `--out`, the backtest's folder:

- `days/`: one pair of files per session, the day and the sessions before it, each written whole;
- `step/<day>.jsonl`: the minute bars the unfinished day has read so far, one line per stock; a
  night that ends early leaves it, and the next one reads only the rest;
- `nightly.lock`: held by the running night (`tickr.lock`); a second start is refused;
- `raw/`: first and failed responses;
- `nightly.json`: the last night's outcome (finished_at, first_day, last_day, new_sessions,
  requests, or cause).

A night adds every session of the newest `[backtest] nightly_sessions` that has no files yet,
oldest first; half days, which the bot does not trade, have none. A day is chosen from the daily
bars of the whole market: every stock whose daily high is `[days] min_high_percent` above the
previous close, and the deepest falls. Only those stocks' minute bars are read, one request each,
from the first session before the day to the day's end. The daily high knows the regular session
only, so the header says `whole_day: false`.

Refused during the bot's trading day (pre-market open to extended close). Stopped, before any
read, below the free disk floor and once the next session's pre-market open minus `[backtest]
nightly_stop_minutes_before_open` is reached; the finished days stay. The job shares a small
server with the bot: it holds one day's stocks in memory, packed.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from tickr.backtest import fetch
from tickr.backtest.days import (
    BACKTEST_DAYS,
    Bar,
    Sessions,
    Stock,
    pack,
    strategy_days,
    unpack,
    write_before,
    write_day,
)
from tickr.backtest.errors import BacktestError
from tickr.backtest.massive import DailyBar
from tickr.backtest.rules.importer import bar_of, header_of, kept_stocks
from tickr.backtest.rules.settings import DaySettings
from tickr.backtest.sessions import session_or_none, sessions_before
from tickr.backtest.settings import BacktestSettings
from tickr.calendar import NEW_YORK, MarketDay, SessionCalendar
from tickr.config import Config
from tickr.runtime.jobtimes import NIGHTLY_OUTCOME_FILE
from tickr.types import Bar as MinuteBar

STEP = "step"
RAW = "raw"
OUTCOME = NIGHTLY_OUTCOME_FILE
BYTES_PER_MB = 1024 * 1024
MINUTES_PER_HOUR = 60
PERCENT = 100


@dataclass(frozen=True)
class Outcome:
    finished_at: str
    first_day: str | None
    last_day: str | None
    new_sessions: int
    requests: int
    cause: str | None


class DeadlineReached(BacktestError):
    """The night's time is over; its finished days and what it has read are kept."""


class InTradingDay(BacktestError):
    """Started inside the bot's trading day: nothing was read or changed."""


# A night that ends for one of these keeps `step/` for the next one. After any other refusal the
# kept reads would take disk space that is short, or bring the same bad data back.
KEEPS_READS = (DeadlineReached, InTradingDay, fetch.HistoryReadFailed)


class Deadline:
    """Stops the night once the next session's pre-market open minus the margin is reached:
    checked before every request and around every wait between reads."""

    def __init__(self, at: datetime, now: Callable[[], datetime],
                 sleep: Callable[[float], None]) -> None:
        self.at, self.now, self._sleep = at, now, sleep

    def check(self) -> None:
        if self.now() >= self.at:
            raise DeadlineReached(f"stopped at {self.at.isoformat()}, before the next session "
                                  "([backtest] nightly_stop_minutes_before_open)")

    def sleep(self, seconds: float) -> None:
        self.check()
        self._sleep(seconds)
        self.check()


class _Guarded:
    """A HistorySource that checks the deadline and the free disk before each request."""

    def __init__(self, source: fetch.HistorySource, deadline: Deadline,
                 check_disk: Callable[[], None]) -> None:
        self._source, self._deadline, self._check_disk = source, deadline, check_disk

    def _check(self) -> None:
        self._deadline.check()
        self._check_disk()

    @property
    def requests(self) -> int:
        return self._source.requests

    def instruments(self, sub_category: str, pagination_key: str | None) -> Any:
        self._check()
        return self._source.instruments(sub_category, pagination_key)

    def market_day(self, day: date, adjusted: bool) -> dict[str, DailyBar]:
        self._check()
        return self._source.market_day(day, adjusted)

    def minute_bars(self, symbol: str, start: datetime, end: datetime) -> list[MinuteBar]:
        self._check()
        return self._source.minute_bars(symbol, start, end)


@dataclass(frozen=True)
class _Market:
    """The whole market's daily bars of one session, as traded and split-adjusted."""

    traded: dict[str, DailyBar]
    adjusted: dict[str, DailyBar]

    def scale(self, symbol: str) -> float | None:
        """Adjusted over traded: it changes between two sessions only when a split does."""
        bar, other = self.traded[symbol], self.adjusted.get(symbol)
        if other is None or bar.close <= 0 or other.close <= 0:
            return None
        return float(other.close / bar.close)


@dataclass(frozen=True)
class _Choice:
    symbols: tuple[str, ...]  # whose minute bars are read
    rose: int
    fell: int
    unchanged: int
    split_skipped: int


def last_completed(calendar: SessionCalendar, now: datetime, lookback: int) -> MarketDay:
    """The newest session whose regular close has passed at `now`."""
    today = session_or_none(calendar, now.astimezone(NEW_YORK).date())
    if today is not None and now >= today.regular_close:
        return today
    return sessions_before(calendar, now.astimezone(NEW_YORK).date(), 1,
                           lookback)[0]


def next_open(calendar: SessionCalendar, now: datetime, lookback: int) -> datetime:
    """The pre-market open (the bot's start) of the first session whose trading day has not
    ended at `now`."""
    day = now.astimezone(NEW_YORK).date()
    for ahead in range(lookback + 1):
        found = session_or_none(calendar, day + timedelta(days=ahead))
        if found is not None and now < found.extended_close:
            return found.premarket_open
    raise BacktestError(f"no session within {lookback} days after {day.isoformat()}")


def _check_disk(root: Path, settings: BacktestSettings) -> None:
    free_mb = shutil.disk_usage(root).free // BYTES_PER_MB
    if free_mb < settings.nightly_min_free_disk_mb:
        raise BacktestError(f"{free_mb} MB free, below [backtest] nightly_min_free_disk_mb "
                            f"{settings.nightly_min_free_disk_mb}")


def refuse_unfit_settings(cfg: Config, settings: BacktestSettings, root: Path,
                          now: Callable[[], datetime]) -> None:
    """The limits backtest.toml shares with bot.toml, checked before a night: the night must
    see to all the sessions the Lab replays, and stop above the free disk the bot needs to start.
    Writes `root/nightly.json` and raises BacktestError when one does not hold."""
    start, replay = settings.nightly_sessions, cfg.api.lab_replay_sessions
    floor, needed = settings.nightly_min_free_disk_mb, cfg.runtime.min_free_disk_mb
    if start < replay:
        pair = ("nightly_sessions", start, "lab_replay_sessions", replay)
    elif floor <= needed:
        pair = ("nightly_min_free_disk_mb", floor, "min_free_disk_mb", needed)
    else:
        return
    cause = "[backtest] {} {} does not fit {} {} of bot.toml".format(*pair)
    _write_outcome(root, _outcome(now(), (), None, 0, cause))
    raise BacktestError(cause)


def run_nightly(source: fetch.HistorySource, calendar: SessionCalendar, cfg: Config,
                settings: BacktestSettings, days: DaySettings, history_sessions: int, root: Path,
                now: Callable[[], datetime],
                sleep: Callable[[float], None] = time.sleep,
                log: Callable[[str], None] = print) -> Outcome:
    """One night: write the files of the sessions that have none (see the module doc). Writes
    `root/nightly.json` either way; raises BacktestError with the cause when refused. A night
    stopped by its deadline after at least one finished day is a success."""
    guarded: fetch.HistorySource = source
    done: list[MarketDay] = []
    folder = root / BACKTEST_DAYS
    try:
        lookback = cfg.market_data.history_max_lookback_days
        start = now()
        today = session_or_none(calendar, start.astimezone(NEW_YORK).date())
        if today is not None and today.in_trading_day(start):
            raise InTradingDay("refused during the bot's trading day")
        margin = timedelta(minutes=settings.nightly_stop_minutes_before_open)
        deadline = Deadline(next_open(calendar, start, lookback) - margin, now, sleep)
        deadline.check()
        root.mkdir(parents=True, exist_ok=True)
        _check_disk(root, settings)
        guarded = fetch.Steady(_Guarded(source, deadline, lambda: _check_disk(root, settings)),
                               settings, deadline.sleep, log)
        missing = _missing(calendar, last_completed(calendar, start, lookback),
                           settings.nightly_sessions, set(strategy_days(folder, live=True)),
                           lookback)
        _drop_steps(root, missing)
        if not missing:
            log("nightly: up to date")
        listed = fetch.stocks(guarded, cfg, settings, log) if missing else frozenset()
        held: dict[date, _Market] = {}
        for day in missing:
            try:
                _add(guarded, calendar, settings, days, history_sessions, lookback, root, day,
                     listed, held, log)
            except DeadlineReached as stopped:
                if not done:
                    raise
                log(f"nightly: {stopped}; {len(missing) - len(done)} sessions left for the next "
                    "night")
                break
            done.append(day)
    except BacktestError as exc:
        _write_outcome(root, _outcome(now(), done, done[-1].ny_date if done else None,
                                      guarded.requests, str(exc)))
        if not isinstance(exc, KEEPS_READS):
            shutil.rmtree(root / STEP, ignore_errors=True)
        raise
    have = strategy_days(folder, live=True)
    outcome = _outcome(now(), done, have[-1] if have else None, guarded.requests, None)
    _write_outcome(root, outcome)
    return outcome


def _outcome(at: datetime, done: Sequence[MarketDay], last: date | None, requests: int,
             cause: str | None) -> Outcome:
    return Outcome(at.isoformat(), done[0].ny_date.isoformat() if done else None,
                   None if last is None else last.isoformat(), len(done), requests, cause)


def _missing(calendar: SessionCalendar, last: MarketDay, count: int, have: set[date],
             lookback: int) -> list[MarketDay]:
    """The sessions of the `count` newest that have no files, oldest first."""
    newest = [last]
    while len(newest) < count:
        newest.append(sessions_before(calendar, newest[-1].ny_date, 1, lookback)[0])
    return [d for d in reversed(newest) if not d.half_day and d.ny_date not in have]


def _add(source: fetch.HistorySource, calendar: SessionCalendar, settings: BacktestSettings,
         days: DaySettings, history_sessions: int, lookback: int, root: Path, day: MarketDay,
         listed: frozenset[str], held: dict[date, _Market], log: Callable[[str], None]) -> None:
    """Read and write one day. `held`: the market of the days just read, so each is read once."""
    before = sessions_before(calendar, day.ny_date, max(history_sessions, 1), lookback)
    previous = before[-1].ny_date
    for at in (previous, day.ny_date):
        if at not in held:
            held[at] = _Market(source.market_day(at, False), source.market_day(at, True))
    for old in set(held) - {previous, day.ny_date}:
        del held[old]
    choice = choose(days, float(settings.split_tolerance_percent), listed, held[previous],
                    held[day.ny_date])
    log(f"nightly: {day.ny_date}: {len(choice.symbols)} stocks to read")
    reads = _read_all(source, root / STEP / f"{day.ny_date.isoformat()}.jsonl", before, day,
                      choice.symbols, log)
    stocks = [s for symbol, text in reads.items()
              if (s := _stock(symbol, _sessions(text), previous, day, days)) is not None]
    kept = kept_stocks(days, stocks)
    if not kept:
        raise BacktestError(f"{day.ny_date}: no stock to keep")
    header = header_of(days, previous, day.ny_date, rose=choice.rose, fell=choice.fell,
                       unchanged=choice.unchanged, split_skipped=choice.split_skipped,
                       whole_day=False, stocks=len(kept))
    folder = root / BACKTEST_DAYS
    # The day's own file last: a day with both is complete, and one with neither is read again.
    write_before(folder, day.ny_date, [
        (s.symbol, {d: bars for d, bars in _sessions(reads[s.symbol]).items()
                    if d != day.ny_date}) for s in kept], live=True)
    write_day(folder, header, kept, live=True)
    _drop_steps(root, ())
    log(f"nightly: {day.ny_date}: {len(kept)} stocks, {source.requests} requests")


def choose(days: DaySettings, split_tolerance: float, listed: frozenset[str], before: _Market,
           now: _Market) -> _Choice:
    """The stocks a day may hold, by their daily bars: every one the day's file will keep, as far
    as the daily high and volume can tell, and the counts of the whole market."""
    rose = fell = unchanged = split = 0
    rising: list[str] = []
    falling: list[tuple[float, str]] = []
    for symbol in sorted(listed & now.traded.keys() & before.traded.keys()):
        scales = before.scale(symbol), now.scale(symbol)
        if scales[0] is None or scales[1] is None:
            continue
        if abs(scales[0] / scales[1] - 1) * PERCENT > split_tolerance:
            split += 1
            continue
        bar, previous = now.traded[symbol], before.traded[symbol].close
        rose += bar.close > previous
        fell += bar.close < previous
        unchanged += bar.close == previous
        if bar.high < days.min_price_usd or bar.high * bar.volume < days.min_volume_usd:
            continue
        if (float(bar.high / previous) - 1) * PERCENT >= days.min_high_percent:
            rising.append(symbol)
        if bar.close < previous:
            falling.append((float(bar.close / previous), symbol))
    deepest = [symbol for _, symbol in sorted(falling)[:days.losers_kept]]
    return _Choice(tuple(sorted({*rising, *deepest})), rose, fell, unchanged, split)


def _read_all(source: fetch.HistorySource, path: Path, before: Sequence[MarketDay],
              day: MarketDay, symbols: Sequence[str],
              log: Callable[[str], None]) -> dict[str, str]:
    """Each symbol's packed sessions, kept in `path` as they are read."""
    reads = _kept_reads(path)
    todo = [s for s in symbols if s not in reads]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.writelines(f"{symbol}\t{text}\n" for symbol, text in reads.items())
        for symbol in todo:
            bars = source.minute_bars(symbol, before[0].premarket_open, day.extended_close)
            try:
                sessions = {d.ny_date.isoformat(): packed for d in (*before, day)
                            if (packed := pack(_session(bars, d, whole=d is day)))}
            except ValueError:
                log(f"nightly: {symbol} left out: a price the day files cannot hold")
                sessions = {}
            reads[symbol] = json.dumps(sessions, separators=(",", ":"))
            handle.write(f"{symbol}\t{reads[symbol]}\n")
            handle.flush()
    return {s: reads[s] for s in symbols}


def _kept_reads(path: Path) -> dict[str, str]:
    """What an earlier night read, up to the first line that was cut short."""
    reads: dict[str, str] = {}
    try:
        for line in path.read_text("utf-8").splitlines():
            symbol, text = line.split("\t")
            _sessions(text)
            reads[symbol] = text
    except (OSError, ValueError, AttributeError):
        pass
    return reads


def _sessions(text: str) -> Sessions:
    return {date.fromisoformat(d): unpack(bars) for d, bars in json.loads(text).items()}


def _session(bars: Sequence[MinuteBar], day: MarketDay, whole: bool) -> list[Bar]:
    """One session's bars: the day itself whole, a session before it in regular hours only, which
    is what the bot keeps as a stock's history."""
    first, end = (day.premarket_open, day.extended_close) if whole \
        else (day.regular_open, day.regular_close)
    found = []
    for bar in bars:
        if first <= bar.start < end:
            at = bar.start.astimezone(NEW_YORK)
            found.append(bar_of(at.hour * MINUTES_PER_HOUR + at.minute,
                                [float(p) for p in (bar.open, bar.high, bar.low, bar.close)],
                                float(bar.volume)))
    return found


def _stock(symbol: str, sessions: Sessions, previous: date, day: MarketDay,
           days: DaySettings) -> Stock | None:
    """None when the stock did not trade on the day or in the previous regular session: it has no
    price, or no previous close."""
    bars, earlier = sessions.get(day.ny_date), sessions.get(previous)
    if not bars or not earlier:
        return None
    regular = [b.close for b in bars if days.regular_open <= b.minute < days.regular_close]
    return Stock(symbol, earlier[-1].close, regular[-1] if regular else bars[-1].close, bars)


def _drop_steps(root: Path, missing: Sequence[MarketDay]) -> None:
    """Remove the kept reads of every day that is no longer missing."""
    wanted = {f"{d.ny_date.isoformat()}.jsonl" for d in missing}
    folder = root / STEP
    for path in folder.glob("*") if folder.exists() else ():
        if path.name not in wanted:
            path.unlink()
    if folder.exists() and not any(folder.iterdir()):
        folder.rmdir()


def _write_outcome(root: Path, outcome: Outcome) -> None:
    root.mkdir(parents=True, exist_ok=True)
    partial = root / (OUTCOME + ".partial")
    partial.write_text(json.dumps(outcome.__dict__, sort_keys=True) + "\n", "utf-8")
    os.replace(partial, root / OUTCOME)

