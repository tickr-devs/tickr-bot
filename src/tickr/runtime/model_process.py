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
- Anything that goes wrong costs the model its day, never the bot: the child cannot be started
  (`process_not_started`), fails with a cause, ends on its own (`process_ended`), reads too slowly
  (`feed_behind`), or says what cannot be followed. The relay detaches, the child is killed,
  `failed` has the cause, and no other child starts before the next trading day.
- What the child said last is the day's end: a child that failed or finished leaves at once, so
  the relay's pipe breaks too, and that is no cause of its own.

The child is started with the bot's environment without its credential variables, Massive's
excepted: it never held the others, so nothing in it can give them away."""

from __future__ import annotations

import collections
import logging
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from multiprocessing import Pipe

from tickr.calendar import CalendarRefused, MarketDay, SessionCalendar
from tickr.config import Config, credential_variables, environ_without
from tickr.model import serve
from tickr.model.errors import ModelRefused
from tickr.model.relay import PIPE_CLOSED, FrameRelay
from tickr.model.stream import SharedStream
from tickr.runtime.model_evaluation import ScoredMinute

STARTED_AFTER_OPEN = "started_after_open"
NOT_STARTED = "process_not_started"
PROCESS_ENDED = "process_ended"
ANSWER_UNREADABLE = "answer_unreadable"
COMMAND = (sys.executable, "-m", serve.__name__)
NS_PER_MICROSECOND = 1000  # unit factor

log = logging.getLogger(__name__)


class _Day:
    """One day's child, its relay and the thread that reads its answers."""

    def __init__(self, cfg: Config, stream: SharedStream, day: date,
                 command: Sequence[str]) -> None:
        # it reads Massive itself (history, reference, the backfill), and nothing else
        massive = {cfg.massive.api_key_variable, cfg.massive.files_key_id_variable,
                   cfg.massive.files_secret_variable}
        self.day = day
        self.failed: str | None = None  # set once, by the reader, when the day's answers ended
        self.ended = False  # set after `failed`, by the reader: no further minute comes
        self.symbols: frozenset[str] = frozenset()  # what the child asked for so far
        self.minutes: collections.deque[ScoredMinute] = collections.deque()
        inbox, self._messages = Pipe(duplex=False)
        self._answers, outbox = Pipe(duplex=False)
        try:
            ends = inbox.fileno(), outbox.fileno()
            self.process = subprocess.Popen(
                [*command, *map(str, ends)], stdin=subprocess.DEVNULL, pass_fds=ends,
                env=environ_without(credential_variables(cfg) - massive))
        except BaseException:
            self._messages.close()
            self._answers.close()
            raise
        finally:
            inbox.close()  # the child's ends: its death then reads as the end of the pipe here
            outbox.close()
        self.relay = FrameRelay(cfg, stream, self._messages.send)
        self.relay.tell((cfg, day))  # the first message; a send may block, the relay's thread does
        self._reader = threading.Thread(target=self._read, name="model-answers", daemon=True)
        try:
            self.relay.start()
            self._reader.start()
        except BaseException:
            self.stop(0)
            self.process.wait()
            self._messages.close()
            self._answers.close()
            raise

    def _read(self) -> None:
        cause: str | None = None
        try:
            cause = self._answered()
        except (EOFError, OSError):  # it ended without a word, or was killed for its relay
            relay = self.relay.failed
            cause = PROCESS_ENDED if relay in (None, PIPE_CLOSED) else relay
        except ModelRefused as exc:
            log.error("model: no scores for %s: %s %s", self.day, exc.cause, exc.detail)
            cause = exc.cause
        except Exception:  # an answer this side cannot read ends the day as any other failure
            log.exception("model: an answer could not be read")
            cause = ANSWER_UNREADABLE
        finally:
            self.failed = cause
            self.ended = True
            self.stop(0)
            self.process.wait()  # killed or ending by itself: nothing of it stays behind

    def _answered(self) -> str | None:
        """Take the child's answers until its last one: the cause it failed with, None when the
        day is done."""
        while True:
            kind, *rest = self._answers.recv()
            if kind == serve.FOLLOW:
                self.symbols |= frozenset(rest[0])  # one writer: this thread
                self.relay.follow(rest[0])
            elif kind == serve.SCORES:
                start_ns, scores, seconds = rest
                self.minutes.append(ScoredMinute(
                    datetime.fromtimestamp(0, UTC)
                    + timedelta(microseconds=start_ns // NS_PER_MICROSECOND),
                    scores, round(seconds, 3)))
            elif kind == serve.FAILED:
                log.error("model: no scores for %s: %s %s", self.day, *rest)
                return rest[0]
            elif kind == serve.DONE:
                return None

    def stop(self, timeout_seconds: float) -> None:
        """Detach from the stream and end the child: it computes nothing that must be kept."""
        self.relay.stop(timeout_seconds)
        self.process.kill()  # nothing once it has ended


class ModelProcess:
    """See the module docstring. `command` starts the child; its ends of the two pipes follow."""

    def __init__(self, cfg: Config, stream: SharedStream, calendar: SessionCalendar,
                 now: Callable[[], datetime], command: Sequence[str] = COMMAND) -> None:
        self.cfg = cfg
        self.stream = stream
        self.calendar = calendar
        self.now = now
        self.command = command
        self.lead = timedelta(minutes=cfg.model.process_lead_minutes)
        self._day: _Day | None = None
        self._seen: date | None = None  # the latest trading day a child was started or refused for
        self._refused: str | None = None  # why that day has no child
        self._held: frozenset[str] = frozenset()

    @property
    def failed(self) -> str | None:
        """Why there are no more scores today, None while the day's child works (or none is due)."""
        if self._day is None:
            return self._refused
        return self._day.failed

    @property
    def symbols(self) -> frozenset[str]:
        """What the loop follows quotes of: none once the day has ended and its last minute is
        taken, for no score can come."""
        day = self._day
        return frozenset() if day is None or (day.ended and not day.minutes) else day.symbols

    def take(self) -> ScoredMinute | None:
        self._follow_clock()
        day = self._day
        if day is None:
            return None
        if day.relay.failed is not None and day.failed is None:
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
        self._refused = STARTED_AFTER_OPEN if now >= day.premarket_open else None
        if self._refused is None:
            try:
                self._day = _Day(self.cfg, self.stream, day.ny_date, self.command)
            except Exception:  # no memory, no process, no thread: the bot goes on
                log.exception("model: the process could not be started")
                self._refused = NOT_STARTED
            self._tell()

    def close(self, timeout_seconds: float) -> None:
        if self._day is not None:
            self._day.stop(timeout_seconds)
            self._day = None
