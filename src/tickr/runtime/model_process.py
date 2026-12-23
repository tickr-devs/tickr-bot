"""The bot's side of the model's process: one child a trading day, its scores for the loop.

`runtime.model_start` builds it while `[model] enabled` is true. `ModelProcess` is the
`ScoreSource` of `runtime.model_evaluation.ModelEvaluator`, which asks it once a pass; nothing
here waits.

- `[model] process_lead_minutes` before 04:00 New York of a trading day it starts the day's child
  (`tickr.model.serve`) and attaches the relay to the bot's Massive stream (`tickr.model.relay`).
  The child must see the day's bars from their first: a bot that starts after 04:00 has no model
  that day (`started_after_open`), and says so.
- The child asks for symbols and answers each closed minute with its scores; a thread here reads
  the answers.
- Anything that goes wrong costs the model its day, never the bot: the child fails with a cause,
  ends on its own (`process_ended`), reads too slowly (`feed_behind`), or its pipe breaks. The
  relay detaches, the child is killed, `failed` has the cause, and no other child starts before
  the next trading day."""

from __future__ import annotations

import collections
import logging
import multiprocessing
import threading
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

from tickr.calendar import CalendarRefused, MarketDay, SessionCalendar
from tickr.config import Config, credential_variables
from tickr.model import serve
from tickr.model.relay import FrameRelay
from tickr.model.stream import SharedStream
from tickr.runtime.model_evaluation import ScoredMinute

STARTED_AFTER_OPEN = "started_after_open"
PROCESS_ENDED = "process_ended"
NS_PER_MICROSECOND = 1000  # unit factor

log = logging.getLogger(__name__)


class _Day:
    """One day's child, its relay and the thread that reads its answers."""

    def __init__(self, cfg: Config, stream: SharedStream, day: date,
                 target: Callable[..., None]) -> None:
        context = multiprocessing.get_context("spawn")
        inbox, self._messages = context.Pipe(duplex=False)
        self._answers, outbox = context.Pipe(duplex=False)
        # it reads Massive itself (history, reference, the backfill), and nothing else
        massive = {cfg.massive.api_key_variable, cfg.massive.files_key_id_variable,
                   cfg.massive.files_secret_variable}
        self.day = day
        self.failed: str | None = None
        self.ready = False
        self.symbols: frozenset[str] = frozenset()  # what the child asked for so far
        self.minutes: collections.deque[ScoredMinute] = collections.deque()
        self.relay = FrameRelay(cfg, stream, self._messages.send)
        self.process = context.Process(
            target=target, name="model", daemon=True,
            args=(cfg, day, credential_variables(cfg) - massive, inbox, outbox))
        self.process.start()
        inbox.close()  # the child's ends: its death then reads as the end of the pipe here
        outbox.close()
        self.relay.start()
        self._reader = threading.Thread(target=self._read, name="model-answers", daemon=True)
        self._reader.start()

    def _read(self) -> None:
        cause: str | None = PROCESS_ENDED
        try:
            while True:
                kind, *rest = self._answers.recv()
                if kind == serve.FOLLOW:
                    self.symbols |= frozenset(rest[0])  # one writer: this thread
                    self.relay.follow(rest[0])
                elif kind == serve.READY:
                    self.ready = True
                elif kind == serve.SCORES:
                    start_ns, scores, seconds = rest
                    self.minutes.append(ScoredMinute(
                        datetime.fromtimestamp(0, UTC)
                        + timedelta(microseconds=start_ns // NS_PER_MICROSECOND),
                        scores, round(seconds, 3)))
                elif kind == serve.FAILED:
                    cause = rest[0]
                    log.error("model: no scores for %s: %s %s", self.day, *rest)
                    break
                elif kind == serve.DONE:
                    cause = None
                    break
        except (EOFError, OSError):
            pass
        self.failed = self.failed or self.relay.failed or cause
        self.stop(0)

    def stop(self, timeout_seconds: float) -> None:
        """Detach from the stream and end the child: it computes nothing that must be kept."""
        self.relay.stop(timeout_seconds)
        if self.process.is_alive():
            self.process.kill()


class ModelProcess:
    """See the module docstring. `target` is the child's body (`tickr.model.serve.main`)."""

    def __init__(self, cfg: Config, stream: SharedStream, calendar: SessionCalendar,
                 now: Callable[[], datetime], target: Callable[..., None] = serve.main) -> None:
        self.cfg = cfg
        self.stream = stream
        self.calendar = calendar
        self.now = now
        self.target = target
        self.lead = timedelta(minutes=cfg.model.process_lead_minutes)
        self._day: _Day | None = None
        self._seen: date | None = None  # the latest trading day a child was started or refused for
        self._late: str | None = None
        self._held: frozenset[str] = frozenset()

    @property
    def failed(self) -> str | None:
        """Why there are no more scores today, None while the day's child works (or none is due)."""
        if self._day is None:
            return self._late
        return self._day.failed or self._day.relay.failed

    @property
    def symbols(self) -> frozenset[str]:
        return frozenset() if self._day is None else self._day.symbols

    def take(self) -> ScoredMinute | None:
        self._follow_clock()
        day = self._day
        if day is None:
            return None
        if day.relay.failed is not None and day.process.is_alive():
            day.process.kill()  # its answers then end, and the reader closes the day
        return day.minutes.popleft() if day.minutes else None

    def hold(self, symbols: frozenset[str]) -> None:
        if symbols != self._held:
            self._held = symbols
            self._tell()

    def _tell(self) -> None:
        if self._day is not None:
            self._day.relay.tell((serve.HELD, sorted(self._held)))

    def _follow_clock(self) -> None:
        """Start the day's child when its time has come; at most one a trading day."""
        now = self.now()
        try:
            day: MarketDay = self.calendar.day_at(now)
        except CalendarRefused:
            return  # no session today: a finished day's child has ended by itself
        if day.ny_date == self._seen or now < day.premarket_open - self.lead:
            return
        self._seen = day.ny_date
        self.close(0)
        self._late = STARTED_AFTER_OPEN if now >= day.premarket_open else None
        if self._late is None:
            self._day = _Day(self.cfg, self.stream, day.ny_date, self.target)
            self._tell()

    def close(self, timeout_seconds: float) -> None:
        if self._day is not None:
            self._day.stop(timeout_seconds)
            self._day = None
