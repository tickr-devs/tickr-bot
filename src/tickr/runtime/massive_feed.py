"""The bot's market data from Massive: one stocks WebSocket (`model.stream.SharedStream`, the
connection Massive allows per account) carrying the full-market minute bars (`AM.*`) and the
trades and quotes (`T`, `Q`) of the symbols the bot asks for.

`BotTicks` is the stream's trades/quotes sink for the bot: per symbol the latest usable NBBO
(Massive's consolidated quote) and, for the symbols the watched stop watches, the trades that
arrived since the watch last took them. A quote is taken only while its symbol's subscription
is acknowledged and not dropped, and only when it was received at or after that
acknowledgment: a drop forgets the books of the keys it ended, and a quote of the dropped
connection still queued behind it is refused, so a book from before a gap is never taken for
the market after it. A quote Massive marks as not firm or not a regular book (indicators 2, 4,
8, or condition 20, the training converter's own rule) removes the symbol's book: the latest
word is that there is no firm book, so the stop reads none rather than the older one.

Trades are kept as they come, with their SIP time and conditions; which ones may set a price is
`price_setting` (Massive's condition table, as the training converter v11 reads it): a trade
that sets no high or low (average price, cash, next day, price variation, odd lot, contingent,
extended hours sold out of sequence) or none at all (official open or close prints) is not a
price; a Form T trade (12) sets prices only outside the regular session.

`NoBars` takes the minute bars until the bot reads them (they arrive on the connection either
way: the model's channel set is fixed).
"""

from __future__ import annotations

import collections
import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol

from tickr.config import Config
from tickr.data import massive_quote
from tickr.model.errors import ModelRefused
from tickr.model.massive import credential
from tickr.model.stream import BARS, GapBarSink, SharedStream
from tickr.model.ticks import MARKET
from tickr.types import Quote

log = logging.getLogger(__name__)

NS_PER_SECOND = 10**9  # unit factor
# Massive trade condition ids (massive.com/glossary/us/stocks/conditions-indicators, as the
# training converter v11 reads them): no price at all, no high or low, and Form T.
NO_PRICE = frozenset({15, 16, 38})
NO_HIGH_LOW = frozenset({2, 7, 13, 20, 21, 37, 52, 53})
FORM_T = 12
# A quote that is not a firm regular book: indicators 2, 4, 8 and condition 20 (the converter's
# usable-quote rule), one definition for the stream and the REST last NBBO.
QUOTE_BAD_INDICATORS, QUOTE_BAD_CONDITION = massive_quote.QUOTE_BAD_INDICATORS, (
    massive_quote.QUOTE_BAD_CONDITION)


@dataclass(frozen=True)
class Print:
    """One Massive trade as received: price, SIP time, condition ids."""

    price: Decimal
    time: datetime
    conditions: frozenset[int]


def price_setting(trade: Print, regular: bool) -> bool:
    """Whether `trade` may set a price (a low under a stop) in its session: `regular` is
    whether its time is in the regular session."""
    if trade.conditions & (NO_PRICE | NO_HIGH_LOW):
        return False
    return not (regular and FORM_T in trade.conditions)


def _codes(text: Any) -> frozenset[int]:
    if text is None or text == "":
        return frozenset()
    return frozenset(int(code) for code in str(text).split(","))


def _time(ns: int) -> datetime:
    return datetime.fromtimestamp(ns / NS_PER_SECOND, UTC)


def _price(value: Any) -> Decimal:
    return Decimal(str(value))


class TickListener(Protocol):
    """Told of every quote `BotTicks` takes as a book and every trade of a followed symbol, on
    the stream's lane thread, outside `BotTicks`'s lock (runtime.massive_market)."""

    def quote(self, quote: Quote) -> None: ...

    def withdrawn(self, symbol: str) -> None: ...

    def trade(self, symbol: str, price: Decimal, size: Decimal, provider_time: datetime,
              receipt_time: datetime) -> None: ...


class TradeRows(Protocol):
    """Handed every trade row as received, after the listener, on the stream's lane thread
    (the chart's minutes, runtime.chart_live); never raises."""

    def trades(self, rows: list[dict[str, Any]]) -> None: ...


class BotTicks:
    """The shared stream's trades/quotes sink for the bot (module text). Thread safe: the
    stream's lanes call `add` and the gap methods, the bot loop the readers. `listener`, when
    set, is told of each taken quote and each trade (`TickListener`); `chart`, when set, is
    handed the trade rows (`TradeRows`)."""

    def __init__(self) -> None:
        self.listener: TickListener | None = None
        self.chart: TradeRows | None = None
        self._lock = threading.Lock()
        self._books: dict[str, Quote] = {}
        self._touched: dict[str, int] = {}  # symbol -> receipt (ns) of its newest live stream quote
        self._withdrawn: set[str] = set()  # symbols whose newest live stream quote was not firm
        self._cleared_ns = 0  # wall time (ns) of the latest clear_books
        self._acked: dict[str, int] = {}  # key -> receipt time (ns) of its latest acknowledgment
        self._down: set[str] = set()  # keys whose stream dropped and is not acknowledged again
        self._watched: frozenset[str] = frozenset()
        self._max = 0
        self._prints: dict[str, list[Print]] = {}
        self._lost: set[str] = set()
        self.counts: collections.Counter[str] = collections.Counter()

    # --- the stream side (model.stream.TickSink) --------------------------------------------

    def add(self, kind: str, rows: list[dict[str, Any]], recv_ns: int, source: str) -> int:
        taken: list[Quote | str] = []  # a quote, or the symbol of a book withdrawn
        with self._lock:
            for row in rows:
                if kind == "quotes":
                    quote = self._quote(row, recv_ns)
                    if quote is not None:
                        taken.append(quote)
                else:
                    self._trade(row)
        listener = self.listener
        if listener is not None:
            for quote in taken:
                if isinstance(quote, str):
                    listener.withdrawn(quote)
                else:
                    listener.quote(quote)
            if kind != "quotes":
                for row in rows:
                    listener.trade(row["ticker"], _price(row["price"]),
                                   _price(row.get("size") or 0), _time(row["sip_timestamp"]),
                                   _time(recv_ns))
        chart = self.chart
        if chart is not None and kind != "quotes":
            chart.trades(rows)
        return len(rows)

    def _acked_ns(self, symbol: str) -> int | None:
        """When `symbol`'s live subscription was acknowledged (its own key, or the full
        market's), None while it is not acknowledged or dropped since."""
        if symbol in self._down or MARKET in self._down:
            return None
        own, market = self._acked.get(symbol), self._acked.get(MARKET)
        return own if own is not None else market

    def _quote(self, row: Mapping[str, Any], recv_ns: int) -> Quote | str | None:
        """The quote taken from `row`; the symbol when its book was withdrawn (not firm);
        None when the row is not on a live subscription."""
        symbol = row["ticker"]
        acked = self._acked_ns(symbol)
        if acked is None or recv_ns < acked:
            self.counts["quotes_not_on_live_subscription"] += 1
            return None
        self._touched[symbol] = recv_ns
        if (_codes(row.get("indicators")) & QUOTE_BAD_INDICATORS
                or QUOTE_BAD_CONDITION in _codes(row.get("conditions"))):
            self.counts["quotes_not_firm"] += 1
            self._books.pop(symbol, None)
            self._withdrawn.add(symbol)
            return str(symbol)
        self._withdrawn.discard(symbol)
        bid, ask = row.get("bid_price"), row.get("ask_price")
        quote = Quote(
            symbol=symbol, bid=_price(bid or 0), ask=_price(ask or 0),
            bid_size=_price(row.get("bid_size") or 0), ask_size=_price(row.get("ask_size") or 0),
            provider_time=_time(row["sip_timestamp"]), receipt_time=_time(recv_ns))
        self._books[symbol] = quote
        return quote

    def _trade(self, row: Mapping[str, Any]) -> None:
        symbol = row["ticker"]
        if symbol not in self._watched:
            return
        kept = self._prints.setdefault(symbol, [])
        if len(kept) >= self._max:
            self._lost.add(symbol)
            return
        kept.append(Print(_price(row["price"]), _time(row["sip_timestamp"]),
                          _codes(row.get("conditions"))))

    def subscribe(self, keys: list[str], at_ns: int) -> None:
        with self._lock:
            for key in keys:
                self._acked[key] = at_ns
            self._down.difference_update(keys)
            self._withdrawn.difference_update(keys)  # a new subscription starts with no word

    def down(self, keys: list[str], down_ns: int, cause: str, mono_ns: int) -> None:
        with self._lock:
            self._down.update(keys)
            for key in keys:
                if key == MARKET:
                    self._books.clear()
                else:
                    self._books.pop(key, None)

    def up(self, up_ns: int, mono_ns: int, keys: list[str] | None = None) -> None:
        """A key is live again only at its new acknowledgment (`subscribe`); nothing here."""

    # --- the bot side -----------------------------------------------------------------------

    def seed(self, quote: Quote, sent_ns: int) -> bool:
        """Take `quote`, a REST read of the symbol's last NBBO sent at `sent_ns` (wall clock),
        as its book when its subscription is live, was acknowledged at or before `sent_ns` (no
        change can fall between the read and the stream), it has no book, no stream quote
        (taken or withdrawn) arrived after `sent_ns`, the stream's newest word since the
        acknowledgment is not a withdrawal (a book the stream called not firm stays gone until
        its next firm quote), and the read was sent after the latest `clear_books` (a read in
        flight through a silence may hold a book from inside it); whether it was taken."""
        with self._lock:
            acked = self._acked_ns(quote.symbol)
            if (acked is None or sent_ns < acked or quote.symbol in self._books
                    or self._touched.get(quote.symbol, sent_ns) > sent_ns
                    or quote.symbol in self._withdrawn or sent_ns < self._cleared_ns):
                return False
            self._books[quote.symbol] = quote
            return True

    def clear_books(self, at_ns: int) -> None:
        """Forget every book while the subscriptions stay live: each symbol has a book again
        only at its next quote (a silent connection's books are not known to be current), and a
        REST read sent before `at_ns` (wall clock) is never taken (`seed`)."""
        with self._lock:
            self._books.clear()
            self._cleared_ns = max(self._cleared_ns, at_ns)

    def watch(self, symbols: frozenset[str], max_prints: int) -> None:
        """Keep the trades of exactly `symbols` from now on, at most `max_prints` each between
        two `take`s; a symbol no longer watched loses what was kept for it."""
        with self._lock:
            self._watched, self._max = symbols, max_prints
            for symbol in set(self._prints) - symbols:
                del self._prints[symbol]
            self._lost &= symbols

    def take(self, symbol: str) -> tuple[list[Print], bool]:
        """The trades kept for `symbol` since the last take, in arrival order, and whether some
        were lost to the bound meanwhile."""
        with self._lock:
            kept = self._prints.pop(symbol, [])
            lost = symbol in self._lost
            self._lost.discard(symbol)
        return kept, lost

    def book(self, symbol: str) -> Quote | None:
        """The symbol's latest usable NBBO while its subscription is live, else None."""
        with self._lock:
            if self._acked_ns(symbol) is None:
                return None
            return self._books.get(symbol)

    def live(self, symbol: str) -> bool:
        """Whether `symbol`'s subscription is acknowledged and not dropped since."""
        with self._lock:
            return self._acked_ns(symbol) is not None


class NoBars:
    """The minute-bar side of the shared stream while the bot does not read the bars yet."""

    def add(self, message: Mapping[str, Any], arrived: Any) -> None:
        """A bar: not kept."""

    def down(self, down: Any, cause: str) -> None:
        """The bars dropped with the connection: nothing kept to mark."""

    def gap(self, down: Any, up: Any, cause: str) -> None:
        """A bar gap closed: nothing kept to mark."""

    def refusal(self, cutoff: Any) -> str | None:
        return "bars_not_kept"


class MassiveFeed:
    """The connection and its sink, run on a daemon thread until `stop`. `run_failed` is the
    refusal that ended the stream (an auth failure, a second connection), None while it runs."""

    def __init__(self, cfg: Config, bars: GapBarSink | None = None,
                 make_stream: Callable[[Config, GapBarSink, BotTicks], SharedStream] = (
                     lambda cfg, bars, ticks: SharedStream(cfg, bars, ticks,
                                                           latest_quotes=True,
                                                           all_trades=False)),
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        credential(cfg.massive.api_key_variable)  # refuses at start when the key is missing
        self.ticks = BotTicks()
        self.stream = make_stream(cfg, bars if bars is not None else NoBars(), self.ticks)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.run_failed: ModelRefused | None = None
        self._failure_logged = False
        self._lag_down = float(cfg.massive.stream_lag_down_seconds)
        self._silent_down = float(cfg.massive.stream_silent_seconds)
        self._silent = False
        self._lagging = False
        self._unfollow_after = float(cfg.massive.unfollow_after_seconds)
        self._monotonic = monotonic
        self._asked: dict[str, float] = {}  # followed symbol -> monotonic time last asked for
        self._follow_lock = threading.Lock()
        self._trade_wants: dict[str, frozenset[str]] = {}  # asker -> symbols whose prints it uses

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="massive-feed", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            self.stream.run(self._stop)
        except ModelRefused as exc:
            self.run_failed = exc
            log.error("massive feed ended: %s", exc)  # the fence says only "not connected"

    def stop(self, timeout_seconds: float) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout_seconds)

    def follow(self, symbols: frozenset[str]) -> None:
        """Subscribe the quotes of `symbols` not followed yet (their trades too when asked for,
        `want_trades`), and mark every one of them as asked for now (`unfollow_idle`)."""
        now = self._monotonic()
        with self._follow_lock:
            for symbol in sorted(symbols):
                self.stream.add(symbol)
                self._asked[symbol] = now

    def want_trades(self, asker: str, symbols: frozenset[str]) -> None:
        """The symbols whose trades `asker` uses from now on (the watched stops' prints, the
        loop's ticks). The stream follows the trades of their union only (`SharedStream.
        set_trades`): every other followed symbol brings its quotes alone."""
        with self._follow_lock:
            self._trade_wants[asker] = frozenset(symbols)
            wanted = frozenset().union(*self._trade_wants.values())
            self.stream.set_trades(wanted)

    def unfollow_idle(self, keep: frozenset[str]) -> list[str]:
        """Unsubscribe every followed symbol that no `follow` asked for within `[massive]
        unfollow_after_seconds` and is not in `keep` (the loop's own quote subscriptions);
        the symbols unsubscribed."""
        limit = self._monotonic() - self._unfollow_after
        with self._follow_lock:
            gone = sorted(s for s, at in self._asked.items() if at < limit and s not in keep)
            for symbol in gone:
                self.stream.remove(symbol)
                del self._asked[symbol]
        return gone

    def stats(self) -> dict[str, dict[str, Any]]:
        """Per lane of the stream (router, AM, T, Q): depth, lag and the oldest waiting
        message's receipt (`SharedStream.stats`)."""
        return self.stream.stats()

    def tick_lag_seconds(self, now_ns: int) -> float:
        """How long the oldest message waiting in the router or a trades/quotes lane has
        waited, in seconds; 0 when none waits. The bar lane is left out: its lag refuses the
        bars on its own (`bars_refusal`)."""
        waiting = [lane["oldest_waiting_ns"] for name, lane in self.stats().items()
                   if name != BARS and lane["oldest_waiting_ns"] is not None]
        return max(0, now_ns - min(waiting)) / NS_PER_SECOND if waiting else 0.0

    def bars_refusal(self, cutoff_ns: int) -> str | None:
        """Why the minute bars received by `cutoff_ns` cannot be read (one cause), or None:
        the stream's bar lane, its acknowledgment and its sink's holes."""
        if self.run_failed is not None:
            return "stream_ended"
        return self.stream.bars_refusal(cutoff_ns)

    def up(self) -> bool:
        """Whether the stream runs, has a live connection and every consumer of its trades and
        quotes still runs (one unreadable row ends its lane for the run: the feed is then half a
        feed, and the bot treats it as down rather than read a frozen book or lose prints), and
        its trades and quotes are not behind: while a message has waited in the router or a
        trades/quotes lane longer than `[massive] stream_lag_down_seconds`, the books are old
        without looking old, so the feed is down until the lanes catch up: the market-feed-down
        fence and its alert, and a bot-watched stop takes the lag as a drop (its blind limit is
        `[session] extended_stream_down_blind_seconds`, not the quiet-symbol one)."""
        if self.run_failed is not None or not self.stream.connected():
            return False
        failed = self.stream.ticks_failed()
        if failed is not None and not self._failure_logged:
            self._failure_logged = True
            log.error("massive feed: a trades/quotes consumer failed: %s", failed)
        if failed is not None:
            return False
        lag = self.tick_lag_seconds(self.stream.clock())
        lagging = lag > self._lag_down
        if lagging != self._lagging:
            self._lagging = lagging
            if lagging:
                log.error("massive feed: trades/quotes %.1f s behind, treated as down", lag)
            else:
                log.warning("massive feed: trades/quotes caught up")
        return not lagging


    def silent(self) -> bool:
        """Whether the open connection has sent no message of any kind for more than `[massive]
        stream_silent_seconds`: an open connection that delivers nothing would keep serving its
        last books, which a bot-watched stop reads as current (`runtime.extended_watch`)."""
        quiet = self.stream.silent_seconds()
        silent = quiet is not None and quiet > self._silent_down
        if silent != self._silent:
            self._silent = silent
            if silent:
                log.error("massive feed: nothing received for %.0f s on an open connection", quiet)
            else:
                log.warning("massive feed: messages arrive again")
        return silent


class IdleFeed(MassiveFeed):
    """A connected feed that never delivers anything: for the demo replay and tests that run the
    bot without Massive. Never wired by `tickr run`."""

    def __init__(self, cfg: Config | None = None, bars: GapBarSink | None = None) -> None:
        self.ticks = BotTicks()
        self.run_failed = None
        self.followed: set[str] = set()

    def start(self) -> None:
        """Nothing to connect."""

    def stop(self, timeout_seconds: float) -> None:
        """Nothing to stop."""

    def follow(self, symbols: frozenset[str]) -> None:
        self.followed |= symbols

    def want_trades(self, asker: str, symbols: frozenset[str]) -> None:
        """Nothing to subscribe."""

    def unfollow_idle(self, keep: frozenset[str]) -> list[str]:
        return []

    def stats(self) -> dict[str, dict[str, Any]]:
        return {}

    def up(self) -> bool:
        return True

    def silent(self) -> bool:
        return False

    def bars_refusal(self, cutoff_ns: int) -> str | None:
        return None
