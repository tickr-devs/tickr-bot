"""Profile recorder: the instrument profile of every screener instrument, captured once a day.

The profile is the day's ticker table row of the instrument (data.massive_profiles: one table
per New York day), so an instrument is read when it is first listed that day and never again:
a later read would return the same row. Each screener round (a discovery pass, or the
pre-market and post-market recorder) hands its rows here.

A round is one read of every due symbol. A read that fails ends the round with a
`profiles-skipped` event in `events.jsonl`: the read's `symbols` and its `cause` (`waiting` is
always 0: nothing is left behind the one read). Everything not read stays due for the next
round. The reads run on a thread of their own (`submit`): neither a discovery
pass nor the loop ever waits for them.

Only reads market data; nothing here decides, places or asks anything of the broker's orders.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from datetime import date, datetime

from tickr.broker.base import BrokerError
from tickr.calendar import ny_date_of
from tickr.config import Config
from tickr.data.base import MarketData, MarketDataError, ScreenerRow
from tickr.data.capture import PROFILES_SKIPPED, CaptureWriter

SYMBOL_SEPARATOR = ","  # the `symbols` of a profiles-skipped event
PROFILE_THREAD = "tickr-profiles"


Spawn = Callable[[Callable[[], None]], threading.Thread | None]


def profile_thread(target: Callable[[], None]) -> threading.Thread:
    """Run `target` on a daemon thread of its own: never keeps the process alive."""
    thread = threading.Thread(target=target, name=PROFILE_THREAD, daemon=True)
    thread.start()
    return thread


class ProfileRecorder:
    """Rounds are handed over with `submit` (by the loop: a collected discovery pass, or a
    recorder round) and read on a thread of their own, so a slow profile route never delays a
    discovery pass, its candidates or the loop. One round runs at a time; rows submitted
    meanwhile replace any earlier ones still waiting (the newest lists are what is due). The
    thread never touches the store: a failure is kept for `take_errors`, which the loop
    journals. `stop` keeps a round from starting its read."""

    def __init__(self, config: Config, source: MarketData, capture: CaptureWriter | None,
                 now: Callable[[], datetime], spawn: Spawn = profile_thread) -> None:
        self.source = source
        self.capture = capture
        self.now = now
        self._spawn = spawn
        self._lock = threading.Lock()  # guards the hand-over state below
        self._pending: tuple[ScreenerRow, ...] | None = None
        self._running = False
        self._errors: list[Exception] = []
        self._thread: threading.Thread | None = None
        self.stopping = threading.Event()
        # Used by the round in flight only (one at a time).
        self._day: date | None = None
        # instrument_id -> when asked that day (a row the provider did not return is not asked
        # again that day either: the day's table has no row for it).
        self._asked: dict[str, datetime] = {}

    def submit(self, rows: Sequence[ScreenerRow]) -> None:
        """Hand a round over; returns at once."""
        if self.capture is None or not rows:
            return
        with self._lock:
            if self.stopping.is_set():
                return
            self._pending = tuple(rows)
            if self._running:
                return  # the running thread takes it next
            self._running = True
        try:
            self._thread = self._spawn(self._drain)
        except BaseException:
            with self._lock:
                self._running = False
            raise

    def _drain(self) -> None:
        while True:
            with self._lock:
                rows, self._pending = self._pending, None
                if rows is None or self.stopping.is_set():
                    self._running = False
                    return
            try:
                self.record(rows, self.now())
            except Exception as exc:  # noqa: BLE001 - kept for the loop to journal
                with self._lock:
                    self._errors.append(exc)

    def take_errors(self) -> list[Exception]:
        """Failures of rounds since the last call (a capture write, for example)."""
        with self._lock:
            errors, self._errors = self._errors, []
        return errors

    def stop(self, timeout_seconds: float) -> bool:
        """No new round; True when none is left running after at most `timeout_seconds`."""
        self.stopping.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout_seconds)
            return not thread.is_alive()
        return True

    def due(self, rows: Sequence[ScreenerRow], now: datetime) -> list[str]:
        """The symbols to read this round: those not asked yet this New York day, in row
        order."""
        return list(dict.fromkeys(r.symbol for r in rows if r.instrument_id not in self._asked))

    def record(self, rows: Sequence[ScreenerRow], now: datetime) -> None:
        """One round for `rows`, on the calling thread."""
        if self.capture is None or not rows:
            return
        today = ny_date_of(now)
        if self._day != today:
            self._day, self._asked = today, {}
        asked = self.due(rows, now)
        if not asked or self.stopping.is_set():
            return  # nothing due, or the run is ending: no read is started now
        wanted = {r.instrument_id: r.symbol for r in rows}
        try:
            got = self.source.profiles(asked)
        except (MarketDataError, BrokerError) as exc:
            self._skipped(asked, type(exc).__name__, now)
            return
        # Only the listed instruments: a stale second row of a symbol is not theirs.
        kept = [p for p in got if wanted.get(p.instrument_id) == p.symbol]
        self.capture.profiles(kept, self.source.provider, now)
        for instrument_id, symbol in wanted.items():
            if symbol in asked:
                self._asked[instrument_id] = now

    def _skipped(self, symbols: Sequence[str], cause: str,
                 now: datetime) -> None:
        if self.capture is not None:
            self.capture.event(PROFILES_SKIPPED, now, symbols=SYMBOL_SEPARATOR.join(symbols),
                               waiting="0", cause=cause)
