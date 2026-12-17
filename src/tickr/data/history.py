"""Prior-session M1 history, many symbols per call: one read, refusals with one cause per
symbol, a per-day cache.

`HistoryReader.prior_sessions(symbols, before, sessions)` establishes, for each symbol, the
regular-session M1 bars of the `sessions` open trading days strictly before the New York date
`before`, oldest first. Today's bars are not included: they come from `MarketData.bars`.

How it reads: the symbols not yet known are read in ONE call
`MarketData.bars_before(symbols, end, count)`, `end` the regular close of the last wanted day
and `count` the regular-session minutes of the wanted days, so one answer holds each symbol's
whole window (the source applies its own request limits). When the call is refused for an
unknown symbol (`SymbolsRefused`), it is split until that symbol is alone
(`read_without_refused`, like discovery) and it alone is refused (SYMBOL_REFUSED).

The answer is a `HistoryRead`: the histories found, the refusals (per symbol: one symbol's
refusal never fails another), and the error that stopped the rest, if any: `DelayedData` or a
failed read stop the call; symbols settled before it are kept (memory and disk), the others are
simply not in the answer and are asked again next time. One symbol's own failed answer is no
such error: it refuses that symbol alone (BARS_REFUSED).

Refusals (`HistoryUnavailable`, one `HistoryCause`), never a silent partial answer:
- CALENDAR: the calendar cannot say which days were sessions (out of coverage, invalid);
- LOOKBACK: fewer than `sessions` open days within `max_lookback_days` before `before`;
- NO_PROGRESS: the answer held a bar of the symbol at or after the end (end time not applied);
- INCOMPLETE: the answer held no bar of the symbol;
- EMPTY_SESSION: a wanted session has no bar at all (not listed yet, halted all day);
- OUTSIDE_SESSION: a bar inside the window starts outside every wanted regular session;
- CONFLICT: two different bars for the same symbol and minute;
- SYMBOL_REFUSED: the bars route refused the symbol as unknown;
- BARS_REFUSED: the source refused this symbol's own answer (`SymbolReadsRefused`: a failed or
  unreadable read of its bars); the other symbols of the call are settled as usual, and this
  refusal is not kept: the next ask reads the symbol again;
- CACHE, INVALID_REQUEST: see below and the argument checks.

A minute with no bar inside a session is not a refusal: thin symbols do not trade every minute.

Cache: on disk at `<directory>/<before>/<symbol>-<sessions>.jsonl`, in the replay bar format,
written whole through a temporary file, and in memory for at most `memory_symbols` histories, the
most recently asked (one history of 5 sessions is about 2 MB; the pre-open preload alone reads
several hundred symbols, so an unbounded memory cache grew the bot by a history per new symbol
all day). A history pushed out of memory is read again from its file, with no request, and
counted in `HistoryRead.reloads` (the evaluation journals them per minute: a cap below what one
minute asks reads files all day instead of growing). A reader without a directory never pushes
a history out (it would be fetched again). A cache file deleted mid-day is fetched again on the
next ask of a history no longer in memory (read from the source once more). A cache file that
does not parse, or a failed write, is refused as CACHE; a bad file is never silently
re-fetched over. A fetched history whose write failed stays in memory all day (it has no file),
so it is not read twice. Refusals are kept all day (they hold no bars), except CACHE and
BARS_REFUSED (`HistoryCause.kept_all_day`).
"""

from __future__ import annotations

import json
import os
import re
import threading
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from tickr.broker.base import BrokerError
from tickr.calendar import (
    CalendarCause,
    CalendarRefused,
    MarketDay,
    SessionCalendar,
    ny_date_of,
)
from tickr.config import Config
from tickr.data.base import (
    MarketData,
    MarketDataError,
    SymbolReadsRefused,
    read_without_refused,
)
from tickr.data.capture import bar_record
from tickr.replay.bars import parse_bar
from tickr.replay.errors import BarFileError
from tickr.types import Bar

MINUTE = timedelta(minutes=1)  # one M1 bar (unit factor)

# Symbols are used in cache file names; anything else is refused rather than escaped.
SYMBOL_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9.\-]*$")
NOT_A_SESSION = frozenset({CalendarCause.WEEKEND, CalendarCause.HOLIDAY})


class HistoryCause(StrEnum):
    CALENDAR = "CALENDAR"
    LOOKBACK = "LOOKBACK"
    NO_PROGRESS = "NO_PROGRESS"
    INCOMPLETE = "INCOMPLETE"
    EMPTY_SESSION = "EMPTY_SESSION"
    OUTSIDE_SESSION = "OUTSIDE_SESSION"
    CONFLICT = "CONFLICT"
    SYMBOL_REFUSED = "SYMBOL_REFUSED"
    BARS_REFUSED = "BARS_REFUSED"
    CACHE = "CACHE"
    INVALID_REQUEST = "INVALID_REQUEST"

    @property
    def kept_all_day(self) -> bool:
        """Whether the reader answers this refusal again all day without a read. CACHE (a file
        it could not use) and BARS_REFUSED (the source failed this symbol's read) are asked
        again: the next read may succeed."""
        return self not in (HistoryCause.CACHE, HistoryCause.BARS_REFUSED)


class HistoryUnavailable(MarketDataError):
    """Prior-session history could not be established; `cause` says why."""

    def __init__(self, symbol: str, cause: HistoryCause, detail: str) -> None:
        super().__init__(f"{symbol}: {cause}: {detail}")
        self.symbol = symbol
        self.cause = cause
        self.detail = detail


@dataclass(frozen=True)
class SessionHistory:
    symbol: str
    sessions: tuple[date, ...]  # New York dates, oldest first
    bars: tuple[Bar, ...]  # regular-session bars of those dates, oldest first
    pages: int  # provider reads made (0 when served from cache, 1 when read)

    def bars_of(self, day: date) -> tuple[Bar, ...]:
        """Bars of one of the sessions (by New York date of the session). Grouped once per
        history: the bot loop asks for every session of every symbol each minute."""
        if day not in self.sessions:
            raise KeyError(day)
        return self._by_day().get(day, ())

    def _by_day(self) -> dict[date, tuple[Bar, ...]]:
        cached: dict[date, tuple[Bar, ...]] | None = self.__dict__.get("_grouped")
        if cached is None:
            grouped: dict[date, list[Bar]] = {}
            for bar in self.bars:
                grouped.setdefault(ny_date_of(bar.start), []).append(bar)
            cached = {d: tuple(b) for d, b in grouped.items()}
            object.__setattr__(self, "_grouped", cached)  # frozen: a derived cache only
        return cached


@dataclass(frozen=True)
class HistorySettings:
    max_lookback_days: int
    memory_symbols: int  # most histories kept in memory (the rest are read from disk)

    @classmethod
    def from_config(cls, config: Config) -> HistorySettings:
        md = config.market_data
        return cls(md.history_max_lookback_days, md.history_memory_symbols)


@dataclass(frozen=True)
class HistoryRead:
    """The answer of one `HistoryReader.prior_sessions` call. A symbol asked is in `found`, in
    `refused`, or in neither: then `error` stopped the call before it was established."""

    found: dict[str, SessionHistory]
    refused: dict[str, HistoryUnavailable]
    error: MarketDataError | BrokerError | None  # DelayedData, a failed read
    requests: int  # source reads answered in this call
    reloads: int = 0  # histories read again from their file after being pushed out of memory


class HistoryReader:
    """Thread safe: called from the bot loop (the strategy's evaluation) and from the pre-open
    preload's thread. One lock guards memory, refusals, the shared bar starts and the disk cache
    (loads and writes); the provider request runs outside it, so a call that waits on the
    provider never holds another call back. Two calls missing one symbol at once both read it
    and settle the same history.

    A refusal is remembered in memory for the (symbol, day, sessions) and answered again without
    reads; DelayedData and a failed read are not refusals and are not kept.
    A failed disk write keeps the history in memory but is not remembered as a refusal (CACHE),
    and neither is a symbol whose own read the source refused (BARS_REFUSED).
    INVALID_REQUEST is not remembered either (no request was made)."""

    def __init__(self, source: MarketData, calendar: SessionCalendar,
                 settings: HistorySettings, directory: Path | None) -> None:
        self._source = source
        self._calendar = calendar
        self._settings = settings
        self._directory = directory
        self._lock = threading.Lock()
        # Histories, least recently asked first, and refusals; `_unstored`: keys whose disk
        # write failed, never pushed out (they have no file).
        self._memory: OrderedDict[tuple[str, date, int], SessionHistory] = OrderedDict()
        self._refusals: dict[tuple[str, date, int], HistoryUnavailable] = {}
        self._unstored: set[tuple[str, date, int]] = set()
        self._pushed: set[tuple[str, date, int]] = set()  # pushed out, not read back yet
        # Bar starts kept once for every history of the day asked on (`_shared`).
        self._starts: dict[datetime, datetime] = {}
        self._starts_day: date | None = None

    @classmethod
    def from_config(cls, config: Config, source: MarketData,
                    calendar: SessionCalendar) -> HistoryReader:
        directory = (config.root / config.run.data_dir / config.market_data.history_dir
                     / config.environment_name)
        return cls(source, calendar, HistorySettings.from_config(config), directory)

    def prior_sessions(self, symbols: Sequence[str], before: date, sessions: int) -> HistoryRead:
        """Prior sessions of every symbol in `symbols` (the ones not known yet are read in one
        call, in this order). See the module docstring."""
        found: dict[str, SessionHistory] = {}
        refused: dict[str, HistoryUnavailable] = {}
        counter = [0]
        reloads = 0
        error: MarketDataError | BrokerError | None = None
        with self._lock:
            # A new New York day drops older entries: the cache is per day asked on.
            for old in [k for k in self._memory if k[1] != before]:
                del self._memory[old]
            self._refusals = {k: v for k, v in self._refusals.items() if k[1] == before}
            self._unstored = {k for k in self._unstored if k[1] == before}
            self._pushed = {k for k in self._pushed if k[1] == before}
            if self._starts_day != before:
                self._starts, self._starts_day = {}, before
            missing: list[str] = []
            days: list[MarketDay] | None = None
            for symbol in dict.fromkeys(symbols):
                if not SYMBOL_PATTERN.match(symbol):
                    refused[symbol] = HistoryUnavailable(symbol, HistoryCause.INVALID_REQUEST,
                                                         f"symbol {symbol!r} not allowed")
                    continue
                if isinstance(sessions, bool) or not isinstance(sessions, int) or sessions < 1:
                    refused[symbol] = HistoryUnavailable(
                        symbol, HistoryCause.INVALID_REQUEST,
                        f"sessions must be a positive int, got {sessions!r}")
                    continue
                key = (symbol, before, sessions)
                refusal = self._refusals.get(key)
                if refusal is not None:
                    refused[symbol] = refusal
                    continue
                cached = self._memory.get(key)
                if cached is not None:
                    self._memory.move_to_end(key)
                    found[symbol] = cached
                    continue
                try:
                    days = self._sessions_before(symbol, before, sessions)
                    history = self._load(symbol, before, sessions, days)
                except HistoryUnavailable as exc:
                    self._refuse(refused, before, sessions, exc)
                    continue
                if history is None:
                    missing.append(symbol)
                else:
                    if key in self._pushed:
                        reloads += 1
                    self._remember(key, history)
                    found[symbol] = history
        if missing:
            # The provider is read without the lock, so a reader on another thread (the
            # pre-open preload) never holds the trading thread's history reads behind its
            # request; a symbol both ask for at once is read twice and settled the same way.
            assert days is not None  # the same days for every symbol of one call
            unknown: list[str] = []
            failed: dict[str, str] = {}
            answer: list[Bar] = []
            try:
                answer = self._read(missing, days, unknown, failed, counter)
            except (MarketDataError, BrokerError) as exc:  # DelayedData, a failed read
                error = exc
            with self._lock:
                for symbol in unknown:
                    self._refuse(refused, before, sessions, HistoryUnavailable(
                        symbol, HistoryCause.SYMBOL_REFUSED,
                        "the bars route refused the symbol as unknown"))
                for symbol, cause in failed.items():
                    self._refuse(refused, before, sessions, HistoryUnavailable(
                        symbol, HistoryCause.BARS_REFUSED, cause))
                if error is None:
                    try:
                        self._settle(missing, days, before, sessions, answer,
                                     set(unknown) | set(failed), found, refused)
                    except MarketDataError as exc:  # bars of a symbol not asked for
                        error = exc
        return HistoryRead(found, refused, error, counter[0], reloads)

    def _remember(self, key: tuple[str, date, int], history: SessionHistory) -> None:
        """Keep `history` as the most recently asked; push out the least recently asked
        histories that have a file while more than `memory_symbols` are held. Without a
        directory there are no files: nothing is pushed out."""
        self._pushed.discard(key)
        self._memory[key] = history
        self._memory.move_to_end(key)
        if self._directory is None:
            return
        excess = len(self._memory) - self._settings.memory_symbols
        for old in [k for k in self._memory if k not in self._unstored]:
            if excess <= 0:
                break
            del self._memory[old]
            self._pushed.add(old)
            excess -= 1

    def _refuse(self, refused: dict[str, HistoryUnavailable], before: date, sessions: int,
                exc: HistoryUnavailable) -> None:
        if exc.cause.kept_all_day:
            self._refusals[(exc.symbol, before, sessions)] = exc  # same answer all day
        refused[exc.symbol] = exc

    # -- calendar
    def _sessions_before(self, symbol: str, before: date, sessions: int) -> list[MarketDay]:
        days: list[MarketDay] = []
        for back in range(1, self._settings.max_lookback_days + 1):
            try:
                days.append(self._calendar.day(before - timedelta(days=back)))
            except CalendarRefused as refused:
                if refused.cause in NOT_A_SESSION:
                    continue
                raise HistoryUnavailable(symbol, HistoryCause.CALENDAR, str(refused)) from None
            if len(days) == sessions:
                return list(reversed(days))
        raise HistoryUnavailable(
            symbol, HistoryCause.LOOKBACK,
            f"{len(days)} of {sessions} sessions within {self._settings.max_lookback_days} days "
            f"before {before.isoformat()}")

    # -- provider
    def _read(self, batch: list[str], days: list[MarketDay], unknown: list[str],
              failed: dict[str, str], counter: list[int]) -> list[Bar]:
        """The whole window of every symbol of `batch` in one call (split around a symbol the
        route refuses as unknown, which goes to `unknown` at once; a symbol whose own answer the
        source refused goes to `failed` with its cause, the others' bars kept). Touches no
        state."""
        end = days[-1].regular_close
        count = sum(int((d.regular_close - d.regular_open) / MINUTE) for d in days)

        def read(symbols: Sequence[str]) -> list[Bar]:
            counter[0] += 1  # answered, also when refused whole for an unknown symbol
            try:
                return self._source.bars_before(symbols, end, count)
            except SymbolReadsRefused as exc:
                failed.update(exc.refused)
                return exc.rows

        return read_without_refused(read, batch, unknown.append)

    def _settle(self, batch: list[str], days: list[MarketDay], before: date, sessions: int,
                answer: list[Bar], unknown: set[str], found: dict[str, SessionHistory],
                refused: dict[str, HistoryUnavailable]) -> None:
        """Settle each symbol of `batch` from the answer (memory, disk, `found` or
        `refused`). Under the lock."""
        end = days[-1].regular_close
        stray = sorted({b.symbol for b in answer} - set(batch))
        if stray:
            raise MarketDataError(f"history read: bars of {', '.join(stray)} not requested")
        grouped: dict[str, list[Bar]] = {}
        for bar in answer:  # grouped once: linear in the bars read
            grouped.setdefault(bar.symbol, []).append(bar)
        for symbol in [s for s in batch if s not in unknown]:
            try:
                bars = self._received(symbol, grouped.get(symbol, []), end)
                history = SessionHistory(symbol, tuple(d.ny_date for d in days),
                                         self._shared(self._window(symbol, days, bars)), 1)
            except HistoryUnavailable as exc:
                self._refuse(refused, before, sessions, exc)
                continue
            key = (symbol, before, sessions)
            try:
                self._store(before, sessions, history)
            except HistoryUnavailable as exc:
                self._unstored.add(key)  # no file: memory serves it all day
                self._remember(key, history)
                refused[symbol] = exc  # CACHE: not remembered, memory serves next time
                continue
            self._remember(key, history)
            found[symbol] = history

    @staticmethod
    def _received(symbol: str, bars: list[Bar], end: datetime) -> list[Bar]:
        """One symbol's bars of the answer, checked: some, all before `end`, one per minute."""
        if not bars:
            raise HistoryUnavailable(symbol, HistoryCause.INCOMPLETE,
                                     f"no bar before {end.isoformat()}")
        kept: dict[datetime, Bar] = {}
        for bar in bars:
            if bar.start >= end:
                raise HistoryUnavailable(
                    symbol, HistoryCause.NO_PROGRESS,
                    f"bar {bar.start.isoformat()} not before {end.isoformat()}")
            known = kept.get(bar.start)
            if known is not None and known != bar:
                raise HistoryUnavailable(symbol, HistoryCause.CONFLICT,
                                         f"two different bars at {bar.start.isoformat()}")
            kept[bar.start] = bar
        return list(kept.values())

    @staticmethod
    def _window(symbol: str, days: list[MarketDay], bars: Iterable[Bar]) -> tuple[Bar, ...]:
        first_open, last_close = days[0].regular_open, days[-1].regular_close
        kept: list[Bar] = []
        per_day = {d.ny_date: 0 for d in days}
        for bar in sorted(bars, key=lambda b: b.start):
            if bar.start < first_open or bar.start >= last_close:
                continue  # older or newer than the window: not asked for
            day = next((d for d in days if d.in_regular_session(bar.start)), None)
            if day is None:
                raise HistoryUnavailable(symbol, HistoryCause.OUTSIDE_SESSION,
                                         f"bar at {bar.start.isoformat()} is in no session")
            per_day[day.ny_date] += 1
            kept.append(bar)
        empty = [d.isoformat() for d, n in per_day.items() if n == 0]
        if empty:
            raise HistoryUnavailable(symbol, HistoryCause.EMPTY_SESSION,
                                     f"no bars on {', '.join(empty)}")
        return tuple(kept)

    def _shared(self, bars: tuple[Bar, ...]) -> tuple[Bar, ...]:
        """`bars` rebuilt so that equal values are one object: within the history, each price,
        volume and the symbol (a value is the same when its type and text are, so "12.3" and
        "12.30" stay apart and every bar keeps exactly what was read); across the day's
        histories, each start. A bar built field by field holds about 790 bytes, shared about
        215 (synthetic 5-session histories, tests/data/test_history.py keeps the sharing): the
        histories in memory, and the observer process's copies of them (pickle keeps sharing
        within one message), are the bot's largest holding."""
        values: dict[tuple[type, str], Any] = {}
        starts = self._starts
        out = []
        for bar in bars:
            prices = (bar.open, bar.high, bar.low, bar.close, bar.volume)
            out.append(Bar(values.setdefault((str, bar.symbol), bar.symbol),
                           starts.setdefault(bar.start, bar.start),
                           *(values.setdefault((type(v), str(v)), v) for v in prices)))
        return tuple(out)

    # -- disk cache
    def _path(self, before: date, symbol: str, sessions: int) -> Path | None:
        if self._directory is None:
            return None
        return self._directory / before.isoformat() / f"{symbol}-{sessions}.jsonl"

    def _load(self, symbol: str, before: date, sessions: int,
              days: list[MarketDay]) -> SessionHistory | None:
        path = self._path(before, symbol, sessions)
        if path is None or not path.exists():
            return None
        bars: list[Bar] = []
        try:
            with open(path, encoding="utf-8") as handle:
                for number, text in enumerate(handle, start=1):
                    bars.append(parse_bar(str(path), number, text))
        except (OSError, BarFileError) as exc:
            raise HistoryUnavailable(symbol, HistoryCause.CACHE, str(exc)) from exc
        if any(b.symbol != symbol for b in bars):
            raise HistoryUnavailable(symbol, HistoryCause.CACHE, f"{path}: another symbol")
        return SessionHistory(symbol, tuple(d.ny_date for d in days),
                              self._shared(self._window(symbol, days, bars)), 0)

    def _store(self, before: date, sessions: int, history: SessionHistory) -> None:
        path = self._path(before, history.symbol, sessions)
        if path is None:
            return
        text = "".join(json.dumps(bar_record(b), separators=(",", ":"), sort_keys=True) + "\n"
                       for b in history.bars)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            partial = path.with_suffix(".partial")  # written under the lock: one writer
            partial.write_text(text, encoding="utf-8")
            os.replace(partial, path)
        except OSError as exc:
            raise HistoryUnavailable(history.symbol, HistoryCause.CACHE,
                                     f"cannot write {path}: {exc}") from exc
