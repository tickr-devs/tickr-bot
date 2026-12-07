"""Market data for the bot loop (spec 6): the L1 stream's events, the subscription set, stream
health, discovery on its interval (each pass starting at a minute's start, its bars reads kept in
`TodayBars` for the strategy's evaluation), and the market exit when the stream is lost with a
position.

Stream callbacks arrive on the provider's thread. They only touch `StreamInbox` (a lock and a
few dicts); everything that writes the database happens on the trading loop in `tick()`.
Discovery passes run on their own thread (`DiscoveryWorker`, one pass at a time), so the
loop's broker work never waits for their ~40 market-data reads. That thread only reads market
data, appends capture records (`CaptureWriter`, one lock around every write) and fills
`TodayBars` (one lock); the loop collects a finished pass on a later pass (`collect`, never
waits) and does everything else itself: the journal, the discovery.jsonl pass record, the
candidate list. Strategy evaluation is `runtime.evaluation`; the service copies its WATCH set
into `watch`. The screener-signal observer (`observers.ignition`, optional) gets each pass's
screener rows and snapshot quotes on the discovery thread and the stream's quotes on the
provider's thread (it has its own lock); its open paper trades come first in the observer tier.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from tickr.api import contract as api
from tickr.archive import existing, open_text
from tickr.calendar import CalendarRefused, MarketDay, SessionCalendar, ny_date_of
from tickr.config import Config
from tickr.data.base import (
    InstrumentProfile,
    MarketData,
    QuoteListener,
    ScreenerKind,
    ScreenerRow,
    ScreenerSession,
    StreamNotice,
    StreamTrade,
)
from tickr.data.capture import DISCOVERY_FILE, SCREENER_RECORDED_FILE, CaptureError, CaptureWriter
from tickr.data.discovery import (
    Candidate,
    CheckedSymbols,
    DiscoveryResult,
    DiscoverySettings,
    NoStrategy,
    RefusedSymbols,
    discover,
    latest_checked,
    latest_refusals,
    pass_record,
)
from tickr.data.health import FanOut, StreamHealth, StreamState
from tickr.data.todaybars import TodayBars
from tickr.engine.core import Engine, Leg
from tickr.observers.ignition import Ignition
from tickr.runtime.profiles import ProfileRecorder
from tickr.runtime.screeners import ScreenerRecorder, decision_session
from tickr.store import Store
from tickr.strategy.base import Liquidity
from tickr.types import Bar, Quote

STREAM_TRANSPORT = "stream-transport"
STREAM_ERROR = "stream-error"
DISCOVERY = "discovery"
DISCOVERY_FAILED = "discovery-failed"
# A capture record outside discovery (the screener recorder's lists or a bot-start event) not
# written: `what` names it; the run goes on without it.
CAPTURE_FAILED = "capture-failed"
# The screener-signal observer failed in a pass (discovery and trading go on).
IGNITION_FAILED = "ignition-failed"
# `[observers] ignition` could not be loaded at start (the bot runs without it).
IGNITION_NOT_LOADED = "ignition-not-loaded"
PROFILE_RECORDER = "profile-recorder"  # its `what` for the profile recorder after a pass
# The day's discovery.jsonl could not seed the refused-symbol memory (the bot starts with it empty).
REFUSED_SYMBOLS_UNREAD = "refused-symbols-unread"
STREAM_SUBSCRIPTIONS = "stream-subscriptions"
STREAM_TICKS = "stream-ticks"
STREAM_LOST_EXIT = "stream-lost"
DISCOVERY_THREAD = "tickr-discovery"


class StreamInbox:
    """QuoteListener plus `on_error` sink for the stream thread. Thread safe; never raises."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._latest: dict[str, Quote] = {}
        # The quote each newest one replaced: the price collar's previous quote (backlog T10).
        self._previous: dict[str, Quote] = {}
        self._events: deque[tuple[str, dict[str, Any]]] = deque()
        # When the transport last came up (connect or reconnect); None before the first.
        self._connected_at: datetime | None = None

    def on_quote(self, quote: Quote) -> None:
        with self._lock:
            previous = self._latest.get(quote.symbol)
            if previous is None or quote.provider_time >= previous.provider_time:
                self._latest[quote.symbol] = quote
                if previous is not None:
                    self._previous[quote.symbol] = previous

    def on_transport(self, up: bool, at: datetime, detail: str) -> None:
        with self._lock:
            if up:
                self._connected_at = at
            self._events.append((STREAM_TRANSPORT, {"up": up, "at": at.isoformat(),
                                                    "detail": detail}))

    def on_notice(self, notice: StreamNotice) -> None:
        """Notice counters go to capture only (about one a minute), not to the journal."""

    def on_trade(self, trade: StreamTrade) -> None:
        """Trades go to capture only; nothing trades on them yet."""

    def on_trade_refused(self, error: Exception) -> None:
        """Counted by the capture (`ticks-refused`), never one journal row each."""

    def on_error(self, where: str, error: Exception) -> None:
        """For `StreamSession(on_error=...)` and `FanOut(on_error=...)` (listener ignored).
        Only the exception type is kept: a message may carry request details."""
        with self._lock:
            self._events.append((STREAM_ERROR, {"where": where,
                                                "error": type(error).__name__}))

    def on_listener_error(self, listener: QuoteListener, event: str, error: Exception) -> None:
        self.on_error(f"{type(listener).__name__}.{event}", error)

    def latest(self, symbol: str) -> Quote | None:
        with self._lock:
            return self._latest.get(symbol)

    def latest_and_previous(self, symbol: str) -> tuple[Quote | None, Quote | None]:
        """The newest quote of `symbol` and the one it replaced, read together (so a quote
        arriving between two reads cannot pair a newest with the wrong previous)."""
        with self._lock:
            return self._latest.get(symbol), self._previous.get(symbol)

    def snapshot(self) -> dict[str, Quote]:
        """A copy of the newest quote of every symbol (for the quotes file thread)."""
        with self._lock:
            return dict(self._latest)

    def connected_at(self) -> datetime | None:
        """When the transport last came up: a quote received before it predates a gap in the
        stream, so it may no longer be its symbol's market (for the quotes file thread)."""
        with self._lock:
            return self._connected_at

    def forget(self, symbol: str) -> None:
        with self._lock:
            self._latest.pop(symbol, None)
            self._previous.pop(symbol, None)

    def last_receipt(self) -> datetime | None:
        with self._lock:
            times = [q.receipt_time for q in self._latest.values()]
        return max(times) if times else None

    def take_events(self) -> list[tuple[str, dict[str, Any]]]:
        with self._lock:
            events = list(self._events)
            self._events.clear()
        return events


@dataclass(frozen=True)
class DiscoveryState:
    at: datetime
    summary: str
    candidates: tuple[Candidate, ...]


class DiscoveryCancelled(Exception):
    """The run is stopping: the discovery pass in flight ends before its next request."""


class _StopsBetweenRequests:
    """The reads of one discovery pass, refused once `stopping` is set: a pass in flight at
    shutdown ends at its next request (the one being sent finishes or times out on its own),
    so it never runs on into the shutdown or appends to a capture file being closed."""

    def __init__(self, source: MarketData, stopping: threading.Event) -> None:
        self._source = source
        self._stopping = stopping
        self.provider = source.provider

    def _check(self) -> None:
        if self._stopping.is_set():
            raise DiscoveryCancelled("the run is stopping")

    def screener(self, kind: ScreenerKind,
                 session: ScreenerSession = ScreenerSession.REGULAR) -> list[ScreenerRow]:
        self._check()
        return self._source.screener(kind, session)

    def snapshot(self, symbols: Sequence[str]) -> list[Quote]:
        self._check()
        return self._source.snapshot(symbols)

    def profiles(self, symbols: Sequence[str], *,
                 budget_reserve: int = 0) -> list[InstrumentProfile]:
        self._check()
        return self._source.profiles(symbols, budget_reserve=budget_reserve)

    def bars(self, symbols: Sequence[str], count: int, *, budget_reserve: int = 0,
             session: ScreenerSession = ScreenerSession.REGULAR) -> list[Bar]:
        self._check()
        return self._source.bars(symbols, count, budget_reserve=budget_reserve, session=session)


@dataclass(frozen=True)
class DiscoveryOutcome:
    """One finished discovery pass, handed from the discovery thread to the loop."""

    started: datetime  # local clock at the start: the minute the pass belongs to
    finished: datetime  # local clock at the end: the pass record's receipt time
    seconds: float  # how long the pass took (monotonic clock)
    result: DiscoveryResult | None  # None when it failed
    error: Exception | None  # why it failed (any exception: never raised into the loop)
    ignition_error: Exception | None = None  # the screener-signal observer's failure, if any


class _Tee:
    """Discovery's capture sink: the capture writer, then the screener-signal observer. An
    observer failure is kept (journaled by the loop) and never reaches discovery."""

    def __init__(self, capture: CaptureWriter | None, ignition: Ignition) -> None:
        self.capture = capture
        self.ignition = ignition
        self.error: Exception | None = None

    def _observe(self, call: Callable[[], None]) -> None:
        try:
            call()
        except Exception as exc:  # noqa: BLE001 - an observer never stops discovery
            self.error = self.error or exc

    def screener(self, rows: Sequence[ScreenerRow], provider: str, receipt_time: datetime,
                 *, session: ScreenerSession | None = None) -> None:
        """Regular-session lists go to screener.jsonl and the ignition observer; an extended
        pass's lists go to screener-recorded.jsonl with their session (data/capture.py)."""
        if session is not None:
            if self.capture is not None:
                self.capture.screener(rows, provider, receipt_time,
                                      file=SCREENER_RECORDED_FILE, session=session)
            return
        if self.capture is not None:
            self.capture.screener(rows, provider, receipt_time)
        self._observe(lambda: self.ignition.screener(rows, provider, receipt_time))

    def screener_skipped(self, kinds: Sequence[ScreenerKind], cause: str, source: str,
                         receipt_time: datetime) -> None:
        if self.capture is not None:
            self.capture.screener_skipped(kinds, cause, source, receipt_time)

    def bars(self, bars: Sequence[Bar], provider: str, receipt_time: datetime,
             *, session: ScreenerSession | None = None) -> None:
        if self.capture is not None:
            self.capture.bars(bars, provider, receipt_time, session=session)

    def quotes(self, quotes: Sequence[Quote], provider: str, source: str) -> None:
        if self.capture is not None:
            self.capture.quotes(quotes, provider, source)
        self._observe(lambda: self.ignition.quotes(quotes, provider, source))


Spawn = Callable[[Callable[[], None]], threading.Thread | None]


def daemon_thread(target: Callable[[], None]) -> threading.Thread:
    """Run `target` on a daemon thread: a pass in flight never keeps the process alive."""
    thread = threading.Thread(target=target, name=DISCOVERY_THREAD, daemon=True)
    thread.start()
    return thread


class DiscoveryWorker:
    """At most one discovery pass at a time, off the trading loop. The loop starts a pass
    (`start`) and later takes its outcome (`take`, never waits); the thread only runs the job
    and keeps the outcome, which the loop journals itself. A new pass starts only once the
    previous outcome was taken. `spawn` runs the job (a daemon thread; tests run it in place).
    `stop` refuses new passes, tells the pass in flight to end before its next request and
    waits for it at most the given time."""

    def __init__(self, spawn: Spawn = daemon_thread) -> None:
        self._spawn = spawn
        self._lock = threading.Lock()
        self._running = False
        self._outcome: DiscoveryOutcome | None = None
        self._thread: threading.Thread | None = None  # touched by the loop thread only
        self.stopping = threading.Event()

    def busy(self) -> bool:
        """A pass is in flight, or its outcome has not been taken yet."""
        with self._lock:
            return self._running or self._outcome is not None

    def start(self, job: Callable[[], DiscoveryOutcome]) -> bool:
        """Start `job` unless a pass is busy or the run is stopping; True when started."""
        with self._lock:
            if self._running or self._outcome is not None or self.stopping.is_set():
                return False
            self._running = True

        def run() -> None:
            outcome: DiscoveryOutcome | None = None
            try:
                outcome = job()  # never raises: every failure is an outcome
            finally:
                with self._lock:
                    self._outcome = outcome
                    self._running = False

        try:
            self._thread = self._spawn(run)
        except BaseException:
            with self._lock:  # no thread: nothing in flight
                self._running = False
            raise
        return True

    def take(self) -> DiscoveryOutcome | None:
        """The finished pass's outcome, once; None while in flight or when there is none."""
        with self._lock:
            outcome, self._outcome = self._outcome, None
        return outcome

    def stop(self, timeout_seconds: float) -> bool:
        """True when no pass is left running after at most `timeout_seconds`."""
        self.stopping.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout_seconds)
            return not thread.is_alive()
        return True


class MarketRuntime:
    def __init__(self, engine: Engine, config: Config, source: MarketData, *,
                 health: StreamHealth, inbox: StreamInbox, capture: CaptureWriter | None,
                 calendar: SessionCalendar | None, today_bars: TodayBars,
                 now: Callable[[], datetime], monotonic: Callable[[], float],
                 spawn: Spawn = daemon_thread, ignition: Ignition | None = None) -> None:
        self.engine = engine
        self.config = config
        self.source = source
        self.health = health
        self.inbox = inbox
        self.capture = capture
        self.calendar = calendar
        self.today_bars = today_bars  # discovery's bars reads, shared with the evaluation
        self.now = now
        self.monotonic = monotonic
        self.ignition = ignition
        listeners: list[QuoteListener] = [health, inbox]
        if capture is not None:
            listeners.append(capture)
        if ignition is not None:
            listeners.append(ignition)
        self.listener = FanOut(*listeners, on_error=inbox.on_listener_error)
        self.settings = DiscoverySettings.from_config(config)
        self.subscribed: set[str] = set()
        self.watch: set[str] = set()  # the strategy's WATCH symbols, set by the service
        # Observers' WATCH and ENTER symbols, set by the service; lowest priority on the stream
        self.observer_watch: set[str] = set()
        self.discovery: DiscoveryState | None = None
        self._refused_symbols = RefusedSymbols()  # unknown to a route, kept for the session
        self._checked_symbols = CheckedSymbols()  # last decided, read least recent first
        # The active strategy's liquidity rules, set by the caller once the strategy is loaded;
        # until then discovery still captures screeners and quotes but keeps no candidate.
        self.screen: Liquidity = NoStrategy()
        self._candidates_retry_at = monotonic()  # candidates off until then after a refusal
        self._observers_retry_at = monotonic()  # observer symbols off until then after one
        self._observers_next_sync = monotonic()  # observer tier changes at most once until then
        self._observers_applied: set[str] = set()  # the observer tier as last chosen
        self._optional: set[str] = set()  # subscribed through subscribe_optional
        self.ticked: set[str] = set()  # held for trades (TICK), as acknowledged
        self._ticks_retry_at = monotonic()  # trades off until then after a failed request
        self._ticks_transport: datetime | None = None  # the connection `ticked` belongs to
        self._pass_minute: datetime | None = None  # the minute of the latest loop pass
        self._first_pass = False  # this loop pass is the first of its minute (or the first)
        self._discovery_anchor: datetime | None = None  # interval counted from here
        self._worker = DiscoveryWorker(spawn)  # the discovery pass in flight, if any
        self.recorder = ScreenerRecorder(config, source, capture)
        self.profiles = ProfileRecorder(config, source, capture, now, spawn)
        self._started = now()
        self._seed_refused_symbols()

    def _seed_refused_symbols(self) -> None:
        """Start the refused-symbol and checked-symbol memories from today's latest discovery
        pass record, so a restart does not split the same refused chunks again on its first
        pass, and continues the check order where the last pass stopped. Unreadable: journaled
        once with the cause, and the memories start empty (they only save requests)."""
        if self.capture is None:
            return
        path = existing(self.capture.path(ny_date_of(self._started), DISCOVERY_FILE))
        if path is None:
            return
        try:
            with open_text(path) as handle:
                lines = handle.readlines()
            found = latest_refusals(lines, str(path))
            checked = latest_checked(lines, str(path))
        except Exception as exc:  # noqa: BLE001 - any unreadable record (a truncated .gz twin
            # raises EOFError) must never stop the bot from starting; it only costs requests
            with self.engine.store.transaction():
                self.engine.store.append(REFUSED_SYMBOLS_UNREAD,
                                         {"detail": str(exc)[
                                             :self.config.market_data.failure_detail_max_chars]},
                                         run_id=self.engine.run_id)
            return
        if found is not None:
            self._refused_symbols.seed(*found)
        if checked is not None:
            self._checked_symbols.seed(*checked)

    def bind(self) -> None:
        """Bind the stream listener before the stream starts, so the first connect is seen."""
        try:
            self.source.subscribe([], self.listener)
        except Exception as exc:  # noqa: BLE001 - see _sync_subscriptions
            self.inbox.on_error("bind", exc)

    # --- one pass, called by the service after the engine's broker work ---------------------

    def tick(self, *, discover: bool = True) -> None:
        """`discover=False` while protection needs the loop (runtime/protection.py), and
        whenever the strategy's evaluation starts discovery itself (`discover()`, after the
        positions and WATCH symbols of the minute): the stream, a finished discovery pass,
        subscriptions and the stream-loss exit still run."""
        minute = self.now().replace(second=0, microsecond=0)
        self._first_pass = minute != self._pass_minute
        self._pass_minute = minute
        self._journal_stream_events()
        self.collect()
        self._sync_subscriptions()  # new candidates: on the next pass, a second later
        self._sync_ticks()
        self._flush_trades()
        self._exit_on_stream_loss()
        if discover:
            self.discover()
            self.collect()  # a pass run in place (tests) is journaled in this same pass

    def discovering(self) -> bool:
        """A discovery pass is in flight (or finished and not yet collected)."""
        return self._worker.busy()

    def close(self, timeout_seconds: float) -> bool:
        """At the end of the run: no new pass; a pass in flight ends before its next request
        and is waited for at most `timeout_seconds`, then abandoned (a daemon thread). True
        when none is left running. Never collected: the loop has stopped. The profile round
        in flight ends the same way, after the pass (each waited for at most the timeout)."""
        passes = self._worker.stop(timeout_seconds)
        return self.profiles.stop(timeout_seconds) and passes

    def candidates(self) -> list[str]:
        """The symbols of the latest discovery's candidates, best first."""
        found = self.discovery
        return [] if found is None else [c.instrument.symbol for c in found.candidates]

    def _journal_stream_events(self) -> None:
        events = self.inbox.take_events()
        if not events:
            return
        store = self.engine.store
        with store.transaction():
            for kind, body in events:
                store.append(kind, body, run_id=self.engine.run_id)

    def _position_symbols(self) -> set[str]:
        symbols = set()
        for trade in self.engine.trades():
            if self.engine.expected_quantity(self.engine.orders(trade.trade_id)) > 0:
                symbols.add(trade.symbol)
        return symbols

    def _entry_symbols(self) -> set[str]:
        """Symbols with a working entry: their quotes decide whether it may keep resting."""
        return {o.symbol for o in self.engine.live_orders() if o.leg is Leg.ENTRY}

    def _candidate_symbols(self) -> set[str]:
        # Only on a live transport: a subscribe while down is queued silently and sent by the
        # next connect's resubscribe of the full set, where a refusal cannot be rolled back.
        if (self.discovery is None or not self.health.transport.up
                or self.monotonic() < self._candidates_retry_at):
            return set()
        best = self.discovery.candidates[:self.config.market_data.candidate_subscriptions]
        return {c.instrument.symbol for c in best}

    def _trim(self, symbols: set[str], room: int,
              first: frozenset[str] | set[str] = frozenset()) -> set[str]:
        """At most `room` of `symbols`: those in `first`, then those already subscribed, then
        by name."""
        ordered = sorted(symbols, key=lambda s: (s not in first, s not in self.subscribed, s))
        return set(ordered[:max(room, 0)])

    def _observer_symbols(self, taken: set[str], trading: bool) -> set[str]:
        """The observer tier: symbols the observers watch that the higher tiers (`taken`) do
        not, at most `observer_subscriptions` and never more than the slots left free after
        the higher tiers and `stream_reserved_symbols`, so it shrinks at once when they need
        room. Otherwise it changes at most once per `observer_resync_seconds`, so it costs at
        most one subscribe and one unsubscribe request per period; symbols already subscribed
        keep their slot. While `trading` (a position or a working entry) it is not changed
        except to give slots back: any failed (un)subscribe reconnects the whole stream,
        which must not happen to a position's quotes for an observer. Same live-transport
        rule as candidates. The screener-signal observer's open paper trades come first."""
        now = self.monotonic()
        if not self.health.transport.up:
            self._observers_applied = set()
            return set()
        md = self.config.market_data
        free = md.stream_max_symbols - md.stream_reserved_symbols - len(taken)
        cap = max(min(md.observer_subscriptions, free), 0)
        live = self._observers_applied & self.subscribed  # what this tier really holds
        if now >= self._observers_next_sync and not trading and now >= self._observers_retry_at:
            self._observers_next_sync = now + float(md.observer_resync_seconds)
            # A symbol a higher tier subscribed and is dropping leaves by that tier's path;
            # the observer tier may take it again on a later resync, optionally.
            paper = set() if self.ignition is None else self.ignition.watching()
            wanted = (self.observer_watch | paper) - taken - (self.subscribed - self._optional)
            self._observers_applied = self._trim(wanted, cap, paper)
        else:
            # No new symbol while trading, in a retry pause or between resyncs: only what is
            # live stays, trimmed to the room left.
            self._observers_applied = self._trim(live - taken, cap)
        return set(self._observers_applied)

    def _sync_subscriptions(self) -> None:
        """One pass of `_apply_subscriptions`; a change of the bot's subscribed set is
        journaled as `stream-subscriptions`: the symbols `added` and `removed` by this pass,
        then the whole set (`subscribed`) and the part of it on the optional path
        (`optional`). It is the bot's own record of what it asked for and was not refused,
        so a day's quotes and latency can be read against what was subscribed when; the
        symbols a failed unsubscribe may have left on the connection are not in it."""
        before = set(self.subscribed)
        try:
            self._apply_subscriptions()
        finally:
            if self.subscribed != before:
                store = self.engine.store
                with store.transaction():
                    store.append(STREAM_SUBSCRIPTIONS, {
                        "added": sorted(self.subscribed - before),
                        "removed": sorted(before - self.subscribed),
                        "subscribed": sorted(self.subscribed),
                        "optional": sorted(self._optional & self.subscribed)},
                        run_id=self.engine.run_id)

    def _apply_subscriptions(self) -> None:
        """L1 for the open position and the strategy's WATCH symbols (spec 6), then the best
        discovery candidates, so a quote is there the first minute the strategy says ENTER,
        then the observers' WATCH symbols so their results are not limited to the active
        strategy's symbols. Candidates and observer symbols are kept only while the transport
        is up, and each tier goes in its own request after the one above it; lower tiers give
        their slots back first. A refused tier stays off for `candidate_retry_seconds`.
        Candidates and observer symbols go through `subscribe_optional` /
        `unsubscribe_optional`: no position or entry depends on them, so they never take the
        subscribe budget reserve, and their failure never reconnects the stream (a reconnect
        cuts the position's quotes and can end in the stream-loss exit). Only subscribing the
        position, entry and WATCH symbols uses the required path; every unsubscribe is
        optional."""
        trading = self._position_symbols() | self._entry_symbols()
        essential = trading | self.watch
        md = self.config.market_data
        # Lower tiers give their slots back first, so the essential request fits whenever it
        # fits the connection at all.
        candidates = self._trim(self._candidate_symbols() - essential,
                                md.stream_max_symbols - len(essential))
        observed = self._observer_symbols(essential | candidates, bool(trading))
        desired = essential | candidates | observed
        removed = self.subscribed - desired
        if self._ticks_connection() and removed & self.source.tick_slots():
            # TICK goes first: a symbol still held for trades keeps its slot at the provider,
            # and a required subscribe in this same pass could then pass the cap (a 417 and a
            # reconnect).
            self._hold_ticks(self.ticked - removed)
        if removed:
            # Every removal goes the optional way, whatever tier subscribed the symbol: no
            # quote anyone needs is lost by it, and its failure must never reconnect the
            # stream (the leftovers are counted as maybe-held instead).
            try:
                self.source.unsubscribe_optional(sorted(removed),
                                                 md.stream_reserved_subscribe_requests)
            except Exception as exc:  # noqa: BLE001 - never ends the loop, no reconnect
                self.inbox.on_error("unsubscribe", exc)
            self._optional -= removed
            self.health.untrack(removed)
            for symbol in removed:
                self.inbox.forget(symbol)
            self.subscribed -= removed
        if not self._subscribe(essential - self.subscribed, "subscribe"):
            return
        retry = float(self.config.market_data.candidate_retry_seconds)
        if not self._subscribe(candidates - self.subscribed, "subscribe-candidates",
                               optional=True):
            self._candidates_retry_at = self.monotonic() + retry
            return
        if not self._subscribe(observed - self.subscribed, "subscribe-observers",
                               optional=True):
            # The live part of the tier stays; only the refused additions wait.
            self._observers_retry_at = self.monotonic() + retry

    def _sync_ticks(self) -> None:
        """Hold TICK (stream trades) for the position, entry and WATCH symbols that are
        subscribed for quotes, while `[market_data] stream_ticks_enabled` and the transport is
        up. A change is journaled as `stream-ticks` (added, removed, the whole set); a failed
        request is a stream error and trades stay off for `stream_ticks_retry_seconds`. It
        never touches the quote subscriptions. A new connection holds no TICK until this asks
        again, so the set is cleared on every transport change."""
        md = self.config.market_data
        if not self._ticks_connection():
            return
        if not md.stream_ticks_enabled:
            wanted: set[str] = set()
        else:
            if self.monotonic() < self._ticks_retry_at:
                return
            essential = self._position_symbols() | self._entry_symbols() | self.watch
            wanted = essential & self.subscribed
        self._hold_ticks(wanted)

    def _ticks_connection(self) -> bool:
        """True while the transport is up. `ticked` belongs to one connection: on any transport
        change it is cleared first, so nothing is released or asked on a connection that never
        held it, and a retry wait from the old connection does not carry over."""
        transport = self.health.transport
        if not transport.up or transport.since != self._ticks_transport:
            if transport.since != self._ticks_transport:
                self._ticks_retry_at = self.monotonic()
            self._ticks_transport = transport.since
            self.ticked = set()
        return transport.up

    def _hold_ticks(self, wanted: set[str]) -> None:
        """One `set_ticks` when `wanted` differs from what is held; `ticked` then follows what
        the session really holds (a failed request may have done part of it), and a change is
        journaled once."""
        if wanted == self.ticked and self.source.tick_slots() <= wanted:
            return  # nothing to ask, and nothing unwanted may still take a slot
        md = self.config.market_data
        try:
            self.source.set_ticks(sorted(wanted), md.stream_reserved_subscribe_requests)
        except Exception as exc:  # noqa: BLE001 - a stream problem never ends the loop
            self.inbox.on_error("ticks", exc)
            self._ticks_retry_at = self.monotonic() + float(md.stream_ticks_retry_seconds)
        held = set(self.source.held_ticks())
        if held == self.ticked:
            return
        added, removed = sorted(held - self.ticked), sorted(self.ticked - held)
        self.ticked = held
        store = self.engine.store
        with store.transaction():
            store.append(STREAM_TICKS, {"added": added, "removed": removed,
                                        "ticked": sorted(held)},
                         run_id=self.engine.run_id)

    def _flush_trades(self) -> None:
        if self.capture is None:
            return
        try:
            self.capture.flush_trades(self.now())
        except CaptureError as exc:
            journal_capture_failed(self.engine.store, self.engine.run_id, "ticks", exc,
                                   self.config.market_data.failure_detail_max_chars)

    def _subscribe(self, added: set[str], where: str, optional: bool = False) -> bool:
        if not added:
            return True
        self.health.track(added)
        try:
            if optional:
                self.source.subscribe_optional(
                    sorted(added), self.listener,
                    self.config.market_data.stream_reserved_subscribe_requests)
            else:
                self.source.subscribe(sorted(added), self.listener)
        except Exception as exc:  # noqa: BLE001 - a stream problem never ends the loop
            self.inbox.on_error(where, exc)
            self.health.untrack(added)
            return False
        self.subscribed |= added
        if optional:
            self._optional |= added
        return True

    def _in_regular_session(self, now: datetime) -> tuple[bool, datetime | None]:
        if self.calendar is None:
            return False, None
        try:
            day = self.calendar.day_at(now)
        except CalendarRefused:
            return False, None
        return day.in_regular_session(now), day.regular_open

    def record_screeners(self, day: MarketDay, now: datetime) -> list[ScreenerRow] | None:
        """Outside the regular session: one screener round when due (runtime.screeners). A
        capture that cannot be written is journaled (`capture-failed`) and the round counts as
        not read."""
        cap = self.config.market_data.failure_detail_max_chars
        try:
            rows = self.recorder.tick(day, now)
        except CaptureError as exc:
            journal_capture_failed(self.engine.store, self.engine.run_id, "screener-recorder",
                                   exc, cap)
            return None
        if rows is not None:
            self.profiles.submit(rows)  # read on their own thread: the loop never waits
        return rows

    def _exit_on_stream_loss(self) -> None:
        """Transport lost with a position open, in the regular session: market exit through
        the normal path, after `stream_lost_exit_seconds` (spec 6)."""
        now = self.now()
        regular, _ = self._in_regular_session(now)
        if not regular:
            return
        transport = self.health.transport
        if transport.up:
            return
        since = transport.since or self._started
        if now - since < timedelta(seconds=float(self.config.market_data.stream_lost_exit_seconds)):
            return
        positions = self._position_symbols()
        for trade in self.engine.trades():
            if trade.symbol in positions and not trade.exit_requested:
                self.engine.request_exit(trade.trade_id, STREAM_LOST_EXIT)

    def discover(self) -> None:
        """Start one discovery pass on the discovery thread, in a session the active strategy
        decides in (`decision_session`: the regular one, or an enabled extended window it is
        listed for), only in
        the first loop pass of a minute (after `tick` of that pass), only when no pass is in
        flight, and at least `discovery_interval_seconds` after the previous start, so the bars
        route's 60 s window is not asked twice for a whole pass. The interval is counted from
        the start of the minute the previous pass began in (the first pass of a minute starts
        a fraction of a second after it, so counting from the exact start would skip every
        other minute), except after the bot's very first pass, which may be mid-minute: then
        from that exact start. With 60 s every pass starts at the start of a minute, so its
        bars reads were sent after the minute just completed and the evaluation of that minute
        reuses them (TodayBars). A pass still in flight at a minute's first pass skips that
        minute (one pass at a time); `collect` takes the outcome on a later loop pass."""
        if not self._first_pass:
            return
        self._first_pass = False  # at most once per loop pass
        now = self.now()
        interval = timedelta(seconds=float(self.config.market_data.discovery_interval_seconds))
        if self._discovery_anchor is not None and now - self._discovery_anchor < interval:
            return
        if self.calendar is None:
            return
        try:
            day = self.calendar.day_at(now)
            deciding = decision_session(day, now, self.config)
        except CalendarRefused:
            return
        if deciding is None:
            return
        session, session_open = deciding
        if self._worker.busy():
            return
        startup = self._discovery_anchor is None and now - self._started < interval
        anchor = now if startup else now.replace(second=0, microsecond=0)
        # Everything the thread uses is taken here; it never touches the store, the engine,
        # subscriptions or this object's state.
        source = _StopsBetweenRequests(self.source, self._worker.stopping)
        settings, screen, ignition = self.settings, self.screen, self.ignition
        tee = None if ignition is None else _Tee(self.capture, ignition)
        capture = self.capture if tee is None else tee
        refused, checked, today_bars, clock, monotonic = (
            self._refused_symbols, self._checked_symbols, self.today_bars, self.now,
            self.monotonic)
        # A wait for the budget ends at once when the run stops; the next read then refuses.
        wait = self._worker.stopping.wait

        def job() -> DiscoveryOutcome:
            begun = monotonic()
            try:
                result = discover(source, settings, screen, session_open, clock, capture,
                                  refused, today_bars, wait, checked, session)
            except Exception as exc:  # noqa: BLE001 - collected and journaled by the loop
                return DiscoveryOutcome(now, clock(), monotonic() - begun, None, exc)
            failed: Exception | None = None
            if tee is not None and ignition is not None:
                failed = tee.error
                try:
                    ignition.after_pass(day, result.universe_symbols(), clock())
                except Exception as exc:  # noqa: BLE001 - journaled by the loop
                    failed = failed or exc
            return DiscoveryOutcome(now, clock(), monotonic() - begun, result, None, failed)

        if self._worker.start(job):
            self._discovery_anchor = anchor

    def collect(self) -> None:
        """On the loop thread, never waiting: journal a finished pass, if any. A failure is
        `discovery-failed` (tried again at the next interval); a pass is `discovery` with its
        `seconds`, after its discovery.jsonl record, and its candidates become the list.
        Failures of the profile thread's rounds are journaled here too (`capture-failed`)."""
        for exc in self.profiles.take_errors():
            journal_capture_failed(self.engine.store, self.engine.run_id, PROFILE_RECORDER,
                                   exc, self.config.market_data.failure_detail_max_chars)
        outcome = self._worker.take()
        if outcome is None:
            return
        if outcome.ignition_error is not None:
            exc = outcome.ignition_error
            with self.engine.store.transaction():
                self.engine.store.append(IGNITION_FAILED, {
                    "error": type(exc).__name__,
                    "detail": str(exc)[:self.config.market_data.failure_detail_max_chars]},
                    run_id=self.engine.run_id)
        result = outcome.result
        if result is None:
            assert outcome.error is not None
            self._journal_failure(outcome.error)
            return
        self.profiles.submit(result.screened)  # read on their own thread, after the pass
        candidates, kept = self._with_earlier(result)
        summary = result.summary()
        if kept:
            summary += f"; kept {len(kept)} earlier candidates not reached"
        self.discovery = DiscoveryState(outcome.started, summary, candidates)
        if self.capture is not None:
            try:
                self.capture.discovery(pass_record(result, outcome.finished), outcome.finished)
            except CaptureError as exc:  # the candidates stay; the record is missing
                self._journal_failure(exc)
                return
        with self.engine.store.transaction():
            self.engine.store.append(DISCOVERY, {
                "summary": summary, "evaluated": result.evaluated,
                "candidates": [c.instrument.symbol for c in candidates], "kept": kept,
                "seconds": outcome.seconds},
                run_id=self.engine.run_id)

    def _journal_failure(self, exc: Exception) -> None:
        """`detail` is the error's own text: the route, HTTP status and provider error code
        for a failed read (never a body, credential or account id), cut to
        `failure_detail_max_chars`; a cut row also has the whole text's length."""
        detail = str(exc)
        cap = self.config.market_data.failure_detail_max_chars
        body: dict[str, object] = {"error": type(exc).__name__, "detail": detail[:cap]}
        if len(detail) > cap:
            body["detail_length"] = len(detail)
        with self.engine.store.transaction():
            self.engine.store.append(DISCOVERY_FAILED, body, run_id=self.engine.run_id)

    def _with_earlier(self, result: DiscoveryResult) -> tuple[tuple[Candidate, ...], list[str]]:
        """A pass that stopped early (bars budget, delayed data, a screener or snapshot
        budget) never shrinks the candidate list by what it did not reach: the previous
        pass's candidates whose symbol this pass neither accepted nor refused stay, after this
        pass's own. Returns the candidates and the symbols kept from before."""
        if result.stopped is None or self.discovery is None:
            return result.candidates, []
        reached = ({c.instrument.symbol for c in result.candidates}
                   | {r.symbol for r in result.rejections})
        earlier = tuple(c for c in self.discovery.candidates
                        if c.instrument.symbol not in reached)
        return result.candidates + earlier, [c.instrument.symbol for c in earlier]

    # --- status ----------------------------------------------------------------------------

    def freshness(self, last_broker_read_at: datetime | None) -> api.Freshness:
        positions = sorted(self._position_symbols() & self.subscribed)
        if not positions:
            stream = api.StreamHealth.OFF
        else:
            state = self.health.state(positions[0], self.now())
            stream = {StreamState.FRESH: api.StreamHealth.FRESH,
                      StreamState.QUIET: api.StreamHealth.QUIET,
                      StreamState.LOST: api.StreamHealth.LOST}[state]
        return api.Freshness(last_broker_read_at, self.inbox.last_receipt(), stream)


def journal_capture_failed(store: Store, run_id: str, what: str, exc: Exception,
                           detail_max_chars: int) -> None:
    """One `capture-failed` row: what was not written and the error's own text, cut to
    `detail_max_chars` (a CaptureError names the file and the OS error, never a credential)."""
    detail = str(exc)
    body: dict[str, object] = {"what": what, "error": type(exc).__name__,
                               "detail": detail[:detail_max_chars]}
    with store.transaction():
        store.append(CAPTURE_FAILED, body, run_id=run_id)
