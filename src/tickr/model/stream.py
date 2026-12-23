"""One Massive stocks connection for the minute bars (`AM.*`) and the trades and quotes (`T`,
`Q`).

Why one connection: Massive counts WebSocket connections per cluster and an Individual plan
holds one on `/stocks`; a second connection there closes the older one with `max_connections`
(knowledge base, "How many Massive WebSocket connections can I use at one time?", read
2026-11-25). So `MinuteStream` and `TickStream` must not both run on such a plan; this class
carries both channel sets on one socket. Massive sets no ticker limit per stocks connection; the
limit is how fast the client reads ("How many tickers can you subscribe to on a single Massive
WebSocket connection?").

- **Acknowledgments.** Massive answers a subscribe with one status object per parameter,
  `{"ev":"status","status":"success","message":"subscribed to: T.AAPL"}`; a parameter without
  one has not taken. Every subscribe request is recorded with its send time and every parameter
  with its acknowledgment receipt, per connection (`acks`). A decision on a channel whose
  parameter is not acknowledged at its cutoff refuses (`stream_not_acknowledged`). A missing
  acknowledgment: after `[massive] stream_ack_timeout_seconds` (experimental,
  unmeasured; 0 = off) the missing parameters are re-sent once on the same connection (logged,
  recorded in `requests` as a resend); still missing that long after the resend, the stream
  closes the connection itself and reconnects (cause `ack_timeout`, a gap like any drop) with
  every subscription. Each send-to-acknowledgment wait is recorded on the monotonic clock
  (`ack_waits`) so the timeout can be set from a measurement. A late acknowledgment is judged
  only once the router has caught up, so a queued one is never taken as missing.
- **Backpressure.** Massive drops a client that reads too slowly once its server-side buffer
  fills, and advises reading packets into a queue before parsing them. The socket thread only
  stamps the receipt time and queues the raw text; a router thread parses and hands each event
  to its channel's own queue and consumer thread (`AM`, `T`, `Q`), so a slow tick consumer never
  delays the bars. No queue limit is invented: each lane measures its depth and its lag (receipt
  to handed to the consumer) (`stats`). A decision refuses (`stream_backlog`) while a message
  received by its cutoff still waits in the router or its channel's lane, so a snapshot never
  silently misses what had arrived. One exception, for a consumer that keeps only each symbol's
  latest book (the bot's, `latest_quotes`): its quotes lane holds one waiting quote per symbol,
  the newest replacing the one before it, so a backlog at a busy open never grows past the
  followed symbols (an unbounded quotes queue grew to 537,000 messages and the process was
  killed for memory on 2026-12-08). Trades and bars stay first in, first out.
- **Trades only where asked (`all_trades=False`, the bot's).** Quotes are subscribed for every
  followed symbol, trades only for the symbols `set_trades` names among them (the bot keeps
  prints only for positions, entries and watched symbols; following the trades of about 1,400
  listed symbols filled the trades lane without bound at the close on 2026-12-08). A symbol is
  then live once its quotes are acknowledged; its trades join or leave with `set_trades` while
  it is followed, each by its own subscribe or unsubscribe. The model's stream keeps trades and
  quotes for every symbol, and a symbol is live once both are acknowledged.
- **A tap (`tap`, `follow_tap`).** One second reader of the connection (`StreamTap`: the model's
  process, tickr.model.relay) is handed every frame as text after its events went to the lanes,
  and may follow symbols of its own, trades and quotes. What only the tap asked for is subscribed
  but never reaches the lanes or the sink, so the bot's own reading does not grow with it. A
  parameter both want is subscribed once and leaves when neither wants it.
- **Disconnects.** Subscriptions do not carry over a reconnect. A drop opens a gap at once on
  every channel it carries: `DayBars.down` for the bars, `TickStore.down` for every tick key.
  The stream waits `[massive] stream_release_pause_seconds` (Massive's documented release
  window), connects, authenticates, re-sends every subscription, and closes each key's gap at
  its new acknowledgment. Each closed gap is queued as a notice (`take_backfill`, receipt times
  for the record only). What to recover is told in event time, never by receipt times
 : `TickSnapshot.repair_from` gives where a tick repair must start (the
  last stream row seen before the drop, or day start, so a reset after New York midnight
  recovers the events before 04:00); a `TickBackfill.backfill` from there fills the gap once it
  is complete (paging exhausted) and reaches past the first stream row received after the new
  acknowledgment (`TickSnapshot.refusal`); `DayBars.needed` gives the bar minutes a complete-market
  repair must cover. A cohort-only bar backfill cannot restore market-wide ranks, breadth or
  membership: until a complete-market repair arrives the bars stay unavailable (`bars_gap`).
- **Readiness.** A channel is ready at a cutoff only with all three: its acknowledgment, every
  eligible message received by the cutoff drained to its consumer, and verified coverage
  (`bars_refusal`, `tick_snapshot` + `tick_refusal`).
- **Clocks (point 5).** Three things are kept apart: the wall-clock receipt of every message
  (`clock`, ns, the receipt cutoffs compare with it), the monotonic durations (`mono`: lane lag,
  send-to-acknowledgment wait, connection lifetimes) and the clock offset (`offset`: the local
  wall clock minus a reference clock, ns, as a sync source reports it; None when no source is
  wired, recorded as unknown, never 0). The offset is recorded at each connection and
  acknowledgment, never used to correct a time.

Decision side: `bars_refusal(cutoff)` and `tick_snapshot(cutoff)` + `tick_refusal(snapshot,
symbol)` give one cause or None. A consumer that failed (an unreadable message) refuses its own
channel only (`stream_consumer_failed`); an unreadable frame stops the stream as `MinuteStream`
does. A refusal status (`auth_failed`, `max_connections`, `error`) ends only its connection: the
status and Massive's message text are logged, and the stream connects again after a pause that
starts at `[massive] stream_refused_retry_seconds` and doubles after each refused connection up
to `stream_refused_retry_max_seconds` (never below the release pause). Only a connection that
logged in and ended without a refusal resets it: a refusal after a login (`max_connections`
when another client takes the key) keeps growing it. A refusal is judged against the latest
connection even when its socket already closed (the status can still wait in the router), and
only a connection of the current try counts: a try whose connect fails is a plain drop.
"""

from __future__ import annotations

import collections
import json
import logging
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from tickr.config import Config
from tickr.model.errors import ModelRefused
from tickr.model.massive import credential
from tickr.model.ticks import (
    CHANNELS,
    KINDS,
    MARKET,
    STREAM,
    TickSnapshot,
    TickStore,
    stream_row,
)

BARS = "AM"
BARS_PARAM = "AM.*"
ACK_PREFIX = "subscribed to: "  # protocol constant of Massive's subscribe acknowledgment
STREAM_REFUSALS = ("auth_failed", "max_connections", "error")
NS_PER_S = 10**9
ACK_TIMEOUT = "ack_timeout"  # the cause of a controlled reconnect after a missing acknowledgment

log = logging.getLogger(__name__)


@dataclass
class Ack:
    """One subscribe parameter sent on one connection: wall-clock times (`*_ns`) for the receipt
    cutoffs, monotonic ones (`*_mono`) for durations, the clock offset at the acknowledgment."""

    param: str
    conn: int
    sent_ns: int
    sent_mono: int
    acked_ns: int | None = None
    acked_mono: int | None = None
    offset_ns: int | None = None
    resent_ns: int | None = None
    resent_mono: int | None = None
    dropped_ns: int | None = None

    @property
    def wait_ns(self) -> int | None:
        """Monotonic ns from the first send to the acknowledgment; None while missing."""
        return None if self.acked_mono is None else self.acked_mono - self.sent_mono


@dataclass
class Link:
    """One connection: opened and closed on both clocks, the offset at opening, the cause."""

    conn: int
    opened_ns: int
    opened_mono: int
    offset_ns: int | None
    closed_ns: int | None = None
    closed_mono: int | None = None
    cause: str | None = None


class AckTimeout(Exception):
    """A parameter stayed unacknowledged after its one resend: end the connection, reconnect."""


class GapBarSink(Protocol):
    """The bars side of the shared stream (`DayBars`): bars, an open gap, its close, and
    why a decision cannot use them."""

    def add(self, message: Mapping[str, Any], arrived: Any) -> None: ...

    def down(self, down: Any, cause: str) -> None: ...

    def gap(self, down: Any, up: Any, cause: str) -> None: ...

    def refusal(self, cutoff: Any) -> str | None: ...


class TickSink(Protocol):
    """The trades/quotes side of the shared stream: `TickStore` for the model (every version,
    snapshots), or the bot's own sink (runtime.massive_feed: the latest book and new prints of
    the symbols it watches). Rows, a key's first acknowledgment, a drop and its end."""

    def add(self, kind: str, rows: list[dict[str, Any]], recv_ns: int, source: str) -> int: ...

    def subscribe(self, keys: list[str], at_ns: int) -> None: ...

    def down(self, keys: list[str], down_ns: int, cause: str, mono_ns: int) -> None: ...

    def up(self, up_ns: int, mono_ns: int, keys: list[str] | None = None) -> None: ...


class StreamTap(Protocol):
    """A second reader of the connection (module text). Called on the stream's threads, `acked`
    also on the caller's under the stream's lock: it must return at once and call nothing back."""

    def frame(self, raw: str, recv_ns: int) -> None:
        """A frame of the live connection, after its events went to the lanes."""

    def acked(self, param: str, at_ns: int, mono_ns: int) -> None:
        """`param` (the bars, or one the tap follows) is delivered on this connection, by the
        frames handed after this call."""

    def dropped(self, down_ns: int, mono_ns: int, cause: str) -> None:
        """The connection ended: every parameter is gone until it is acknowledged again."""

    def ended(self, cause: str) -> None:
        """The stream ended for the run (an unreadable frame): nothing more comes."""


QUOTES = "quotes"
TRADES = "trades"
UNFOLLOWED = "unfollowed"  # the TickSink.down cause of a symbol no longer followed


def _quote_key(message: Any) -> Any:
    """A quote's symbol, the key of a `latest_quotes` lane; a message without one keeps a slot of
    its own (the consumer refuses it as unreadable)."""
    symbol = message.get("sym") if isinstance(message, dict) else None
    return symbol if isinstance(symbol, str) and symbol else object()


@dataclass(frozen=True)
class _Slot:
    """A waiting place in a `latest_by` lane; the item it hands is the newest of its key."""

    key: Any


class Lane:
    """One FIFO of received items handed to one consumer on its own thread, with its depth and
    lag measured. Items enter in receipt order, so `caught_up(cutoff)` proves every item received
    by `cutoff` was handed.

    With `latest_by`, an item whose key (`latest_by(item)`) already waits replaces the waiting
    one in its place: the consumer gets the newest item of each key, and the lane holds at most
    one waiting item per key, however far behind the consumer is. The slot keeps the receipt of
    the first item it held, so the lag and `caught_up` never look younger than the oldest
    receipt still waiting; the handed item carries its own receipt."""

    def __init__(self, name: str, handle: Callable[[Any, int], None],
                 mono: Callable[[], int],
                 latest_by: Callable[[Any], Any] | None = None) -> None:
        self.name = name
        self.handle = handle
        self.mono = mono
        self.latest_by = latest_by
        # (item or the key's slot, first receipt ns, first receipt mono)
        self._items: collections.deque[tuple[Any, int, int]] = collections.deque()
        self._latest: dict[Any, tuple[Any, int]] = {}  # key -> (newest item, its receipt ns)
        self.replaced = 0
        self._busy: int | None = None  # receipt of the item being handled
        self._closed = False
        self._cond = threading.Condition()
        self.failed: ModelRefused | None = None
        self.handed = 0
        self.max_depth = 0
        self.last_lag_ns: int | None = None
        self.max_lag_ns = 0
        self.thread = threading.Thread(target=self._run, name=f"stream-{name}", daemon=True)

    def put(self, item: Any, recv_ns: int, recv_mono: int) -> None:
        """`recv_ns` is the wall-clock receipt (cutoffs), `recv_mono` the monotonic one (lag)."""
        with self._cond:
            if self.latest_by is not None:
                key = self.latest_by(item)
                if key in self._latest:
                    self._latest[key] = (item, recv_ns)
                    self.replaced += 1
                    return
                self._latest[key] = (item, recv_ns)
                self._items.append((_Slot(key), recv_ns, recv_mono))
            else:
                self._items.append((item, recv_ns, recv_mono))
            self.max_depth = max(self.max_depth, len(self._items))
            self._cond.notify_all()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._items and not self._closed:
                    self._cond.wait()
                if self._closed or self.failed is not None:
                    return
                item, recv_ns, recv_mono = self._items.popleft()
                self._busy = recv_ns
                handed_ns = recv_ns
                if isinstance(item, _Slot):
                    item, handed_ns = self._latest.pop(item.key)
            try:
                self.handle(item, handed_ns)
            except ModelRefused as exc:
                failed: ModelRefused | None = exc
            except Exception as exc:  # noqa: BLE001 - a consumer bug refuses its channel, typed
                failed = ModelRefused("stream_consumer_failed", f"{self.name}: "
                                      f"{type(exc).__name__}")
            else:
                failed = None
            with self._cond:
                self._busy = None
                if failed is not None:
                    self.failed = failed
                    self._cond.notify_all()
                    return
                self.handed += 1
                lag = self.mono() - recv_mono  # monotonic: a wall-clock step is no lag
                self.last_lag_ns = lag
                self.max_lag_ns = max(self.max_lag_ns, lag)
                self._cond.notify_all()

    def handled_until(self, now_ns: int) -> int:
        """The latest receipt up to `now_ns` of which every item was handed and handled."""
        with self._cond:
            head = self._busy if self._busy is not None else (
                self._items[0][1] if self._items else None)
            return now_ns if head is None else min(now_ns, head - 1)

    def caught_up(self, cutoff_ns: int) -> bool:
        """True when no item received by `cutoff_ns` waits or is being handled."""
        with self._cond:
            head = self._busy if self._busy is not None else (
                self._items[0][1] if self._items else None)
            return head is None or head > cutoff_ns

    def wait_caught_up(self, cutoff_ns: int, timeout_seconds: float) -> bool:
        """Wait up to `timeout_seconds` until `caught_up(cutoff_ns)`, the consumer failed or
        the lane closed; whether it caught up."""
        with self._cond:
            return self._cond.wait_for(lambda: self.failed is not None or self._closed
                                       or self.caught_up(cutoff_ns), timeout_seconds) and (
                self.caught_up(cutoff_ns))

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def stats(self) -> dict[str, Any]:
        with self._cond:
            return {"depth": len(self._items) + (self._busy is not None),
                    "max_depth": self.max_depth, "handed": self.handed,
                    "replaced": self.replaced,
                    "last_lag_ns": self.last_lag_ns, "max_lag_ns": self.max_lag_ns,
                    "oldest_waiting_ns": self._busy if self._busy is not None else (
                        self._items[0][1] if self._items else None),
                    "failed": self.failed.cause if self.failed else None}


class SharedStream:
    """Minute bars and trades/quotes on one connection (module text). `connect` is
    `websockets.sync.client.connect` (a stand-in in the tests); `clock` gives wall-clock ns, the
    receipt stamp of every message, gap end and acknowledgment; `mono` monotonic ns for
    durations; `offset` the clock offset in ns or None when unknown (module text)."""

    def __init__(self, cfg: Config, bars: GapBarSink, ticks: TickSink,
                 connect: Callable[..., Any] | None = None,
                 clock: Callable[[], int] = time.time_ns,
                 mono: Callable[[], int] = time.monotonic_ns,
                 offset: Callable[[], int | None] = lambda: None,
                 latest_quotes: bool = False, all_trades: bool = True) -> None:
        self.m = cfg.massive
        self.market = self.m.tick_subscription == "market"
        self.bars = bars
        self.ticks = ticks
        self.clock = clock
        self.mono = mono
        self.offset = offset
        if connect is None:
            from websockets.sync.client import connect as ws_connect

            connect = ws_connect
        self.connect = connect
        self.symbols: set[str] = set()
        # Symbols whose trades are wanted (module text); None: every followed symbol's.
        self.trades: set[str] | None = None if all_trades else set()
        self.tap: StreamTap | None = None
        self.tapped: set[str] = set()  # the symbols the tap follows
        self._stamp = threading.Lock()  # a frame's receipt stamp and its place in the router
        self.acks: dict[str, list[Ack]] = {}  # param -> one entry per connection it was sent on
        # (connection, sent wall ns, params, "subscribe" or "resend")
        self.requests: list[tuple[int, int, tuple[str, ...], str]] = []
        self.links: list[Link] = []
        # Receipt (wall ns) of the newest message of any kind on the current connection; None
        # while no connection is open (`silent_seconds`).
        self.last_message_ns: int | None = None
        self.statuses: list[tuple[int, str, str]] = []  # (receipt, status, message)
        self.counts: collections.Counter[str] = collections.Counter()
        self._open: dict[str, tuple[int, str]] = {}  # gap key -> (down, cause) until re-acked
        self._backfill: list[tuple[str, str, int, int]] = []  # (channel, key, down, up)
        self._conn = 0  # the number of the latest connection
        self._live: tuple[int, Any] | None = None  # (connection, socket) while it is open
        self._ws: Any = None  # the socket once logged in
        # (connection, status, message) of the refusal that ended the latest connection
        self.refused: tuple[int, str, str] | None = None
        self._refused_in_row = 0  # refused connections since the last good one (retry pause)
        self._authed = 0  # the latest connection that logged in
        self._lock = threading.RLock()
        self.router = Lane("router", self._route, mono)
        self.lanes = {
            BARS: Lane(BARS, lambda msg, recv: self.bars.add(msg, recv), mono),
            **{CHANNELS[kind]: Lane(CHANNELS[kind], self._tick_handler(kind), mono,
                                    latest_by=_quote_key if latest_quotes and kind == QUOTES
                                    else None)
               for kind in KINDS}}

    def _tick_handler(self, kind: str) -> Callable[[Any, int], None]:
        def handle(message: Any, recv_ns: int) -> None:
            self.ticks.add(kind, [stream_row(kind, message)], recv_ns, STREAM)
        return handle

    # --- subscriptions ---------------------------------------------------------------------

    def _tick_keys(self) -> list[str]:
        return [MARKET] if self.market else sorted(self.symbols)

    def _tick_params(self, keys: Iterable[str]) -> list[str]:
        """What this side reads of `keys` (the tap's own parameters are not in it)."""
        return [f"{CHANNELS[kind]}.{key}" for key in keys for kind in KINDS
                if kind != TRADES or self.trades is None or key == MARKET
                or key in self.trades]

    def _wanted(self, keys: Iterable[str]) -> list[str]:
        """The parameters of `keys` that this side or the tap wants subscribed now."""
        out = []
        for key in keys:
            own = self._tick_params([key]) if key == MARKET or key in self.symbols else []
            out += own if key not in self.tapped else [f"{CHANNELS[kind]}.{key}"
                                                       for kind in KINDS]
        return out

    def _change(self, before: list[str], after: list[str]) -> None:
        """Sends what changed between two `_wanted` lists of the same keys; the acknowledgments
        of a parameter that left are dropped. Not logged in: the next login sends what is wanted
        then."""
        joined = [p for p in after if p not in before]
        left = [p for p in before if p not in after]
        now = self.clock()
        for param in left:
            for entry in self.acks.get(param, []):
                if entry.dropped_ns is None:
                    entry.dropped_ns = now
        ws = self._ws
        if ws is None or self.market:
            return
        if joined:
            self._caller_send(ws, lambda: self._send(ws, joined))
        if left:
            self.requests.append((self._conn, now, tuple(left), "unsubscribe"))
            self._caller_send(ws, lambda: ws.send(json.dumps(
                {"action": "unsubscribe", "params": ",".join(left)})))

    def _live_params(self, key: str) -> list[str]:
        """The parameters whose acknowledgment makes `key` live (module text)."""
        if self.trades is None or key == MARKET:
            return [f"{CHANNELS[kind]}.{key}" for kind in KINDS]
        return [f"{CHANNELS[QUOTES]}.{key}"]

    def _send(self, ws: Any, params: list[str], resend: list[Ack] | None = None) -> None:
        """One subscribe request, recorded before it is sent; `resend` names the entries whose
        parameters it sends again (once each)."""
        sent, sent_mono = self.clock(), self.mono()
        self.requests.append((self._conn, sent, tuple(params),
                              "resend" if resend is not None else "subscribe"))
        if resend is not None:
            for entry in resend:
                entry.resent_ns, entry.resent_mono = sent, sent_mono
        else:
            for param in params:
                self.acks.setdefault(param, []).append(Ack(param, self._conn, sent, sent_mono))
        ws.send(json.dumps({"action": "subscribe", "params": ",".join(params)}))

    def add(self, symbol: str) -> bool:
        """Subscribes `symbol`'s trades and quotes now if logged in, else at the next login;
        True when it is new. With the full-market subscription every symbol already arrives."""
        if not isinstance(symbol, str) or not symbol or symbol == MARKET or "," in symbol:
            raise ModelRefused("tick_symbol", repr(symbol))
        with self._lock:
            if symbol in self.symbols:
                return False
            before = self._wanted([symbol])
            self.symbols.add(symbol)
            self._change(before, self._wanted([symbol]))
            now = self.clock()
            if before and all(self._acked_at(p, now) for p in self._live_params(symbol)):
                self.ticks.subscribe([symbol], now)  # already delivered, for the tap
            return True

    def remove(self, symbol: str) -> bool:
        """Unsubscribes `symbol`'s trades and quotes now if logged in (else it is simply not
        sent at the next login); True when it was followed. Its parameters no longer wait for
        an acknowledgment, and its book is dropped (`TickSink.down`), so a quote still queued
        for it is not taken; following it again needs a new acknowledgment."""
        with self._lock:
            if symbol not in self.symbols:
                return False
            before = self._wanted([symbol])
            self.symbols.discard(symbol)
            self._open.pop(symbol, None)
            self.ticks.down([symbol], self.clock(), UNFOLLOWED, self.mono())
            self._change(before, self._wanted([symbol]))
            return True

    def set_trades(self, symbols: Iterable[str]) -> None:
        """With `all_trades=False`: the symbols whose trades are wanted from now on. A followed
        symbol that joins is subscribed to its trades, one that leaves is unsubscribed (its
        acknowledgments dropped); one not followed takes them when it is (`add`). Nothing with
        `all_trades` (every followed symbol's trades already come)."""
        wanted = set(symbols)
        with self._lock:
            if self.trades is None:
                return
            moved = sorted((wanted ^ self.trades) & self.symbols)
            before = self._wanted(moved)
            self.trades = wanted
            self._change(before, self._wanted(moved))

    def set_tap(self, tap: StreamTap | None) -> None:
        """Attach the second reader (told at once that the bars are delivered, when they are),
        or detach it: what only it followed is unsubscribed."""
        with self._lock:
            before = self._wanted(sorted(self.tapped))
            left, self.tapped = sorted(self.tapped), set()
            self.tap = tap
            self._change(before, self._wanted(left))
            if tap is not None and self._acked_at(BARS_PARAM, self.clock()):
                tap.acked(BARS_PARAM, self.clock(), self.mono())

    def detach_tap(self, tap: StreamTap) -> None:
        """Detach `tap` if it is still the one attached (its successor may already be)."""
        with self._lock:
            if self.tap is tap:
                self.set_tap(None)

    def follow_tap(self, symbols: Iterable[str]) -> None:
        """Trades and quotes of `symbols` for the tap, until it is detached. A parameter already
        delivered is acknowledged to it at once, a new one when Massive does."""
        if self.market:
            raise ModelRefused("tick_subscription", "a tap needs [massive] tick_subscription "
                               "per symbol")
        with self._lock:
            tap = self.tap
            new = sorted(set(symbols) - self.tapped)
            if tap is None or not new:
                return
            before = self._wanted(new)
            self.tapped.update(new)
            self._change(before, self._wanted(new))
            now, mono = self.clock(), self.mono()
            for param in before:
                if self._acked_at(param, now):
                    tap.acked(param, now, mono)

    def _caller_send(self, ws: Any, send: Callable[[], None]) -> None:
        """A request sent from a caller's thread (`add`, `remove`), not the socket's. A failed
        send (the socket closing under it) must not end the caller's loop: it is counted and
        logged, and the connection is closed, so the next login sends the followed set as it
        is now (a symbol removed is not in it, one added is). The close runs on a thread of its
        own: on a half-open socket it can wait for the library's close timeout, and the caller
        (the bot's loop, holding the stream lock) must not."""
        try:
            send()
        except Exception as exc:  # noqa: BLE001 - any transport failure ends this connection
            self.counts["caller_send_failed"] += 1
            log.warning("stream: a request from the bot failed on connection %d (%s); "
                        "reconnecting", self._conn, type(exc).__name__)
            threading.Thread(target=self._close_quietly, args=(ws,), name="stream-close",
                             daemon=True).start()

    @staticmethod
    def _close_quietly(ws: Any) -> None:
        try:
            ws.close()
        except Exception:  # noqa: BLE001 - already closing; the reader sees the end
            pass

    def _login(self, ws: Any) -> None:
        with self._lock:
            keys = [MARKET] if self.market else sorted(self.symbols | self.tapped)
            self._send(ws, [BARS_PARAM] + self._wanted(keys))

    def _acked(self, param: str, recv_ns: int, recv_mono: int) -> None:
        with self._lock:
            # Not an entry dropped by `remove` (a late answer would make the symbol live
            # again), nor one sent after this acknowledgment arrived (it answers an older one).
            entry = next((e for e in reversed(self.acks.get(param, []))
                          if e.conn == self._conn and e.acked_ns is None
                          and e.dropped_ns is None and e.sent_ns <= recv_ns), None)
            if entry is None:
                self.counts["unexpected_ack"] += 1
                return
            entry.acked_ns, entry.acked_mono, entry.offset_ns = recv_ns, recv_mono, self.offset()
            if self.tap is not None and (param == BARS_PARAM
                                         or param.split(".", 1)[1] in self.tapped):
                # not the bot's own symbols: one of those may leave without a word to the tap
                self.tap.acked(param, recv_ns, recv_mono)
            if param == BARS_PARAM:
                if BARS_PARAM in self._open:
                    down, cause = self._open.pop(BARS_PARAM)
                    self.bars.gap(down, recv_ns, cause)
                    self._backfill.append((BARS, MARKET, down, recv_ns))
                return
            key = param.split(".", 1)[1]
            if not self.market and key not in self.symbols:
                return  # the tap's alone
            params = self._live_params(key)
            if param not in params:
                return  # trades joining a symbol already live on its quotes
            if not all(self._acked_at(p, recv_ns) for p in params):
                return  # the key is complete once both its trades and its quotes took
            self.ticks.subscribe([key], recv_ns)
            if key in self._open:
                down, _ = self._open.pop(key)
                self.ticks.up(recv_ns, recv_mono, [key])
                self._backfill.append(("ticks", key, down, recv_ns))

    def _acked_at(self, param: str, cutoff_ns: int) -> bool:
        return any(e.acked_ns is not None and e.acked_ns <= cutoff_ns
                   and (e.dropped_ns is None or e.dropped_ns > cutoff_ns)
                   for e in self.acks.get(param, []))

    def _check_acks(self, ws: Any, conn: int) -> None:
        """A missing acknowledgment: one logged resend on this connection after the timeout,
        then `AckTimeout` (a controlled reconnect) after the timeout again (module text)."""
        timeout = Decimal(self.m.stream_ack_timeout_seconds)
        if timeout <= 0 or not self.router.caught_up(self.clock()):
            return  # off, or an acknowledgment may still wait in the router
        limit = int(timeout * NS_PER_S)
        now = self.mono()
        with self._lock:
            if self._ws is None:
                return
            missing = [e for entries in self.acks.values() for e in entries
                       if e.conn == conn and e.acked_ns is None and e.dropped_ns is None]
            expired = [e.param for e in missing
                       if e.resent_mono is not None and now - e.resent_mono >= limit]
            if expired:
                log.warning("stream: %d parameter(s) still unacknowledged after one resend on "
                            "connection %d (first %s); reconnecting", len(expired), conn,
                            expired[0])
                raise AckTimeout(",".join(expired))
            due = [e for e in missing if e.resent_mono is None and now - e.sent_mono >= limit]
            if due:
                log.warning("stream: no acknowledgment of %d parameter(s) within %ss on "
                            "connection %d (first %s); re-sending once", len(due), timeout,
                            conn, due[0].param)
                self.counts["ack_resends"] += 1
                self._send(ws, [e.param for e in due], resend=due)

    def ack_waits(self) -> list[tuple[str, int, int, bool]]:
        """The measurement of the acknowledgment delay: (param, connection, monotonic ns from
        the first send to the acknowledgment, whether it was re-sent) of every acknowledged
        parameter. Recorded, no limit applied."""
        with self._lock:
            return [(e.param, e.conn, e.wait_ns, e.resent_mono is not None)
                    for entries in self.acks.values() for e in entries if e.wait_ns is not None]

    def _dropped(self, down: int, down_mono: int, cause: str) -> None:
        """Every channel of the connection that ended at `down` is gapped until re-acked."""
        with self._lock:
            for entries in self.acks.values():
                for entry in entries:
                    if entry.conn == self._conn and entry.dropped_ns is None:
                        entry.dropped_ns = down
            keys = self._tick_keys()
            if self.tap is not None:
                self.tap.dropped(down, down_mono, cause)
            self.bars.down(down, cause)
            self.ticks.down([k for k in keys if k not in self._open], down, cause, down_mono)
            for key in [BARS_PARAM, *keys]:
                self._open.setdefault(key, (down, cause))

    def _end_tap(self, exc: ModelRefused) -> None:
        with self._lock:
            if self.tap is not None:
                self.tap.ended(exc.cause)

    def take_backfill(self) -> list[tuple[str, str, int, int]]:
        """The closed gaps not taken yet, (channel, key, down_ns, up_ns): channel `AM` (key `*`,
        no backfill exists) or `ticks` (a symbol, or `*` for the full market)."""
        with self._lock:
            out, self._backfill = self._backfill, []
            return out

    # --- the socket and the router -------------------------------------------------------

    def _route(self, item: tuple[int, str, int], recv_ns: int) -> None:
        conn, raw, recv_mono = item
        try:
            batch = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ModelRefused("stream_message_unreadable", "a frame that is not JSON") from exc
        for message in batch if isinstance(batch, list) else [batch]:
            if not isinstance(message, dict):
                raise ModelRefused("stream_message_unreadable", "an event that is not an object")
            ev = message.get("ev")
            if ev == "status":
                self._status(conn, message, recv_ns, recv_mono)
            elif ev in self.lanes:
                if not self._current(conn) or self._ws is None:
                    self.counts["stale_or_early_events"] += 1
                    continue
                if ev != BARS and self.tapped and not self._reads(ev, message.get("sym")):
                    self.counts["tap_events"] += 1
                    continue
                self.lanes[ev].put(message, recv_ns, recv_mono)
            else:
                self.counts["other_events"] += 1
        tap = self.tap
        if tap is not None and self._current(conn):
            tap.frame(raw, recv_ns)

    def _reads(self, channel: str, symbol: Any) -> bool:
        """Whether an event is this side's own: False when only the tap follows its symbol, or
        its trades. A symbol neither follows goes to the lanes as it does without a tap."""
        if not isinstance(symbol, str) or symbol not in self.tapped:
            return True
        return symbol in self.symbols and (channel != CHANNELS[TRADES] or self.trades is None
                                           or symbol in self.trades)

    def _status(self, conn: int, message: Mapping[str, Any], recv_ns: int,
                recv_mono: int) -> None:
        status, text = str(message.get("status")), str(message.get("message"))
        self.statuses.append((recv_ns, status, text))
        if status in STREAM_REFUSALS and conn == self._conn:
            self._refuse(conn, status, text)  # also when its socket has just closed
        elif not self._current(conn):
            self.counts["stale_status"] += 1  # of a connection that has ended
        elif status == "auth_success":
            with self._lock:
                self._authed = conn
                self._ws = self._live[1] if self._live else None
                if self._ws is not None:
                    self._login(self._ws)
        elif status == "success" and text.startswith(ACK_PREFIX):
            self._acked(text[len(ACK_PREFIX):], recv_ns, recv_mono)

    def _refuse(self, conn: int, status: str, text: str) -> None:
        """Massive refused connection `conn`: record it, log its text and close the socket so
        the reader ends the connection (`run` then waits the refusal pause). The close runs on
        a thread of its own, as in `_caller_send`."""
        with self._lock:
            self.refused = (conn, status, text)
            self.counts[f"refused_{status}"] += 1
            ws = self._live[1] if self._live else None
        log.error("stream: Massive refused connection %d: %s (%s)", conn, status, text)
        if ws is not None:
            threading.Thread(target=self._close_quietly, args=(ws,), name="stream-close",
                             daemon=True).start()

    def _refusal_pause(self) -> float:
        """Seconds before the next connection after a refused one: the retry pause doubled for
        each refused connection in a row before this one, capped, never below the release
        pause."""
        first = self.m.stream_refused_retry_seconds
        pause = min(first * (2 ** self._refused_in_row), self.m.stream_refused_retry_max_seconds)
        self._refused_in_row += 1
        return float(max(pause, self.m.stream_release_pause_seconds))

    def routed_until(self) -> int | None:
        """The latest receipt up to which every frame was routed (and handed to the tap); None
        once the router failed: nothing more is. The stamp lock keeps a frame that is stamped
        and not queued yet from being passed over."""
        with self._stamp:
            until = self.router.handled_until(self.clock())
        return None if self.router.failed is not None else until

    def silent_seconds(self) -> float | None:
        """Seconds since the current connection's newest message of any kind (or its opening),
        None while no connection is open."""
        last = self.last_message_ns
        return None if last is None else max(0, self.clock() - last) / NS_PER_S

    def connected(self) -> bool:
        """Whether a connection is open and logged in now."""
        with self._lock:
            return self._ws is not None

    def ticks_failed(self) -> ModelRefused | None:
        """The refusal that ended the router or a trades/quotes lane for the run, None while
        they all run."""
        for lane in (self.router, *(self.lanes[CHANNELS[kind]] for kind in KINDS)):
            if lane.failed is not None:
                return lane.failed
        return None

    def _current(self, conn: int) -> bool:
        with self._lock:
            return self._live is not None and self._live[0] == conn

    def session(self, stop: threading.Event) -> None:
        """One connection: auth, then read until it closes or `stop` is set. The router sends
        the subscriptions on `auth_success` and records their acknowledgments."""
        url = f"wss://{self.m.stream_host}{self.m.stream_path}"
        with self.connect(url, max_size=self.m.stream_max_message_bytes) as ws:
            with self._lock:
                self._conn += 1
                conn = self._conn
                self._live = (conn, ws)
                self.links.append(Link(conn, self.clock(), self.mono(), self.offset()))
                self.last_message_ns = self.links[-1].opened_ns
            try:
                ws.send(json.dumps({"action": "auth",
                                    "params": credential(self.m.api_key_variable)}))
                while not stop.is_set():
                    if self.router.failed is not None:
                        raise self.router.failed
                    if self.refused is not None and self.refused[0] == conn:
                        return
                    try:
                        raw = ws.recv(timeout=float(self.m.stream_reconnect_seconds))
                    except TimeoutError:
                        self._check_acks(ws, conn)
                        continue
                    with self._stamp:
                        recv_ns, recv_mono = self.clock(), self.mono()
                        self.router.put((conn, raw, recv_mono), recv_ns, recv_mono)
                    self.last_message_ns = recv_ns
                    self._check_acks(ws, conn)
            finally:
                with self._lock:
                    self._ws = None
                    self._live = None
                    self.last_message_ns = None
                    self.links[-1].closed_ns, self.links[-1].closed_mono = (self.clock(),
                                                                           self.mono())

    def run(self, stop: threading.Event) -> None:
        """Connect, and connect again after a drop or a refusal until `stop`; every drop gaps
        both channel sets at once and waits Massive's release pause before the next connection,
        a refusal the growing refusal pause (module text)."""
        for lane in (self.router, *self.lanes.values()):
            lane.thread.start()
        try:
            while not stop.is_set():
                cause = "closed"
                tried = self._conn  # a connection of this try is numbered above it
                try:
                    self.session(stop)
                except ModelRefused as exc:
                    self._end_tap(exc)
                    raise
                except AckTimeout:
                    cause = ACK_TIMEOUT
                except Exception as exc:  # noqa: BLE001 - any transport end is a gap
                    cause = type(exc).__name__
                # A refusal status can still wait in the router when Massive closed the socket
                # right after it: route what this connection received before judging the end.
                if not self.router.wait_caught_up(self.clock(),
                                                  float(self.m.stream_reconnect_seconds)):
                    log.warning("stream: the router is still behind %.0f s after connection %d "
                                "ended; the end is judged as a drop", float(
                                    self.m.stream_reconnect_seconds), self._conn)
                if self.router.failed is not None:
                    self._end_tap(self.router.failed)
                    raise self.router.failed
                ours = self._conn > tried
                refused = ours and self.refused is not None and self.refused[0] == self._conn
                if refused:
                    cause = self.refused[1]  # type: ignore[index]
                elif ours and self._authed == self._conn:
                    self._refused_in_row = 0  # logged in and ended without a refusal
                if ours:  # a try whose connect failed opened no link of its own
                    self.links[-1].cause = "stopped" if stop.is_set() else cause
                if stop.is_set():
                    return
                self._dropped(self.clock(), self.mono(), cause)
                if refused:
                    pause = self._refusal_pause()
                    log.warning("stream: connecting again in %.0f s after %s", pause, cause)
                else:
                    pause = float(self.m.stream_release_pause_seconds)
                stop.wait(pause)
        finally:
            for lane in (self.router, *self.lanes.values()):
                lane.close()

    # --- the decision side ---------------------------------------------------------------

    def _channel_refusal(self, channel: str, cutoff_ns: int) -> str | None:
        lane = self.lanes[channel]
        if lane.failed is not None or self.router.failed is not None:
            return "stream_consumer_failed"
        if not (self.router.caught_up(cutoff_ns) and lane.caught_up(cutoff_ns)):
            return "stream_backlog"
        return None

    def bars_live_since(self, cutoff_ns: int) -> int | None:
        """When the bars subscription that is live at `cutoff_ns` was acknowledged (receipt
        ns): every bar sent from then to the cutoff was delivered on one connection. None when
        no acknowledgment is live at the cutoff."""
        with self._lock:
            live = [e.acked_ns for e in self.acks.get(BARS_PARAM, [])
                    if e.acked_ns is not None and e.acked_ns <= cutoff_ns
                    and (e.dropped_ns is None or e.dropped_ns > cutoff_ns)]
        return max(live) if live else None

    def bars_refusal(self, cutoff_ns: int) -> str | None:
        """Why the bars received by `cutoff_ns` cannot be decided on (one cause), or None."""
        with self._lock:
            acked = self._acked_at(BARS_PARAM, cutoff_ns)
        return (self._channel_refusal(BARS, cutoff_ns) or self.bars.refusal(cutoff_ns)
                or (None if acked else "stream_not_acknowledged"))

    def tick_snapshot(self, cutoff_ns: int) -> TickSnapshot:
        """The TickStore snapshot at `cutoff_ns`, taken only once every trade and quote received
        by then was handed to the store; else refuses with the lanes' cause. Only a stream
        built on a `TickStore` keeps snapshots."""
        if not isinstance(self.ticks, TickStore):
            raise ModelRefused("tick_snapshot", "this stream keeps no tick store")
        for kind in KINDS:
            cause = self._channel_refusal(CHANNELS[kind], cutoff_ns)
            if cause is not None:
                raise ModelRefused(cause, f"{CHANNELS[kind]} as of {cutoff_ns}")
        return self.ticks.snapshot(cutoff_ns)

    def tick_refusal(self, snapshot: TickSnapshot, symbol: str) -> str | None:
        """Why `symbol`'s ticks in `snapshot` cannot be decided on (one cause), or None."""
        key = MARKET if self.market else symbol
        with self._lock:
            acked = all(self._acked_at(p, snapshot.cutoff_ns) for p in self._tick_params([key]))
        if not acked and not snapshot.gaps.get(key):  # a drop shows as its gap, not this
            return "stream_not_acknowledged"
        return snapshot.refusal(symbol)

    def stats(self) -> dict[str, dict[str, Any]]:
        """Per lane (router, AM, T, Q): depth, max depth, handed, last and max lag in ns, the
        receipt of the oldest waiting message, a failure. Measured, no limit applied."""
        return {lane.name: lane.stats() for lane in (self.router, *self.lanes.values())}
