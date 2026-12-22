"""The bot's M1 bars from Massive: today's minute aggregates (`AM.*`) as the shared stream
(`model.stream.SharedStream`) delivers them, and prior sessions from Massive's REST aggregates.

`StreamBars` is the stream's bar sink (`model.stream.GapBarSink`: `add`, `down`, `gap`,
`refusal`) and serves the two bar reads of `data.base.MarketData`:

- `bars(symbols, count, session=...)`: the latest `count` bars of today's `session` (pre-market
  04:00 to the regular open, the regular session, post-market to 20:00, as the bot's calendar
  says for the day) per symbol, oldest first, from the stream.
- `bars_before(symbols, end, count)`: the latest `count` regular-session bars per symbol that
  start before `end`, from REST aggregates (`/v2/aggs/ticker/<symbol>/range/1/minute`), for the
  prior-session history (`data.history`). The stream holds today only.

Holes. Bars the stream did not deliver are a hole, bounded in event time like the model's
`DayBars`: from the latest minute received before the drop (the day's 04:00 when none) through
the first minute received after the stream is back, both inclusive (a minute's bars arrive as a
burst, so both edge minutes may be partial). The bot's start is a hole from 04:00 too: the
stream begins mid-day. A hole is repaired per symbol, the first time a read needs that symbol,
by one REST aggregates read of the whole range; a REST bar replaces the stream's of its minute,
and a delivered bar of a minute REST does not return stays. Until a hole's last minute is
known and has ended `[massive] bars_backfill_settle_seconds` ago (so the REST aggregate of
that minute is complete), every `bars` read refuses
(`BarsRefused`, cause `bars_gap`): the bars are not guessed. A failed repair read refuses
(`bars_backfill_failed`) and is tried again by the next read. REST is read only for holes and
for prior sessions; there is no other fallback.

The day is the clock's New York day: it turns when the clock does, never because a bar says
so, and a bar of another day (earlier, or stamped ahead of the clock) is counted
(`counts["bars_not_today"]`) and dropped.

A symbol outside `known` (the universe of tickers Massive lists) is refused as
`SymbolsRefused`, the same refusal the reads of `data.base` give for an unknown symbol, so the
callers' splitting (`read_without_refused`) finds it.
"""

from __future__ import annotations

import bisect
import collections
import threading
import time
from array import array
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from tickr.calendar import CalendarRefused, MarketDay, SessionCalendar, ny_date_of
from tickr.config import Config
from tickr.data.base import (
    MarketDataError,
    ScreenerSession,
    SessionRead,
    SymbolReadsRefused,
    SymbolsRefused,
)
from tickr.model.errors import ModelRefused
from tickr.model.massive import Reference
from tickr.types import Bar

NS_PER_MS = 10**6  # unit factor
MS_PER_MINUTE = 60_000  # unit factor
ROUTE = "massive_bars"  # the route named in a SymbolsRefused
AGGS_PATH = "/v2/aggs/ticker/{symbol}/range/1/minute/{start}/{end}"  # Massive REST protocol
CLOSED_DAYS = ("WEEKEND", "HOLIDAY")  # calendar causes of a day without sessions


class BarsRefused(MarketDataError):
    """A bars read refused with one cause: `bars_gap` (a hole not repaired yet),
    `bars_backfill_failed` (its REST read failed), `bars_day` (the calendar has no sessions for
    the day asked), `bars_unreadable` (a bar that cannot be read)."""

    def __init__(self, cause: str, detail: str) -> None:
        super().__init__(f"{cause}: {detail}")
        self.cause = cause
        self.detail = detail


@dataclass
class Hole:
    """Minutes the stream did not deliver: [first_ms, last_ms] (minute starts, Unix ms, both
    inclusive). `last_ms` is None until the first bar after the stream came back arrives;
    `up_ns` is None while the stream is down."""

    first_ms: int
    down_ns: int
    cause: str
    up_ns: int | None = None
    last_ms: int | None = None


def _bar(symbol: str, start_ms: int, row: Mapping[str, Any], keys: tuple[str, ...]) -> Bar:
    """A Bar from an AM message or a REST aggregate (`keys`: open, high, low, close, volume)."""
    try:
        o, h, low, c, v = (Decimal(str(row[k])) for k in keys)
    except (KeyError, ArithmeticError, ValueError, TypeError) as exc:
        raise BarsRefused("bars_unreadable", f"{symbol} at {start_ms}") from exc
    return Bar(symbol=symbol, start=datetime.fromtimestamp(start_ms / 1000, UTC),
               open=o, high=h, low=low, close=c, volume=v)


VALUES = 5  # open, high, low, close, volume: numbers per bar on a tape
AM_KEYS = ("o", "h", "l", "c", "v")  # Massive AM message: open, high, low, close, volume
AGG_KEYS = ("o", "h", "l", "c", "v")  # Massive REST aggregate: the same letters
# The model's flat-file bar columns (features.BAR_COLUMNS between ticker and window_start) and
# their place among a tape's five values.
FEATURE_COLUMNS = (("volume", 4), ("open", 0), ("close", 3), ("high", 1), ("low", 2))
START = "start"  # the hole cause of the bot's own start


class _Tape:
    """One symbol's bars of the day as plain numbers: minute starts (Unix ms) ascending, five
    values per bar (open, high, low, close, volume, as the message carried them) and which of
    them were whole numbers, so a bar built from the tape equals the one built from the message
    (`Decimal(str(value))` of the same number). About 50 bytes a bar instead of a Bar object."""

    __slots__ = ("starts", "values", "whole", "revision")

    def __init__(self) -> None:
        self.starts = array("q")
        self.values = array("d")
        self.whole = array("B")
        self.revision = 0  # counts the changes that were not appends at the end

    def put(self, start_ms: int, values: Sequence[float], whole: int) -> None:
        """The bar of `start_ms`: appended, or replacing the one of the same minute (unless it
        is equal), or put in its place among later ones."""
        n = len(self.starts)
        if n and start_ms <= self.starts[-1]:
            i = bisect.bisect_left(self.starts, start_ms)
            if i < n and self.starts[i] == start_ms:
                new = array("d", values)
                if self.values[i * VALUES:(i + 1) * VALUES] == new and self.whole[i] == whole:
                    return
                self.values[i * VALUES:(i + 1) * VALUES] = new
                self.whole[i] = whole
                self.revision += 1
                return
            self.revision += 1
            self.starts.insert(i, start_ms)
            for k, value in enumerate(values):
                self.values.insert(i * VALUES + k, value)
            self.whole.insert(i, whole)
            return
        self.starts.append(start_ms)
        self.values.extend(values)
        self.whole.append(whole)

    def bar(self, symbol: str, i: int) -> Bar:
        mask = self.whole[i]
        return Bar(symbol, datetime.fromtimestamp(self.starts[i] / 1000, UTC), *(
            Decimal(str(int(v)) if mask >> k & 1 else str(v))
            for k, v in enumerate(self.values[i * VALUES:(i + 1) * VALUES])))

    def span(self, first_ms: int, end_ms: int) -> tuple[int, int]:
        """Indices [i, j) of the bars starting in [first_ms, end_ms)."""
        return (bisect.bisect_left(self.starts, first_ms),
                bisect.bisect_left(self.starts, end_ms))


def _numbers(symbol: str, start_ms: int, row: Mapping[str, Any],
             keys: tuple[str, ...]) -> tuple[list[float], int]:
    """The five values of an AM message as floats, and a mask of those that were whole
    numbers; a value that is not a number is unreadable."""
    values: list[float] = []
    whole = 0
    for k, key in enumerate(keys):
        value = row.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise BarsRefused("bars_unreadable", f"{symbol} at {start_ms}")
        if isinstance(value, int):
            whole |= 1 << k
        values.append(float(value))
    return values, whole


def _feature_frame(parts: Sequence[tuple[str, Any, Any, Any]]) -> Any:
    """The flat-file frame of (symbol, starts, values, whole) tape slices (`feature_read`)."""
    import numpy as np
    import pandas as pd

    count = [len(p[1]) for p in parts]
    starts = np.concatenate([np.frombuffer(p[1], np.int64) for p in parts]
                            or [np.zeros(0, np.int64)])
    values = np.concatenate([np.frombuffer(p[2], np.float64) for p in parts]
                            or [np.zeros(0)]).reshape(-1, VALUES)
    whole = np.concatenate([np.frombuffer(p[3], np.uint8) for p in parts]
                           or [np.zeros(0, np.uint8)])
    cols: dict[str, Any] = {"ticker": np.repeat(np.array([p[0] for p in parts], dtype=object),
                                                count)}
    for name, k in FEATURE_COLUMNS:
        v = values[:, k]
        cols[name] = v.astype(np.int64) if bool(((whole >> k) & 1).all()) else v
    cols["window_start"] = starts * NS_PER_MS
    return pd.DataFrame(cols)


class StreamBars:
    """Today's M1 bars from the stream and prior sessions from REST (module text). Thread safe:
    the stream's bar lane calls `add`, `down` and `gap`; the bot loop and discovery the reads.

    Memory: every symbol's bars of the day are kept as numbers (`_Tape`, about 50 bytes a bar:
    some million bars a full-market day). A symbol a read asks for is kept as Bar objects too,
    for the rest of the day (the reads serve the same objects until a bar is replaced): its day
    so far is built from its tape, and only the holes are read from REST
    (`[massive] rest_read_workers` reads at once)."""

    def __init__(self, cfg: Config, calendar: SessionCalendar, known: Callable[[str], bool],
                 reference: Reference | None = None,
                 clock: Callable[[], int] = time.time_ns) -> None:
        self.m = cfg.massive
        self.calendar = calendar
        self.known = known
        self.reference = reference if reference is not None else Reference(cfg)
        self.clock = clock
        self._lock = threading.Lock()
        self._day = self._today()
        self._tapes: dict[str, _Tape] = {}  # every symbol of the day
        self._latest_ms: int | None = None
        self._arrived_ns: int | None = None  # receipt of the latest bar of any symbol
        # the bot starts mid-day: everything before the first bar it receives is a hole
        self._holes: list[Hole] = [Hole(self._day_start_ms(), clock(), START, up_ns=clock())]
        self._repaired: dict[str, set[int]] = {}  # symbol -> indices of the holes repaired
        self._revision = 0  # changes of any tape that were not appends at its end (feature_read)
        self.counts: collections.Counter[str] = collections.Counter()

    # --- the stream side (model.stream.GapBarSink) ------------------------------------------

    def _day_start_ms(self) -> int:
        """04:00 New York of today (the bot's day boundary) in Unix ms; a day without sessions
        starts at its midnight (no bar of it is ever served)."""
        try:
            opening = self.calendar.day(self._day).premarket_open
        except CalendarRefused:
            opening = datetime(self._day.year, self._day.month, self._day.day, tzinfo=UTC)
        return int(opening.timestamp() * 1000)

    def add(self, message: Mapping[str, Any], arrived: int) -> None:
        """One AM message received at `arrived` (wall ns). A bar of a later New York day starts
        that day (yesterday's bars are dropped); one of an earlier day is dropped."""
        try:
            symbol, start_ms = str(message["sym"]), int(message["s"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ModelRefused("stream_message_unreadable", "an AM message") from exc
        try:
            values, whole = _numbers(symbol, start_ms, message, AM_KEYS)
        except BarsRefused as exc:
            raise ModelRefused("stream_message_unreadable", exc.detail) from exc
        day = ny_date_of(datetime.fromtimestamp(start_ms / 1000, UTC))
        with self._lock:
            self._follow_clock()
            if day != self._day:  # an earlier day, or one ahead of the clock: never served
                self.counts["bars_not_today"] += 1
                return
            self._arrived_ns = arrived
            tape = self._tapes.get(symbol)
            if tape is None:
                tape = self._tapes[symbol] = _Tape()
            self._put(tape, start_ms, values, whole)
            if self._latest_ms is None or start_ms > self._latest_ms:
                self._latest_ms = start_ms
            for hole in self._holes:
                if hole.last_ms is None and hole.up_ns is not None and arrived >= hole.up_ns:
                    hole.last_ms = max(start_ms, hole.first_ms)

    def _today(self) -> date:
        return ny_date_of(datetime.fromtimestamp(self.clock() / 1e9, UTC))

    def _follow_clock(self) -> None:
        """Under the lock: the sink's day is the clock's New York day, rolled when it turns (a
        bar never moves it, so one stamped ahead cannot drop today's)."""
        today = self._today()
        if today > self._day:
            self._roll(today)

    def _roll(self, day: date) -> None:
        """A new New York day: yesterday's bars go; a hole still open carries over from the new
        day's start."""
        open_hole = next((h for h in self._holes if h.last_ms is None), None)
        self._day, self._latest_ms = day, None
        self._tapes, self._repaired, self._holes = {}, {}, []
        self._revision += 1
        if open_hole is not None:
            self._holes.append(Hole(self._day_start_ms(), open_hole.down_ns, open_hole.cause,
                                    up_ns=open_hole.up_ns))

    def _put(self, tape: _Tape, start_ms: int, values: Sequence[float], whole: int) -> None:
        """Under the lock: `tape.put`, counting a change that was not an append."""
        before = tape.revision
        tape.put(start_ms, values, whole)
        self._revision += tape.revision - before

    def down(self, down: int, cause: str) -> None:
        """The connection dropped at `down` (wall ns): a hole opens from the latest minute
        received (the day's start when none)."""
        with self._lock:
            first = self._latest_ms if self._latest_ms is not None else self._day_start_ms()
            self._holes.append(Hole(first, down, cause))

    def gap(self, down: int, up: int, cause: str) -> None:
        """The bars are subscribed again at `up`: the hole's last minute is the first one that
        arrives from then on."""
        with self._lock:
            for hole in self._holes:
                if hole.down_ns == down and hole.up_ns is None:
                    hole.up_ns = up

    def last_arrival_ns(self) -> int | None:
        """When the latest bar of today (of any symbol) was received, None before the first."""
        with self._lock:
            return self._arrived_ns

    def refusal(self, cutoff: Any) -> str | None:
        """`bars_gap` while a hole has no known last minute (the stream is down or has sent no
        bar since it came back), else None. Per-symbol repairs are the reads' business."""
        with self._lock:
            return "bars_gap" if any(h.last_ms is None for h in self._holes) else None

    # --- the model's reads (tickr.model.features.incremental.BarTape) ---------------------

    def feature_refusal(self) -> str | None:
        """`bars_gap` when today's bars may lack a bar of any symbol: any hole of the day, except
        the bot's own start while it was already up before the day began. The model reads the
        whole market, and a REST repair is per symbol, so a repaired hole still refuses."""
        with self._lock:
            self._follow_clock()
            start_ns = self._day_start_ms() * NS_PER_MS
            for hole in self._holes:
                if hole.cause == START and hole.up_ns is not None and hole.up_ns <= start_ns:
                    continue
                return "bars_gap"
        return None

    def feature_read(self, day: str, first_ms: int, end_ms: int,
                     symbols: Sequence[str] | None = None) -> tuple[Any, int, int]:
        """One consistent read for the model's features: the bars starting in [first_ms,
        end_ms) of `symbols` (None = every symbol) as the flat-file frame the feature code reads
        (`features.BAR_COLUMNS`, symbol by symbol, minutes ascending), the count of every
        symbol's bars starting before `first_ms`, and the revision (changes that were not appends
        at a tape's end, a day's turn included). A column holds integers when every value of it
        came as a whole number, as a frame built from the messages would. Another day than
        `day` refuses (`live_day_mismatch`)."""
        with self._lock:
            self._follow_clock()
            if self._day.isoformat() != day:
                raise ModelRefused("live_day_mismatch", f"bars {self._day}, day {day}")
            before = sum(bisect.bisect_left(t.starts, first_ms) for t in self._tapes.values())
            names = self._tapes if symbols is None else [s for s in symbols if s in self._tapes]
            parts = []
            for symbol in names:
                tape = self._tapes[symbol]
                i, j = tape.span(first_ms, end_ms)
                if j > i:
                    parts.append((symbol, tape.starts[i:j], tape.values[i * VALUES:j * VALUES],
                                  tape.whole[i:j]))
            revision = self._revision
        return _feature_frame(parts), before, revision

    # --- the reads (data.base.MarketData) ---------------------------------------------------

    def _check_known(self, symbols: Sequence[str]) -> None:
        for symbol in symbols:
            if not self.known(symbol):
                raise SymbolsRefused(ROUTE, None, "unknown_symbol")

    def _aggregates(self, symbol: str, first_ms: int, last_ms: int) -> list[Bar]:
        """The REST minute aggregates of `symbol` starting in [first_ms, last_ms], unadjusted
        (the stream's prices), oldest first."""
        path = AGGS_PATH.format(symbol=symbol, start=first_ms, end=last_ms)
        try:
            rows = self.reference.listing(path, {"adjusted": "false", "sort": "asc"})
        except ModelRefused as exc:
            raise BarsRefused("bars_backfill_failed", f"{symbol}: {exc.cause}") from exc
        out = []
        for row in rows:
            if not isinstance(row, Mapping) or isinstance(row.get("t"), bool) or not isinstance(
                    row.get("t"), int):
                raise BarsRefused("bars_unreadable", f"{symbol}: an aggregate without a time")
            if first_ms <= row["t"] <= last_ms:
                out.append(_bar(symbol, row["t"], row, AGG_KEYS))
        return sorted(out, key=lambda b: b.start)

    def _aggregate_numbers(self, symbol: str, first_ms: int,
                           last_ms: int) -> list[tuple[int, list[float], int]]:
        """`_aggregates` as tape numbers: (minute start ms, values, whole-number mask)."""
        path = AGGS_PATH.format(symbol=symbol, start=first_ms, end=last_ms)
        try:
            rows = self.reference.listing(path, {"adjusted": "false", "sort": "asc"})
        except ModelRefused as exc:
            raise BarsRefused("bars_backfill_failed", f"{symbol}: {exc.cause}") from exc
        out = []
        for row in rows:
            if not isinstance(row, Mapping) or isinstance(row.get("t"), bool) or not isinstance(
                    row.get("t"), int):
                raise BarsRefused("bars_unreadable", f"{symbol}: an aggregate without a time")
            if first_ms <= row["t"] <= last_ms:
                out.append((row["t"], *_numbers(symbol, row["t"], row, AGG_KEYS)))
        return sorted(out, key=lambda r: r[0])

    def _settled_ms(self) -> int:
        """The latest minute start whose minute ended `bars_backfill_settle_seconds` ago."""
        now_ms = self.clock() // NS_PER_MS
        settle_ms = int(self.m.bars_backfill_settle_seconds * 1000)
        return (now_ms - MS_PER_MINUTE - settle_ms) // MS_PER_MINUTE * MS_PER_MINUTE

    def _prepare(self, symbols: Sequence[str]) -> date:
        """Every hole settled and repaired for every symbol of `symbols` (its REST bars put on
        the symbol's tape), or a refusal (class and module text). Returns the day the bars are
        of."""
        settled = self._settled_ms()
        with self._lock:
            self._follow_clock()
            day, holes = self._day, list(enumerate(self._holes))
        for _, hole in holes:
            if hole.last_ms is None or hole.last_ms > settled:
                raise BarsRefused("bars_gap", f"{hole.cause} from {hole.first_ms}")
        with self._lock:
            jobs = [(symbol, i, h) for symbol in dict.fromkeys(symbols)
                    for i, h in holes if i not in self._repaired.get(symbol, set())]

        def repair(job: tuple[str, int, Hole]) -> list[tuple[int, list[float], int]] | BarsRefused:
            symbol, _, hole = job
            assert hole.last_ms is not None  # every hole is due here
            try:
                return self._aggregate_numbers(symbol, hole.first_ms, hole.last_ms)
            except BarsRefused as exc:
                return exc

        results = self._parallel(repair, jobs)
        failed: BarsRefused | None = None
        with self._lock:
            if self._day != day:
                raise BarsRefused("bars_gap", "the day turned during the read")
            for (symbol, index, _), got in zip(jobs, results, strict=True):
                if isinstance(got, BarsRefused):
                    failed = failed or got
                    continue
                tape = self._tapes.get(symbol)
                if tape is None:
                    tape = self._tapes[symbol] = _Tape()
                for start_ms, values, whole in got:  # REST wins where it has the minute; a
                    self._put(tape, start_ms, values, whole)  # delivered bar it lacks stays
                self._repaired.setdefault(symbol, set()).add(index)
        if failed is not None:
            raise failed
        return day

    def _parallel(self, read: Callable[[Any], Any], jobs: Sequence[Any]) -> list[Any]:
        """`read` of every job, `[massive] rest_read_workers` at a time, in the jobs' order."""
        if len(jobs) <= 1 or self.m.rest_read_workers <= 1:
            return [read(job) for job in jobs]
        with ThreadPoolExecutor(min(self.m.rest_read_workers, len(jobs))) as pool:
            return list(pool.map(read, jobs))

    def bars(self, symbols: Sequence[str], count: int, *,
             session: ScreenerSession = ScreenerSession.REGULAR) -> list[Bar]:
        """Up to `count` latest bars of today's `session` per symbol, oldest first per symbol
        (module text). Refused whole: `SymbolsRefused` for an unknown symbol, `BarsRefused`
        for a hole not repaired, a failed repair or a day without sessions."""
        self._check_known(symbols)
        day = self._prepare(symbols)
        try:
            market = self.calendar.day(day)
        except CalendarRefused as exc:
            raise BarsRefused("bars_day", f"{day.isoformat()}: {exc.cause}") from exc
        bounds = {ScreenerSession.PRE: (market.premarket_open, market.regular_open),
                  ScreenerSession.REGULAR: (market.regular_open, market.regular_close),
                  ScreenerSession.POST: (market.regular_close, market.extended_close)}
        start, end = bounds[session]
        first_ms, end_ms = (int(start.timestamp() * 1000), int(end.timestamp() * 1000))
        out: list[Bar] = []
        with self._lock:
            for symbol in symbols:
                tape = self._tapes.get(symbol)
                if tape is None or count <= 0:
                    continue
                i, j = tape.span(first_ms, end_ms)
                out.extend(tape.bar(symbol, k) for k in range(max(i, j - count), j))
        return out

    def session_bars(self, symbols: Sequence[str], start: datetime, until: datetime,
                     since: Mapping[str, tuple[int, int]]) -> dict[str, SessionRead]:
        """Per symbol, its bars that start at or after `start` and whose minute ended by
        `until`, read from where the caller is: `since[symbol]` = (revision, count) of the
        caller's last read of the same span start; when the revision is still the tape's, only
        the bars after those `count` are built, else all of them. Refused like `bars`."""
        self._check_known(symbols)
        self._prepare(symbols)
        first_ms = int(start.timestamp() * 1000)
        end_ms = int((until - timedelta(minutes=1)).timestamp() * 1000) + 1
        out: dict[str, SessionRead] = {}
        with self._lock:
            for symbol in symbols:
                tape = self._tapes.get(symbol)
                if tape is None:
                    out[symbol] = SessionRead(0, 0, 0, ())
                    continue
                i, j = tape.span(first_ms, end_ms)
                revision, held = since.get(symbol, (-1, 0))
                first = held if revision == tape.revision and held <= j - i else 0
                out[symbol] = SessionRead(tape.revision, j - i, first, tuple(
                    tape.bar(symbol, k) for k in range(i + first, j)))
        return out

    def bars_before(self, symbols: Sequence[str], end: datetime, count: int) -> list[Bar]:
        """Up to `count` regular-session bars per symbol starting strictly before the aware
        `end`, oldest first per symbol, from REST aggregates over the
        `[massive] bars_before_lookback_days` calendar days before `end`, `[massive]
        rest_read_workers` symbols read at once. A symbol whose aggregates are refused
        (`BarsRefused`: a failed or unreadable REST answer) is refused alone: the read raises
        `SymbolReadsRefused` with the other symbols' bars and each refused symbol's cause."""
        if end.tzinfo is None or end.utcoffset() is None:
            raise ValueError(f"naive end time {end!r}")
        self._check_known(symbols)
        last_ms = int(end.timestamp() * 1000) - 1
        first_ms = int((end - timedelta(days=self.m.bars_before_lookback_days)).timestamp()
                       * 1000)
        days: dict[date, MarketDay | None] = {}
        out: list[Bar] = []

        def read(symbol: str) -> list[Bar] | BarsRefused:
            try:
                return self._aggregates(symbol, first_ms, last_ms)
            except BarsRefused as exc:
                return exc

        answers = self._parallel(read, list(symbols))  # `rest_read_workers` at once
        # One symbol's refused answer refuses that symbol alone; the others are kept.
        refused = {s: str(a) for s, a in zip(symbols, answers, strict=True)
                   if isinstance(a, BarsRefused)}
        for fetched in answers:
            if isinstance(fetched, BarsRefused):
                continue
            own = []
            for bar in fetched:
                day = ny_date_of(bar.start)
                if day not in days:
                    try:
                        days[day] = self.calendar.day(day)
                    except CalendarRefused as exc:
                        if exc.cause not in CLOSED_DAYS:
                            raise BarsRefused("bars_day", f"{day.isoformat()}: {exc.cause}"
                                              ) from exc
                        days[day] = None
                market = days[day]
                if market is not None and market.in_regular_session(bar.start):
                    own.append(bar)
            out.extend(own[-count:] if count > 0 else [])
        if refused:
            raise SymbolReadsRefused(out, refused)
        return out
