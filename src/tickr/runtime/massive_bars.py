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

Massive has no request budget on these reads: `budget_reserve` is accepted for the
`MarketData` signature and not used.
"""

from __future__ import annotations

import collections
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from tickr.calendar import CalendarRefused, MarketDay, SessionCalendar, ny_date_of
from tickr.config import Config
from tickr.data.base import MarketDataError, ScreenerSession, SymbolsRefused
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


AM_KEYS = ("o", "h", "l", "c", "v")  # Massive AM message: open, high, low, close, volume
AGG_KEYS = ("o", "h", "l", "c", "v")  # Massive REST aggregate: the same letters


class StreamBars:
    """Today's M1 bars from the stream and prior sessions from REST (module text). Thread safe:
    the stream's bar lane calls `add`, `down` and `gap`; the bot loop the reads.

    Memory: the full market sends some million bars a day, too many to keep on the server. The
    bars of every symbol are kept only for the last `[massive] bars_recent_minutes` minutes; a
    symbol's whole day is kept from the first read that asks for it, for at most
    `bars_kept_symbols` symbols (the least recently read is forgotten). That read takes the day
    so far from one REST aggregates read up to the latest settled minute (ended
    `bars_backfill_settle_seconds` ago) and the recent bars for every minute REST lacks, then
    the stream keeps it."""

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
        self._recent: dict[int, dict[str, Bar]] = {}  # minute start ms -> symbol -> bar
        self._kept: dict[str, dict[int, Bar]] = {}  # symbol -> minute start ms -> bar
        self._latest_ms: int | None = None
        self._arrived_ns: int | None = None  # receipt of the latest bar of any symbol
        # the bot starts mid-day: everything before the first bar it receives is a hole
        self._holes: list[Hole] = [Hole(self._day_start_ms(), clock(), "start", up_ns=clock())]
        self._repaired: dict[str, set[int]] = {}  # symbol -> indices of the holes repaired
        self._ready: set[str] = set()  # kept symbols whose day so far has been read
        self._used: dict[str, int] = {}  # kept symbol -> number of the read that last used it
        self._reads = 0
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
            bar = _bar(symbol, start_ms, message, AM_KEYS)
        except BarsRefused as exc:
            raise ModelRefused("stream_message_unreadable", exc.detail) from exc
        day = ny_date_of(bar.start)
        with self._lock:
            self._follow_clock()
            if day != self._day:  # an earlier day, or one ahead of the clock: never served
                self.counts["bars_not_today"] += 1
                return
            self._arrived_ns = arrived
            self._recent.setdefault(start_ms, {})[symbol] = bar
            if symbol in self._kept:
                self._kept[symbol][start_ms] = bar
            if self._latest_ms is None or start_ms > self._latest_ms:
                self._latest_ms = start_ms
                oldest = start_ms - (self.m.bars_recent_minutes - 1) * MS_PER_MINUTE
                for minute in [m for m in self._recent if m < oldest]:
                    del self._recent[minute]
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
        self._recent, self._kept, self._repaired, self._holes = {}, {}, {}, []
        self._ready = set()
        self._used = {}
        if open_hole is not None:
            self._holes.append(Hole(self._day_start_ms(), open_hole.down_ns, open_hole.cause,
                                    up_ns=open_hole.up_ns))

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

    def _settled_ms(self) -> int:
        """The latest minute start whose minute ended `bars_backfill_settle_seconds` ago."""
        now_ms = self.clock() // NS_PER_MS
        settle_ms = int(self.m.bars_backfill_settle_seconds * 1000)
        return (now_ms - MS_PER_MINUTE - settle_ms) // MS_PER_MINUTE * MS_PER_MINUTE

    def _prepare(self, symbols: Sequence[str]) -> date:
        """Every hole due and every symbol kept with its day so far, or a refusal (class and
        module text). Returns the day the bars are of."""
        settled = self._settled_ms()
        with self._lock:
            self._follow_clock()
            day, holes = self._day, list(enumerate(self._holes))
            first_ms = self._day_start_ms()
        for _, hole in holes:
            if hole.last_ms is None or hole.last_ms > settled:
                raise BarsRefused("bars_gap", f"{hole.cause} from {hole.first_ms}")
        for symbol in symbols:
            with self._lock:
                if self._day != day:
                    raise BarsRefused("bars_gap", "the day turned during the read")
                fresh = symbol not in self._kept
                if not fresh and symbol not in self._ready:
                    raise BarsRefused("bars_gap", f"{symbol}: its day is being read")
                due = [(i, h) for i, h in holes if i not in self._repaired.get(symbol, set())]
                if fresh:  # the stream keeps it from now, with its recent minutes
                    self._kept[symbol] = {m: bars[symbol] for m, bars in self._recent.items()
                                          if symbol in bars}
            if fresh:  # and the day so far up to `settled` from REST, which wins where it has
                # the minute; a minute it lacks keeps the stream's bar
                try:
                    fetched = self._aggregates(symbol, first_ms, settled)
                except BarsRefused:
                    with self._lock:
                        self._kept.pop(symbol, None)
                    raise
                with self._lock:
                    if self._day != day:
                        raise BarsRefused("bars_gap", "the day turned during the read")
                    kept = self._kept.get(symbol)
                    if kept is None:  # forgotten during the REST read: its recent bars went
                        raise BarsRefused("bars_gap", f"{symbol}: forgotten while read")
                    for bar in fetched:
                        kept[int(bar.start.timestamp() * 1000)] = bar
                    self._repaired[symbol] = {i for i, _ in holes}
                    self._ready.add(symbol)
                continue
            for index, hole in due:  # a hole after the symbol was kept
                assert hole.last_ms is not None  # every hole is due here
                fetched = self._aggregates(symbol, hole.first_ms, hole.last_ms)
                with self._lock:
                    if self._day != day:
                        raise BarsRefused("bars_gap", "the day turned during the read")
                    kept = self._kept.get(symbol)
                    if kept is None:  # forgotten during the REST read: the next read is a first
                        raise BarsRefused("bars_gap", f"{symbol}: forgotten while read")
                    for bar in fetched:  # a delivered bar REST lacks stays
                        kept[int(bar.start.timestamp() * 1000)] = bar
                    self._repaired.setdefault(symbol, set()).add(index)
        return day

    def bars(self, symbols: Sequence[str], count: int, *, budget_reserve: int = 0,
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
        out: list[Bar] = []
        with self._lock:
            for symbol in symbols:
                own = sorted((b for b in self._kept.get(symbol, {}).values()
                              if start <= b.start < end), key=lambda b: b.start)
                out.extend(own[-count:] if count > 0 else [])
            self._evict(symbols)
        return out

    def _evict(self, symbols: Sequence[str]) -> None:
        """Under the lock: the symbols just read are the most recently used; beyond
        `[massive] bars_kept_symbols` the least recently read ones (never those of this read,
        nor one whose first read is still in its REST call) are forgotten, to be read again
        from REST when asked."""
        self._reads += 1
        for symbol in symbols:
            self._used[symbol] = self._reads
        over = len(self._kept) - self.m.bars_kept_symbols
        if over <= 0:
            return
        asked = set(symbols)
        for symbol in sorted((s for s in self._kept if s not in asked and s in self._ready),
                             key=lambda s: self._used.get(s, 0))[:over]:
            del self._kept[symbol]
            self._ready.discard(symbol)
            self._repaired.pop(symbol, None)
            self._used.pop(symbol, None)

    def bars_before(self, symbols: Sequence[str], end: datetime, count: int, *,
                    budget_reserve: int = 0) -> list[Bar]:
        """Up to `count` regular-session bars per symbol starting strictly before the aware
        `end`, oldest first per symbol, from REST aggregates over the
        `[massive] bars_before_lookback_days` calendar days before `end`."""
        if end.tzinfo is None or end.utcoffset() is None:
            raise ValueError(f"naive end time {end!r}")
        self._check_known(symbols)
        last_ms = int(end.timestamp() * 1000) - 1
        first_ms = int((end - timedelta(days=self.m.bars_before_lookback_days)).timestamp()
                       * 1000)
        days: dict[date, MarketDay | None] = {}
        out: list[Bar] = []
        for symbol in symbols:
            own = []
            for bar in self._aggregates(symbol, first_ms, last_ms):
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
        return out
