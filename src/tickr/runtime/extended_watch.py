"""What a bot-watched stop is checked against, all from Massive (`runtime.massive_feed`; design
v2.1 sections 3 and 4).

Each loop pass the engine names the symbols it watches: its extended-hours trades, the trades
handed to the regular session whose broker stop is not verified yet, and every regular trade
once an extended window is open (the pass that hands it over). The other regular trades are
named for their book only: followed, so the book is already on the stream at 16:00, while
their prints are not kept. Their trades and
quotes are subscribed on the Massive stream (once each for the run). For each one the watch
gets the latest NBBO while the symbol's subscription is live, and the trades that arrived since
the last pass that may set a price in the trade's session: a trade whose SIP time falls in the
pre-market or the post-market for an extended trade, in the regular session for a handed-over
one (a late regular print reported after 16:00, or a print the calendar cannot place, is not
this trade's market and is left out). One ahead of our clock by more than `[risk]
max_clock_skew_seconds` is left out too (journaled once per streak). There is no other source:
with the stream down a symbol has no book, the watch says so (`stream_down`, a longer blind
limit for one reconnect) and goes blind in its time rather than act on a guess. The longer limit
holds for a symbol until its first book after the reconnect: Massive sends a quote only when the
NBBO changes, so a quiet symbol has no book for a while after every re-subscription (the blind
clock still runs from the last usable book above the stop, so the total never passes the
limit).

A book served is the symbol's current NBBO, whatever its provider time: it is served only while
the symbol's subscription is acknowledged and not dropped since (an unfollow or a drop removes
it), the stream is up and caught up (`MassiveFeed.up`) and its connection is not silent
(`MassiveFeed.silent`: no message of any kind for `[massive] stream_silent_seconds` counts as a
drop here, and every book is forgotten, so after the silence a symbol has a book again only at
its own next quote), and Massive sends a quote on every NBBO change, so an old one is a book
that has not changed. A print that did not arrive is never
evidence of anything (a drop, or more than `[session] watch_prints_max` trades between two
passes, journaled each time).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal

from tickr.calendar import CalendarRefused
from tickr.config import Config
from tickr.risk.timers import WindowKind
from tickr.risk.watched_stop import WatchQuote
from tickr.runtime.massive_feed import MassiveFeed, Print, price_setting
from tickr.store import Store

EXTENDED = frozenset({WindowKind.PRE, WindowKind.POST})
REGULAR = frozenset({WindowKind.REGULAR})

# Journal rows: the Massive stream went down while symbols are watched, and came back (once per
# streak); trades of a watched symbol lost to the bound between two passes (each time); prints
# ahead of our clock left out (once per streak per symbol).
WATCH_TRADES = "watched-stops"  # the feed's name for the watched stops' trade subscriptions
WATCH_STREAM_DOWN = "watch-stream-down"
WATCH_STREAM_UP = "watch-stream-up"
WATCH_PRINTS_LOST = "watch-prints-lost"
WATCH_PRINTS_AHEAD = "watch-prints-ahead"

WindowOf = Callable[[datetime], WindowKind | None]


def session_prints(trades: Sequence[Print], windows: frozenset[WindowKind],
                   window_of: WindowOf, now: datetime,
                   max_skew: Decimal) -> tuple[list[tuple[Decimal, datetime]], int]:
    """The (price, time) of the price-setting trades whose time falls in one of `windows`, in
    arrival order, and how many of those were left out for a time ahead of `now` by more than
    `max_skew` seconds."""
    given: list[tuple[Decimal, datetime]] = []
    ahead = 0
    for trade in trades:
        try:
            window = window_of(trade.time)
        except CalendarRefused:
            continue  # a print the calendar cannot place is no session's print
        if window not in windows or not price_setting(trade, window is WindowKind.REGULAR):
            continue
        if Decimal(str((trade.time - now).total_seconds())) > max_skew:
            ahead += 1
            continue
        given.append((trade.price, trade.time))
    return given, ahead


def newest(current: tuple[Decimal, datetime] | None,
           given: Sequence[tuple[Decimal, datetime]]) -> tuple[Decimal, datetime] | None:
    """The newest print of `current` and `given`; of several at one time, the lowest
    (conservative)."""
    candidates = list(given) if current is None else [current, *given]
    if not candidates:
        return None
    return max(candidates, key=lambda p: (p[1], -p[0]))


class ExtendedWatchFeed:
    """Serves the engine's watch from the Massive feed: `refresh` once per pass, then `quote`."""

    def __init__(self, config: Config, feed: MassiveFeed, store: Store, run_id: str,
                 now: Callable[[], datetime], window_of: WindowOf) -> None:
        self.config = config
        self.feed = feed
        self.store = store
        self.run_id = run_id
        self.now = now
        self.window_of = window_of
        self._seen: dict[str, WatchQuote] = {}
        self._newest: dict[str, tuple[Decimal, datetime]] = {}
        self._ahead: set[str] = set()  # symbols whose last pass left a print out (journaled)
        self._down = False
        self._awaiting: set[str] = set()  # watched through a drop, no book since

    def refresh(self, symbols: Sequence[str],
                handed: Mapping[str, datetime] | None = None,
                books: Sequence[str] = ()) -> None:
        """Take the stream's book and new prints for `symbols`. `handed`: the symbols of trades
        handed to the regular session and still watched (their prints are the regular
        session's), each with its hand-over time. `books`: symbols only followed, so their book
        is on the stream when they are watched later, and is served alone (no prints) for the
        regular session's stop trail; their prints are not kept."""
        handed = dict(handed or {})
        wanted = frozenset(symbols) | frozenset(handed)
        session = self.config.session
        self.feed.follow(wanted | frozenset(books))
        self.feed.ticks.watch(wanted, session.watch_prints_max)
        self.feed.want_trades(WATCH_TRADES, wanted)
        for gone in set(self._newest) - wanted:
            del self._newest[gone]
        self._ahead &= wanted
        silent = self.feed.silent()
        if silent:  # nothing said whether Massive held back changes: no book until a new quote
            self.feed.ticks.clear_books()
        up = self.feed.up() and not silent
        self._transport(up, wanted)
        self._awaiting &= wanted
        if not up:
            self._awaiting |= wanted
        now = self.now()
        seen: dict[str, WatchQuote] = {}
        for symbol in sorted(wanted):
            trades, lost = self.feed.ticks.take(symbol)
            if lost:
                self._journal(WATCH_PRINTS_LOST, {"symbol": symbol,
                                                  "max": session.watch_prints_max})
            windows = REGULAR if symbol in handed else EXTENDED
            given, ahead = session_prints(trades, windows, self.window_of, now,
                                          self.config.risk.max_clock_skew_seconds)
            self._note_ahead(symbol, ahead)
            top = newest(self._newest.get(symbol), given)
            if top is not None:
                self._newest[symbol] = top
            book = self.feed.ticks.book(symbol) if up else None
            if book is not None:
                self._awaiting.discard(symbol)
            seen[symbol] = WatchQuote(book, prints=tuple(given), newest_print=top,
                                      stream_down=symbol in self._awaiting)
        for symbol in sorted(frozenset(books) - wanted):
            seen[symbol] = WatchQuote(self.feed.ticks.book(symbol) if up else None,
                                      stream_down=not up)
        self._seen = seen

    def _transport(self, up: bool, wanted: frozenset[str]) -> None:
        if not wanted:
            return
        if not up and not self._down:
            self._down = True
            self._journal(WATCH_STREAM_DOWN, {"symbols": sorted(wanted)})
        elif up and self._down:
            self._down = False
            self._journal(WATCH_STREAM_UP, {"symbols": sorted(wanted)})

    def _note_ahead(self, symbol: str, ahead: int) -> None:
        if ahead and symbol not in self._ahead:
            self._ahead.add(symbol)
            self._journal(WATCH_PRINTS_AHEAD, {
                "symbol": symbol, "prints": ahead,
                "max_skew_seconds": self.config.risk.max_clock_skew_seconds})
        elif not ahead:
            self._ahead.discard(symbol)

    def _journal(self, kind: str, body: dict[str, object]) -> None:
        with self.store.transaction():
            self.store.append(kind, body, run_id=self.run_id)

    def quote(self, symbol: str) -> WatchQuote | None:
        """What the latest pass took for `symbol`, None when it was neither watched nor
        followed for its book then."""
        return self._seen.get(symbol)
