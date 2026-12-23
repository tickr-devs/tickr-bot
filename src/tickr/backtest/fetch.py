"""Read-only history fetch for the backtest: instrument list, daily bars, M1 bars.

Reads Massive's market data (`backtest.massive`, docs/backtest.md), never the broker. Every
step writes files and can be rerun: finished files are skipped, so an interrupted fetch
continues where it stopped.

Refusals stop the step with one cause (`BacktestError`); a symbol whose bars are incomplete is
recorded with its cause in the status file and later skipped by the run, never filled in.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from datetime import time as wall_time
from pathlib import Path
from typing import Any, Protocol

from tickr.backtest.errors import BacktestError
from tickr.backtest.massive import ACTIVE, HistoryReadFailed
from tickr.backtest.sessions import ONE_DAY, sessions_before, sessions_between
from tickr.backtest.settings import BacktestSettings
from tickr.calendar import NEW_YORK, MarketDay, SessionCalendar, ny_date_of
from tickr.config import Config
from tickr.data.capture import bar_record
from tickr.types import Bar

UNIVERSE_FILE = "universe.jsonl"
UNIVERSE_REFUSED_FILE = "universe_refused.jsonl"
DAILY_DIR = "daily"
MINUTES_DIR = "minutes"
MINUTES_STATUS_FILE = "minutes_status.jsonl"
SECONDS_PER_MINUTE = 60  # unit factor


class InstrumentLike(Protocol):
    instrument_id: str
    symbol: str
    exchange_code: str
    currency: str
    security_type: str | None
    status: str | None


class PageLike(Protocol):
    @property
    def rows(self) -> Sequence[InstrumentLike]: ...

    @property
    def next_key(self) -> str | None: ...


class DailyLike(Protocol):
    symbol: str
    time: datetime
    open: Any
    high: Any
    low: Any
    close: Any
    volume: Any


class HistorySource(Protocol):
    """What the fetch needs; `backtest.massive.MassiveHistory` implements it."""

    @property
    def requests(self) -> int: ...

    def instruments(self, sub_category: str, pagination_key: str | None) -> PageLike: ...

    def daily_bars(self, symbols: Sequence[str], end: datetime, count: int) -> list[Any]: ...

    def minute_bars(self, symbols: Sequence[str], end: datetime, count: int) -> list[Bar]: ...


Sleep = Callable[[float], None]
Log = Callable[[str], None]


class Steady:
    """A HistorySource whose reads survive a short outage and keep to the vendor's request limit.

    A read that got no answer or a server error is read again after `[backtest]
    read_failure_wait_seconds`, one refused with HTTP 429 after a whole minute (the limit is
    counted per minute), up to `read_failures_in_a_row` failures of the same read; then the last
    failure is raised. A read of several requests that got further than its first one starts
    that count over: the source keeps the answers it has.

    From the first 429 on, the reads are paced for the rest of the run: after each one, the wait
    its requests take at `limited_reads_per_minute` a minute. Before it there is no pause, so a
    key without a limit is read at full speed. The pace holds between reads: a read of more
    requests than the limit (the daily bars of many sessions) runs into it, waits the minute out
    and goes on.

    Reads only (market data), so a repeat changes nothing anywhere. Any other refusal passes
    through at once."""

    def __init__(self, source: HistorySource, settings: BacktestSettings,
                 sleep: Sleep = time.sleep, log: Log = print) -> None:
        self._source, self._settings, self._sleep, self._log = source, settings, sleep, log
        self._limited = False
        self._owed = 0.0  # seconds to wait before the next read, for the requests already sent

    @property
    def requests(self) -> int:
        return self._source.requests

    def instruments(self, sub_category: str, pagination_key: str | None) -> PageLike:
        return self._steady(lambda: self._source.instruments(sub_category, pagination_key))

    def daily_bars(self, symbols: Sequence[str], end: datetime, count: int) -> list[Any]:
        return self._steady(lambda: self._source.daily_bars(symbols, end, count))

    def minute_bars(self, symbols: Sequence[str], end: datetime, count: int) -> list[Bar]:
        return self._steady(lambda: self._source.minute_bars(symbols, end, count))

    def _steady[T](self, read: Callable[[], T]) -> T:
        failures = 0
        while True:
            if self._owed:
                self._sleep(self._owed)
                self._owed = 0.0
            before = self._source.requests
            try:
                result = read()
            except HistoryReadFailed as failure:
                if not failure.transient:
                    raise
                if self._source.requests - before > 1:
                    failures = 0
                failures += 1
                self._limited = self._limited or failure.limited
                if failures >= self._settings.read_failures_in_a_row:
                    raise
                wait = SECONDS_PER_MINUTE if failure.limited \
                    else self._settings.read_failure_wait_seconds
                self._log(f"read failed ({failure}), {failures} in a row; reading again in "
                          f"{wait} s")
                self._sleep(wait)
            else:
                if self._limited:
                    self._owed = (self._source.requests - before) * SECONDS_PER_MINUTE \
                        / self._settings.limited_reads_per_minute
                return result


def _write_lines(path: Path, records: Iterable[dict[str, Any]]) -> None:
    """Whole file through a temporary name, so a file that exists is complete."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    with open(partial, "w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n")
    os.replace(partial, path)


def read_lines(path: Path) -> list[dict[str, Any]]:
    try:
        with open(path, encoding="utf-8") as handle:
            return [json.loads(text) for text in handle if text.strip()]
    except (OSError, json.JSONDecodeError) as exc:
        raise BacktestError(f"cannot read {path}: {exc}") from exc


# ------------------------------------------------------------------------------- universe


def universe_cause(row: InstrumentLike, cfg: Config, settings: BacktestSettings) -> str | None:
    """Massive's ticker types the model trades (`[massive] stock_types`), the listing exchanges
    of `[backtest] exchanges`, the bot's currencies, active tickers only."""
    if row.security_type is None:
        return "SECURITY_TYPE_UNKNOWN"
    if row.security_type not in cfg.massive.stock_types:
        return "SECURITY_TYPE_NOT_ALLOWED"
    if row.exchange_code not in settings.exchanges:
        return "EXCHANGE_NOT_ALLOWED"
    if row.currency not in cfg.market_data.allowed_currencies:
        return "CURRENCY_NOT_ALLOWED"
    if row.status != ACTIVE:
        return "STATUS_NOT_ALLOWED"
    return None


def fetch_universe(source: HistorySource, cfg: Config, settings: BacktestSettings, out: Path,
                   log: Log = print) -> list[str]:
    """All active tickers of the model's Massive types, filtered by `universe_cause`. A symbol
    listed under two instrument ids is refused (`DUPLICATE_SYMBOL`), never resolved by picking
    one. Returns kept symbols."""
    path = out / UNIVERSE_FILE
    if path.exists():
        log(f"{path} exists: skipped")
        return [r["symbol"] for r in read_lines(path)]
    rows: list[InstrumentLike] = []
    for sub_category in cfg.massive.stock_types:
        seen_keys: set[str] = set()
        seen_ids: set[str] = set()
        key: str | None = None
        page_number = 0
        # Paged to the end, however long the list is. A list that never ends shows itself as a
        # page that brings no instrument not seen before, or a key that comes back: refused.
        while True:
            page_number += 1
            current = key
            page = source.instruments(sub_category, current)
            log(f"instruments {sub_category} page {page_number}: {len(page.rows)} rows")
            new_ids = {r.instrument_id for r in page.rows} - seen_ids
            rows.extend(page.rows)
            key = page.next_key
            if key is None:
                break
            if key in seen_keys:
                raise BacktestError(f"instrument pagination key repeated on page {page_number}")
            if not new_ids:
                raise BacktestError(f"instrument list not advancing: page {page_number} brought "
                                    f"no new instrument and named a next page")
            seen_keys.add(key)
            seen_ids |= new_ids
    kept: dict[str, list[InstrumentLike]] = {}
    refused: list[dict[str, Any]] = []
    for row in rows:
        cause = universe_cause(row, cfg, settings)
        if cause is None:
            kept.setdefault(row.symbol, []).append(row)
        else:
            refused.append({**_instrument_record(row), "cause": cause})
    final: list[dict[str, Any]] = []
    for _symbol, listed in sorted(kept.items()):
        ids = {r.instrument_id for r in listed}
        if len(ids) > 1:
            refused.extend({**_instrument_record(r), "cause": "DUPLICATE_SYMBOL"} for r in listed)
        else:
            final.append(_instrument_record(listed[0]))
    _write_lines(out / UNIVERSE_REFUSED_FILE, refused)
    _write_lines(path, final)
    log(f"universe: {len(final)} symbols kept, {len(refused)} rows refused")
    return [r["symbol"] for r in final]


def _instrument_record(row: InstrumentLike) -> dict[str, Any]:
    return {"instrument_id": row.instrument_id, "symbol": row.symbol,
            "exchange_code": row.exchange_code, "currency": row.currency,
            "security_type": row.security_type, "status": row.status}


# ------------------------------------------------------------------------------- daily bars


def daily_window(calendar: SessionCalendar, first: date, last: date,
                 max_lookback_days: int) -> list[MarketDay]:
    """The sessions from `first` to `last` plus the one before `first` (its close is the
    previous close of the first day), oldest first."""
    days = sessions_between(calendar, first, last)
    if not days:
        raise BacktestError(f"no sessions between {first} and {last}")
    return sessions_before(calendar, days[0].ny_date, 1, max_lookback_days) + days


def daily_records(bars: Sequence[DailyLike], sessions: Sequence[MarketDay]) -> list[dict]:
    """Daily bars -> records keyed by New York session date. A label whose New York date is
    not one of the sessions asked for, or two bars of one symbol on one date, stop the step:
    the label convention would be wrong and every change computed from it too."""
    wanted = {d.ny_date for d in sessions}
    first = sessions[0].ny_date
    records: list[dict[str, Any]] = []
    seen: set[tuple[str, date]] = set()
    for bar in bars:
        day = ny_date_of(bar.time)
        if day < first:
            continue  # older than asked: count reached further back
        if day not in wanted:
            raise BacktestError(f"daily bar {bar.symbol} labelled {bar.time.isoformat()} maps to "
                                f"{day.isoformat()}, not a session of the window")
        if (bar.symbol, day) in seen:
            raise BacktestError(f"two daily bars for {bar.symbol} on {day.isoformat()}")
        seen.add((bar.symbol, day))
        records.append({"symbol": bar.symbol, "date": day.isoformat(),
                        "open": str(bar.open), "high": str(bar.high), "low": str(bar.low),
                        "close": str(bar.close), "volume": str(bar.volume)})
    return records


def fetch_daily(source: HistorySource, calendar: SessionCalendar, cfg: Config,
                settings: BacktestSettings, symbols: Sequence[str], first: date, last: date,
                out: Path, log: Log = print) -> Path:
    """Daily bars of every symbol for the window, in chunks of `[backtest] symbols_per_read`,
    one file per chunk under `daily/` (a rerun skips written chunks)."""
    sessions = daily_window(calendar, first, last, cfg.market_data.history_max_lookback_days)
    end = datetime.combine(last + ONE_DAY, wall_time(0), NEW_YORK)
    size = settings.symbols_per_read
    ordered = sorted(set(symbols))
    directory = out / DAILY_DIR
    chunks = [ordered[i:i + size] for i in range(0, len(ordered), size)]
    for number, chunk in enumerate(chunks):
        path = directory / f"{number:05d}.jsonl"
        if path.exists():
            continue
        bars = source.daily_bars(chunk, end, len(sessions))
        _write_lines(path, daily_records(bars, sessions))
        if number % 25 == 0:
            log(f"daily: chunk {number + 1} of {len(chunks)}, {source.requests} requests")
    log(f"daily: {len(chunks)} chunks in {directory}")
    return directory


def load_daily(directory: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.jsonl")):
        rows.extend(read_lines(path))
    return rows


# ------------------------------------------------------------------------------- minute bars


@dataclass
class _Cursor:
    symbol: str
    sessions: tuple[MarketDay, ...]  # contiguous, oldest first
    end: datetime
    pages: int = 0
    bars: dict[datetime, Bar] = field(default_factory=dict)
    done: bool = False
    complete: bool = False
    cause: str = ""

    @property
    def first_open(self) -> datetime:
        return self.sessions[0].regular_open


@dataclass(frozen=True)
class RunStatus:
    symbol: str
    first_session: str
    last_session: str
    sessions: int
    bars: int
    pages: int
    complete: bool
    cause: str
    empty_sessions: tuple[str, ...]


def needed_runs(pool_days: Iterable[date], all_sessions: Sequence[MarketDay],
                history_sessions: int) -> list[tuple[MarketDay, ...]]:
    """Each pool day plus its `history_sessions` previous sessions, merged into contiguous runs
    of `all_sessions` (which must cover them), oldest first."""
    index = {d.ny_date: i for i, d in enumerate(all_sessions)}
    wanted: set[int] = set()
    for day in pool_days:
        if day not in index:
            raise BacktestError(f"pool day {day} is not a session of the window")
        position = index[day]
        if position < history_sessions:
            raise BacktestError(f"window does not hold {history_sessions} sessions before {day}")
        wanted.update(range(position - history_sessions, position + 1))
    runs: list[list[MarketDay]] = []
    for position in sorted(wanted):
        if runs and index[runs[-1][-1].ny_date] == position - 1:
            runs[-1].append(all_sessions[position])
        else:
            runs.append([all_sessions[position]])
    return [tuple(run) for run in runs]


def _accept(cursor: _Cursor, page: Sequence[Bar], max_pages: int) -> None:
    cursor.pages += 1
    if not page:
        cursor.done, cursor.cause = True, "INCOMPLETE: no older bars"
        return
    last_close = cursor.sessions[-1].regular_close
    for bar in page:
        if bar.start < cursor.first_open or bar.start >= last_close:
            continue
        if not any(d.in_regular_session(bar.start) for d in cursor.sessions):
            cursor.done, cursor.cause = True, f"OUTSIDE_SESSION: {bar.start.isoformat()}"
            return
        known = cursor.bars.get(bar.start)
        if known is not None and known != bar:
            cursor.done, cursor.cause = True, f"CONFLICT: {bar.start.isoformat()}"
            return
        cursor.bars[bar.start] = bar
    oldest = min(b.start for b in page)
    if oldest <= cursor.first_open:
        cursor.done, cursor.complete = True, True
    elif oldest >= cursor.end:
        cursor.done, cursor.cause = True, "NO_PROGRESS"
    elif cursor.pages >= max_pages:
        cursor.done, cursor.cause = True, f"PAGE_LIMIT: {cursor.pages} pages"
    else:
        cursor.end = oldest


def _status(cursor: _Cursor) -> RunStatus:
    counts = {d.ny_date: 0 for d in cursor.sessions}
    for start in cursor.bars:
        counts[ny_date_of(start)] = counts.get(ny_date_of(start), 0) + 1
    empty = tuple(d.isoformat() for d, n in counts.items() if n == 0)
    return RunStatus(cursor.symbol, cursor.sessions[0].ny_date.isoformat(),
                     cursor.sessions[-1].ny_date.isoformat(), len(cursor.sessions),
                     len(cursor.bars), cursor.pages, cursor.complete, cursor.cause, empty)


def fetch_minutes(source: HistorySource, cfg: Config, settings: BacktestSettings,
                  runs_by_symbol: dict[str, list[tuple[MarketDay, ...]]], out: Path,
                  log: Log = print) -> None:
    """Regular-session M1 bars for every symbol's runs, one symbol per read, so a read sent
    again repeats one request and not a group's. Symbols are written in waves of `[backtest]
    symbols_per_wave`. Per symbol: `minutes/<SYMBOL>.jsonl` (replay bar format) and one status
    line per run in `minutes_status.jsonl`. A rerun skips symbols whose file exists and was read
    for the same runs. A wave's old bar files go first, then its status lines are written, then
    its bar files, so a file that exists always has its own status."""
    directory = out / MINUTES_DIR
    status_path = out / MINUTES_STATUS_FILE
    statuses = [s for s in load_statuses(out) if (directory / f"{s['symbol']}.jsonl").exists()]
    held: dict[str, list[tuple[str, str]]] = {}
    for status in statuses:
        held.setdefault(status["symbol"], []).append(
            (status["first_session"], status["last_session"]))
    todo = [s for s, runs in sorted(runs_by_symbol.items()) if held.get(s) != [
        (run[0].ny_date.isoformat(), run[-1].ny_date.isoformat()) for run in runs]]
    statuses = [s for s in statuses if s["symbol"] not in set(todo)]
    log(f"minutes: {len(todo)} of {len(runs_by_symbol)} symbols to fetch")
    for start in range(0, len(todo), settings.symbols_per_wave):
        wave = {s: [_Cursor(s, run, run[-1].regular_close) for run in runs_by_symbol[s]]
                for s in todo[start:start + settings.symbols_per_wave]}
        for symbol, cursors in wave.items():
            for cursor in cursors:
                while not cursor.done:
                    page = source.minute_bars([symbol], cursor.end,
                                              settings.minute_bars_per_page)
                    _accept(cursor, page, settings.minute_max_pages_per_run)
                statuses.append(asdict(_status(cursor)))
        for symbol in wave:
            (directory / f"{symbol}.jsonl").unlink(missing_ok=True)
        _write_lines(status_path, statuses)
        for symbol, cursors in wave.items():
            bars = sorted((b for c in cursors for b in c.bars.values()), key=lambda b: b.start)
            _write_lines(directory / f"{symbol}.jsonl", (bar_record(b) for b in bars))
        log(f"minutes: {start + len(wave)} of {len(todo)} symbols, {source.requests} requests")


def load_statuses(out: Path) -> list[dict[str, Any]]:
    path = out / MINUTES_STATUS_FILE
    return read_lines(path) if path.exists() else []
