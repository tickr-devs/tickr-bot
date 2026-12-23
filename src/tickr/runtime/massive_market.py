"""The bot's market data with the L1 side on Massive: `MassiveMarket` keeps the `MarketData`
interface the loop, discovery and evaluation read, takes the screener lists from Massive bars
(`DayLists` over `data.massive_lists.MassiveScreeners`, fed by the stream's whole-market bars
through `BarSinks`), the instrument profiles from Massive's ticker table
(`data.massive_profiles.MassiveProfiles`), the minute bars from the stream's bars
(`runtime.massive_bars.StreamBars`), and takes every quote and stream trade from the Massive stream
(`runtime.massive_feed.MassiveFeed`). There is no other quote source and no fallback: the Webull
L1 socket and Webull snapshot reads are not used by the bot.

- `subscribe*` follow the symbols on the stream (Massive keeps no per-connection symbol cap); the
  listener hears quotes and trades only of the symbols subscribed now, so the loop's subscription
  set keeps its meaning. A followed symbol that is not subscribed and that no read asked for
  within `[massive] unfollow_after_seconds` is unsubscribed from the stream at the next `poll`
  (`MassiveFeed.unfollow_idle`), so the followed set is what the lists and the loop hold now,
  not everything a list ever held that day.
- `set_ticks` names the symbols whose trades the listener hears (`StreamTrade`, with no side or
  session: Massive's trade carries neither).
- `snapshot` is discovery's quote read: it follows the symbols, waits at most
  `[market_data] discovery_first_book_wait_seconds` for the first book of those it has just
  followed, and returns the books there are (a symbol without one has no quote in that pass).
  While the stream's router or trades/quotes lanes lag more than `[massive]
  discovery_follow_max_lag_seconds`, it follows nothing new and returns the books of symbols
  already followed: the open trades' stops read the same stream, and they come first.
- `bars` first asks the stream whether the bars received up to `[massive] bars_lane_lag_seconds`
  ago can be read (`MassiveFeed.bars_refusal`: the bar lane failed or lags, the subscription is
  not acknowledged, a hole is open), then whether any bar of the full market arrived within
  `bars_stale_seconds` (a connected stream that stopped sending bars), and refuses with
  `BarsRefused` when not. `bars_before` reads earlier sessions from REST only.
- `poll` logs the stream's lanes every `[massive] stream_stats_log_seconds` and tells the
  listener of a transport change (`MassiveFeed.up`), once per change; the loop
  calls it every pass.

The listener is called on the stream's lane thread; a listener failure is caught here and
handed to `on_error`, so it never ends the lane."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Protocol

from tickr.calendar import ny_date_of
from tickr.config import Config
from tickr.data import massive_lists, previous_closes
from tickr.data.base import (
    BarSpan,
    InstrumentProfile,
    QuoteListener,
    ScreenerKind,
    ScreenerRow,
    ScreenerSession,
    SessionBar,
    SessionRead,
    SourceRefused,
    StreamTrade,
    SymbolsRefused,
)
from tickr.data.massive_lists import ListsRefused, StreamTotals, SymbolDay
from tickr.model.errors import ModelRefused
from tickr.model.stream import GapBarSink
from tickr.runtime.massive_bars import BarsRefused
from tickr.runtime.massive_feed import MassiveFeed
from tickr.types import Bar, Quote

NO_SIDE = ""  # Massive's trade carries no aggressor side
NO_SESSION = ""  # nor a session label; the capture keeps the provider time
NO_CLOCK = ""
LOOP_TICKS = "loop-ticks"  # the feed's name for the loop's trade subscriptions (`set_ticks`)
TOTALS_ERROR = "massive-totals"  # the `on_error` name of a failed lists totals sink
NS_PER_SECOND = 1_000_000_000  # unit factor

log = logging.getLogger(__name__)


class Lists(Protocol):
    """The screener lists: `MarketData.screener` and the provider that names the capture."""

    @property
    def provider(self) -> str: ...

    def screener(self, kind: ScreenerKind,
                 session: ScreenerSession = ScreenerSession.REGULAR) -> list[ScreenerRow]: ...


class Profiles(Protocol):
    def profiles(self, symbols: Sequence[str]) -> list[InstrumentProfile]: ...


class Bars(Protocol):
    def bars(self, symbols: Sequence[str], count: int, *,
             session: ScreenerSession = ScreenerSession.REGULAR) -> list[Bar]: ...

    def session_bars(self, symbols: Sequence[str], start: datetime, until: datetime,
                     since: Mapping[str, tuple[int, int]]) -> dict[str, SessionRead]: ...

    def bars_before(self, symbols: Sequence[str], end: datetime, count: int) -> list[Bar]: ...

    def last_arrival_ns(self) -> int | None: ...


def known_by(profiles: Profiles) -> Callable[[str], bool]:
    """Whether a symbol is in the profiles' table (`StreamBars`' `known`): an unknown symbol is
    False, a table that cannot be read raises."""
    def known(symbol: str) -> bool:
        try:
            profiles.profiles([symbol])
        except SymbolsRefused:
            return False
        return True
    return known


class Screeners(Protocol):
    """`data.massive_lists.MassiveScreeners`: the day it is loaded for, its load and its lists."""

    day: date | None

    def load(self, today: date, previous: Mapping[str, float]) -> None: ...

    def screener(self, kind: ScreenerKind,
                 session: ScreenerSession = ScreenerSession.REGULAR) -> list[ScreenerRow]: ...


class DayLists:
    """The screener lists from Massive bars (`MassiveScreeners`), loaded once per New York day:
    the first read of a day reads that day's previous-closes file (`previous_closes.read`) and
    loads the universe with it. A load or a list that fails is refused with its cause
    (`ListsRefused`) and answered again without a read for `[massive] lists_load_retry_seconds`,
    so one failure (a missing file, a failed reference read, a failed snapshot repair of the
    totals) is not read again for every list of a discovery pass. Nothing else provides the
    lists."""

    provider = massive_lists.PROVIDER

    def __init__(self, config: Config, screeners: Screeners, *,
                 now: Callable[[], datetime],
                 read_closes: Callable[[Config, date], dict[str, float]] = previous_closes.read,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self.config = config
        self.screeners = screeners
        self._now = now
        self._read_closes = read_closes
        self._monotonic = monotonic
        self._retry = float(config.massive.lists_load_retry_seconds)
        self._lock = threading.Lock()
        self._failed: tuple[date, float, ListsRefused] | None = None
        self._refused: tuple[float, ListsRefused] | None = None

    def _load(self, today: date) -> None:
        with self._lock:
            if self.screeners.day == today:
                return
            failed = self._failed
            if (failed is not None and failed[0] == today
                    and self._monotonic() - failed[1] < self._retry):
                raise failed[2]
            try:
                try:
                    closes = self._read_closes(self.config, today)
                except ModelRefused as exc:
                    raise ListsRefused(exc.cause, exc.detail) from exc
                self.screeners.load(today, closes)
            except ListsRefused as exc:
                self._failed = (today, self._monotonic(), exc)
                raise
            self._failed = None

    def screener(self, kind: ScreenerKind,
                 session: ScreenerSession = ScreenerSession.REGULAR) -> list[ScreenerRow]:
        self._load(ny_date_of(self._now()))
        with self._lock:
            refused = self._refused
            if refused is not None and self._monotonic() - refused[0] < self._retry:
                raise refused[1]
            try:
                rows = self.screeners.screener(kind, session)
            except ListsRefused as exc:
                self._refused = (self._monotonic(), exc)
                raise
            self._refused = None
        return rows


class GuardedTotals:
    """The lists' totals sink (`StreamTotals`) behind a guard: a failure of its `add`, `down` or
    `gap` is handed to `on_error` once and ends the totals for the run (`totals` then refuses
    with `totals_failed`), never the stream's bar lane, so a lists fault cannot refuse a
    decision's bars."""

    def __init__(self, totals: StreamTotals, on_error: Callable[[str, Exception], None]) -> None:
        self.inner = totals
        self._on_error = on_error
        self.failed: Exception | None = None

    def _guard(self, step: Callable[[], None]) -> None:
        if self.failed is not None:
            return
        try:
            step()
        except Exception as exc:  # noqa: BLE001 - the lists fail alone (class text)
            self.failed = exc
            self._on_error(TOTALS_ERROR, exc)

    def add(self, message: Mapping[str, Any], arrived: Any) -> None:
        self._guard(lambda: self.inner.add(message, arrived))

    def down(self, down: Any, cause: str) -> None:
        self._guard(lambda: self.inner.down(down, cause))

    def gap(self, down: Any, up: Any, cause: str) -> None:
        self._guard(lambda: self.inner.gap(down, up, cause))

    def refusal(self, cutoff: Any) -> str | None:
        return "totals_failed" if self.failed is not None else self.inner.refusal(cutoff)

    def totals(self) -> tuple[date, Mapping[str, SymbolDay]]:
        if self.failed is not None:
            raise ListsRefused("totals_failed", type(self.failed).__name__)
        return self.inner.totals()


class BarSinks:
    """The sinks in the stream's one bars slot: the run's minute bars (`StreamBars`, `first`),
    then those that never raise (`others`): the lists' whole-market totals (`GuardedTotals`) and
    the arrival record (`runtime.bar_arrivals.BarArrivals`). Every message, drop and gap goes to
    all, `first` first. `refusal` is `first`'s alone: a totals gap refuses the lists (their own
    `totals_gap`), never a decision's bars."""

    def __init__(self, first: GapBarSink, *others: GapBarSink) -> None:
        self.first = first
        self.others = others

    def add(self, message: Mapping[str, Any], arrived: Any) -> None:
        self.first.add(message, arrived)
        for sink in self.others:
            sink.add(message, arrived)

    def down(self, down: Any, cause: str) -> None:
        self.first.down(down, cause)
        for sink in self.others:
            sink.down(down, cause)

    def gap(self, down: Any, up: Any, cause: str) -> None:
        self.first.gap(down, up, cause)
        for sink in self.others:
            sink.gap(down, up, cause)

    def refusal(self, cutoff: Any) -> str | None:
        return self.first.refusal(cutoff)


class MassiveMarket:
    def __init__(self, config: Config, lists: Lists, profiles: Profiles, bars: Bars,
                 feed: MassiveFeed, *,
                 now: Callable[[], datetime],
                 on_error: Callable[[str, Exception], None],
                 sleep: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic,
                 clock_ns: Callable[[], int] = time.time_ns) -> None:
        self.lists = lists
        self.profile_source = profiles
        self.bar_source = bars
        self._max_lag = float(config.massive.discovery_follow_max_lag_seconds)
        self._stats_every = float(config.massive.stream_stats_log_seconds)
        self._stats_at: float | None = None  # monotonic time of the last stats line
        self.feed = feed
        self._clock_ns = clock_ns
        self._lag_ns = int(config.massive.bars_lane_lag_seconds * NS_PER_SECOND)
        self._stale_ns = int(config.massive.bars_stale_seconds * NS_PER_SECOND)
        self._now = now
        self._on_error = on_error
        self._sleep = sleep
        self._monotonic = monotonic
        self._wait = float(config.market_data.discovery_first_book_wait_seconds)
        self._poll = float(config.market_data.discovery_first_book_poll_seconds)
        self._lock = threading.Lock()
        self._listener: QuoteListener | None = None
        self._subscribed: frozenset[str] = frozenset()
        self._ticked: frozenset[str] = frozenset()
        self._followed: set[str] = set()
        self._up: bool | None = None  # the transport as last told; None before the first poll
        feed.ticks.listener = self

    # --- lists, profiles and bars ---------------------------------------------------------

    @property
    def provider(self) -> str:
        return self.lists.provider

    def screener(self, kind: ScreenerKind,
                 session: ScreenerSession = ScreenerSession.REGULAR) -> list[ScreenerRow]:
        return self.lists.screener(kind, session)

    def profiles(self, symbols: Sequence[str]) -> list[InstrumentProfile]:
        return self.profile_source.profiles(symbols)

    def _bars_readable(self) -> None:
        now = self._clock_ns()
        cause = self.feed.bars_refusal(now - self._lag_ns)
        arrived = self.bar_source.last_arrival_ns()
        if cause is None and (arrived is None or now - arrived > self._stale_ns):
            cause = "bars_stale"
        if cause is not None:
            raise BarsRefused(cause, "the stream's minute bars")

    def bars(self, symbols: Sequence[str], count: int, *,
             session: ScreenerSession = ScreenerSession.REGULAR) -> list[Bar]:
        self._bars_readable()
        return self.bar_source.bars(symbols, count, session=session)

    def session_bars(self, symbols: Sequence[str], start: datetime, until: datetime,
                     since: Mapping[str, tuple[int, int]]) -> dict[str, SessionRead]:
        self._bars_readable()
        return self.bar_source.session_bars(symbols, start, until, since)

    def bars_before(self, symbols: Sequence[str], end: datetime, count: int) -> list[Bar]:
        # earlier sessions only, from REST aggregates: no stream state to vouch for
        return self.bar_source.bars_before(symbols, end, count)

    def history_bars(self, symbol: str, span: BarSpan, end: datetime,
                     count: int) -> list[SessionBar]:
        # Chart bars belong to the chart feed's own process, never the trading loop.
        raise SourceRefused("history_bars is not served by the trading loop's market data")

    # --- quotes from the stream ------------------------------------------------------------

    def _follow(self, symbols: Iterable[str]) -> set[str]:
        """Follow `symbols` on the stream (each marked as asked for now); the ones not followed
        before."""
        wanted = frozenset(symbols)
        with self._lock:
            new = set(wanted) - self._followed
            self._followed |= new
        if wanted:
            self.feed.follow(wanted)
        return new

    def snapshot(self, symbols: Sequence[str]) -> list[Quote]:
        """Discovery's quotes (module text). While the stream's trades and quotes lag more than
        `[massive] discovery_follow_max_lag_seconds`, no symbol is newly followed: the pass gets
        the books of symbols already followed only, so discovery never adds load to a stream
        the open trades' stops read their quotes from."""
        lag = self.feed.tick_lag_seconds(self._clock_ns())
        if lag > self._max_lag:
            unfollowed = sorted(set(symbols) - self._followed)
            if unfollowed:
                log.warning("massive stream lags %.1f s: %d discovery symbols not followed",
                            lag, len(unfollowed))
            return [q for q in (self.feed.ticks.book(s) for s in symbols if s in self._followed)
                    if q is not None]
        new = self._follow(symbols)
        deadline = self._monotonic() + self._wait
        while new and self._monotonic() < deadline:
            if all(self.feed.ticks.book(s) is not None for s in new):
                break
            self._sleep(min(self._poll, deadline - self._monotonic()))
        books = [self.feed.ticks.book(s) for s in symbols]
        return [q for q in books if q is not None]

    def subscribe(self, symbols: Iterable[str], listener: QuoteListener) -> None:
        """Follow `symbols` and hand the listener the book the stream already holds for each
        newly subscribed one: Massive sends a quote only when the NBBO changes, so a symbol
        followed earlier would otherwise have no quote until its next change."""
        wanted = set(symbols)
        self._follow(wanted)
        with self._lock:
            self._listener = listener
            new = wanted - self._subscribed
            self._subscribed = self._subscribed | wanted
        for symbol in sorted(new):
            book = self.feed.ticks.book(symbol)
            if book is not None:
                self._call("quote", lambda book=book: listener.on_quote(book))

    def unsubscribe(self, symbols: Iterable[str]) -> None:
        gone = set(symbols)
        with self._lock:
            self._subscribed = self._subscribed - gone
            self._ticked = self._ticked - gone
            ticked = self._ticked
        self.feed.want_trades(LOOP_TICKS, ticked)

    def set_ticks(self, symbols: Iterable[str]) -> tuple[list[str], list[str]]:
        with self._lock:
            wanted = frozenset(symbols) & self._subscribed
            added, removed = sorted(wanted - self._ticked), sorted(self._ticked - wanted)
            self._ticked = wanted
        self.feed.want_trades(LOOP_TICKS, wanted)
        return added, removed

    def held_ticks(self) -> frozenset[str]:
        with self._lock:
            return self._ticked

    def poll(self) -> None:
        """Tell the listener when the stream went up or down since the last poll, and log the
        stream's lanes every `[massive] stream_stats_log_seconds` (depth and lag per lane: the
        measurement of what the followed symbols cost)."""
        self._log_stats()
        with self._lock:
            keep = self._subscribed
        gone = self.feed.unfollow_idle(keep)
        if gone:
            with self._lock:
                self._followed -= set(gone)
            log.info("massive stream: %d symbols no longer asked for, unfollowed", len(gone))
        up = self.feed.up()
        with self._lock:
            listener, changed = self._listener, up != self._up
            if listener is None or not changed:
                return
            self._up = up
        detail = "massive stream up" if up else "massive stream not connected"
        self._call("transport", lambda: listener.on_transport(up, self._now(), detail))

    def _log_stats(self) -> None:
        now = self._monotonic()
        if self._stats_at is not None and now - self._stats_at < self._stats_every:
            return
        self._stats_at = now
        lanes = self.feed.stats()
        if not lanes:
            return
        at_ns = self._clock_ns()
        parts = []
        for name, lane in lanes.items():
            oldest = lane["oldest_waiting_ns"]
            waited = 0.0 if oldest is None else max(0, at_ns - oldest) / NS_PER_SECOND
            parts.append(f"{name} depth={lane['depth']} max_depth={lane['max_depth']} "
                         f"waited={waited:.1f}s max_lag={lane['max_lag_ns'] / NS_PER_SECOND:.1f}s "
                         f"handed={lane['handed']} replaced={lane['replaced']}")
        # warning level: the run configures no logging, so Python's default handler prints only
        # warnings and above (to stderr, the container log)
        log.warning("massive stream lanes: followed=%d %s", len(self._followed), "; ".join(parts))

    # --- the stream's lane thread (runtime.massive_feed.TickListener) ---------------------

    def _call(self, where: str, call: Callable[[], None]) -> None:
        try:
            call()
        except Exception as exc:  # noqa: BLE001 - never ends the stream's lane
            self._on_error(where, exc)

    def quote(self, quote: Quote) -> None:
        with self._lock:
            listener = self._listener if quote.symbol in self._subscribed else None
        if listener is not None:
            self._call("quote", lambda: listener.on_quote(quote))

    def withdrawn(self, symbol: str) -> None:
        with self._lock:
            listener = self._listener if symbol in self._subscribed else None
        if listener is not None:
            self._call("quote", lambda: listener.on_quote_withdrawn(symbol))

    def trade(self, symbol: str, price: Decimal, size: Decimal, provider_time: datetime,
              receipt_time: datetime) -> None:
        with self._lock:
            listener = self._listener if symbol in self._ticked else None
        if listener is not None:
            trade = StreamTrade(symbol, price, size, NO_SIDE, NO_SESSION, provider_time,
                                NO_CLOCK, receipt_time)
            self._call("trade", lambda: listener.on_trade(trade))
