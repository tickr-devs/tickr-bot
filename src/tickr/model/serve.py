"""The model's process: one trading day's features and scores beside the bot, never in it.

The bot starts it before the day opens (`tickr.runtime.model_process`) and carries its Massive
stream to it (`tickr.model.relay`). It holds what the trading loop must not: the day's bars, the
ticks of the minute being built, the feature code and the two bundles. It sends no order, was
started without the broker's and the alerts' credentials, and decides nothing: it answers each
closed minute with one `Score` a symbol, and the bot decides (`tickr.runtime.model_evaluation`).

- FIRST it builds the day (`build`): both bundles verified and loaded (one session policy, or
  `session_policies_differ`), the 20 earlier sessions' state, the splits and the stock types.
  Meanwhile the stream is already applied, so its bars are live from before 04:00.
- THEN `DayScores.run` closes minutes: the newest one whose end plus `[model]
  live_wait_after_minute_seconds` the bot's mark has passed. When a close took longer than a
  minute, the minutes in between are converted with the next close and not scored: a late score
  is of no use. The receipt cutoff of a close is the mark, so it uses exactly what the bot had
  received by then.
- ENTRY heads score every row, the exit bundle's heads only the rows of the symbols the bot says
  it holds (`held`), also at a minute they are no candidates of (`LiveFeatures.close`) when it was
  trained on such rows (`Bundle.held_rows`; else `not_in_cohort`). A symbol the features refused
  has its cause and no probability.
- When the stream drops, the closes wait while REST fetches what it did not deliver: the bars of
  the whole market and the ticks of the converted symbols (`LiveFeatures.mend`). One close then
  catches up. `[model] stream_gap_hold_seconds` later bars still missing end the day.
- A failure ends the process for the day with one cause; it never restarts itself.

THE PREVIOUS SESSION. The published minute file of yesterday may not be there before 04:00. When
it is missing the day is built from the bot's own record of yesterday's bars
(`tickr.model.streamday`, `tickr.runtime.bar_arrivals`), and only when that record has no gap
(`previous_day_gaps`): the state would else carry holes the training never had.

It is a program of its own (`python -m tickr.model.serve <read fd> <write fd>`), started with an
environment that never held the credentials it must not have. The two numbers are its ends of the
bot's pipes; the first message is `(config, day)`, then the relay's and `HELD`.

When the machine runs out of memory the kernel should end this process and not the bot, and the
bot goes first on the processor: `_step_back`.
"""

from __future__ import annotations

import datetime
import logging
import os
import shutil
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterable
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any, Protocol

from tickr.calendar import MarketDay, SessionCalendar
from tickr.config import Config, live_wait_seconds
from tickr.model import arrival, features, massive, streamday
from tickr.model.bundle import EXIT_BUNDLE, Bundle, load_configured
from tickr.model.decide import Score
from tickr.model.errors import ModelRefused
from tickr.model.features import full
from tickr.model.histories import Histories
from tickr.model.live import LiveFeatures, StreamTape
from tickr.model.relay import RelayedStream
from tickr.model.rules import entry_rules, exit_rules
from tickr.model.ticks import TickBackfill, TickStore

NS_PER_SECOND = 10**9
OOM_FIRST = "1000"  # the kernel's highest oom_score_adj: ended before every other process
OOM_FILE = Path("/proc/self/oom_score_adj")
TICK_FOLDER = "today"  # inside [model] live_tick_dir
HELD = "held"  # bot -> process: ("held", symbols)
# process -> bot: (FOLLOW, symbols), (SCORES, start ns, symbol -> Score, seconds the close took),
# (FAILED, cause, detail), (DONE,) after the last minute of the day
FOLLOW, SCORES, FAILED, DONE = "follow", "scores", "failed", "done"

log = logging.getLogger(__name__)


class Heads(Protocol):
    """A loaded bundle (`tickr.model.bundle.Scorer`)."""

    bundle: Bundle

    def score(self, rows: Any) -> dict[str, Any]: ...


class DayScores:
    """The closes of one day (module text). `live`: the day's `LiveFeatures`, its clock the
    stream's mark; `end_minute`: the first table minute that is not served."""

    def __init__(self, cfg: Config, live: LiveFeatures, stream: RelayedStream, entry: Heads,
                 exits: Heads, end_minute: int, held: Callable[[], frozenset[str]]) -> None:
        wait = live_wait_seconds(cfg.model)
        if wait is None:
            raise ModelRefused("feature_wait_unmeasured",
                               "[model] live_wait_after_minute_seconds is empty")
        self.wait_ns = int(wait * NS_PER_SECOND)
        self.live = live
        self.stream = stream
        self.entry = entry
        self.exits = exits
        self.end_minute = end_minute
        self.held = held
        self.patience = float(cfg.model.stream_gap_hold_seconds)
        self._holding: float | None = None  # since when the closes wait for a drop's repair
        self.step = float(cfg.model.history_step_seconds)  # what waits for no mark of the bot's

    def _ready_ns(self, minute: int) -> int:
        return self.live._end(minute) + self.wait_ns

    def due(self) -> int | None:
        """The newest minute that may be closed at the stream's mark and is not yet."""
        minute = self.live.closed + 1
        if minute >= self.end_minute or self.stream.mark_ns < self._ready_ns(minute):
            return None
        while minute + 1 < self.end_minute and self.stream.mark_ns >= self._ready_ns(minute + 1):
            minute += 1
        return minute

    def run(self, send: Callable[[int, dict[str, Score], float], None]) -> None:
        """Close and score until the day's last minute; `send` gets each minute's start (ns), its
        scores and the seconds they took."""
        while self.live.closed + 1 < self.end_minute:
            self.stream.wait_mark(self._ready_ns(self.live.closed + 1), self.step)
            self.live.tend()
            if self.stream.failed is not None:
                raise self.stream.failed
            minute = self.due()
            if minute is not None and not self._hold():
                began = time.monotonic()
                scores = self.score(minute)
                send(self.live._end(minute - 1), scores, time.monotonic() - began)

    def _hold(self) -> bool:
        """Whether the closes wait: the stream dropped and what it did not deliver is not there
        yet (`LiveFeatures.mend`). Then the newest minute is closed, the ones before it only
        converted. At most `[model] stream_gap_hold_seconds`: after that a market with holes ends
        the model's day, and symbols that miss ticks alone start again from their histories."""
        if self.live.mend():
            self._holding = None
            return False
        now = time.monotonic()
        if self._holding is None:
            self._holding = now
            log.warning("model: the stream dropped, no scores until its hole is repaired")
        if now - self._holding < self.patience:
            self.stream.wait_mark(self.stream.mark_ns + int(self.step * NS_PER_SECOND), self.step)
            return True
        cause = self.live.bars_refusal()
        if cause is not None:
            raise ModelRefused("stream_gap_unrepaired", cause)
        self._holding = None
        return False

    def score(self, minute: int) -> dict[str, Score]:
        held = self.held()
        # a bundle trained without held rows has no answer for them: `not_in_cohort`
        result = self.live.close(minute, wanted=held,
                                 held=held if self.exits.bundle.held_rows else ())
        out = {s: Score(s, minute, refused=r.cause) for s, r in result.refused.items()}
        p: dict[str, dict[str, float]] = {}
        if len(result.rows):
            p = _by_symbol(result.rows, self.entry.score(result.rows))
        for mine in (result.rows[result.rows.sym.isin(held)], result.later):
            if len(mine):
                for symbol, more in _by_symbol(mine, self.exits.score(mine)).items():
                    p[symbol] = p.get(symbol, {}) | more
        return out | {s: Score(s, minute, values) for s, values in p.items()}


def _by_symbol(rows: Any, heads: dict[str, Any]) -> dict[str, dict[str, float]]:
    return {str(s): {name: float(p[i]) for name, p in heads.items()}
            for i, s in enumerate(rows.sym)}


# --- building the day --------------------------------------------------------------------------


def earlier_days(cfg: Config, calendar: SessionCalendar,
                 today: datetime.date) -> Iterable[tuple[str, Any]]:
    """(day, bar frame) of the sessions the state needs, oldest first, one frame at a time."""
    days = massive.previous_sessions(calendar, today, features.TABLE_DEFAULTS["NDAYS"],
                                     cfg.massive.calendar_lookback_days)
    history = massive.History(cfg)
    for day in days:
        try:
            yield day, massive.read_day_file(history.fetch(day).read_bytes(), day)
        except ModelRefused as exc:
            if day != days[-1] or exc.cause != "history_file_missing":
                raise
            yield day, _recorded_day(cfg, calendar, day)


def _recorded_day(cfg: Config, calendar: SessionCalendar, day: str) -> Any:
    """The previous session from the bot's own record of its bars (module text)."""
    recorded = streamday.build(arrival.day_captures(cfg, day),
                               calendar.day(datetime.date.fromisoformat(day)),
                               cfg.massive.arrival_tail_seconds)
    if recorded.gaps or recorded.unreadable:
        cause = recorded.gaps[0][2] if recorded.gaps else "an unreadable message"
        raise ModelRefused("previous_day_gaps", f"{day}: {cause}")
    return recorded.rows[list(massive.FILE_COLUMNS)]


def build(cfg: Config, calendar: SessionCalendar, market_day: MarketDay, stream: RelayedStream,
          tape: Any, store: TickStore, held: Callable[[], frozenset[str]]) -> DayScores:
    """The day's `DayScores` (module text)."""
    entry, exits = load_configured(cfg), load_configured(cfg, EXIT_BUNDLE)
    entry_rules(entry.bundle)  # a version without its rules decides nothing: refused before the day
    exit_rules(exits.bundle, entry.bundle)
    policies = {b.bundle.session_policy for b in (entry, exits)}
    if len(policies) != 1:
        raise ModelRefused("session_policies_differ", ", ".join(sorted(policies)))
    context = full.live_context(market_day, *policies)
    reference = massive.Reference(cfg)
    types = reference.stock_tickers()
    today = market_day.ny_date
    first = today - datetime.timedelta(days=cfg.massive.calendar_lookback_days)
    splits = reference.splits(first.isoformat(), today.isoformat())
    state = features.history(earlier_days(cfg, calendar, today), splits, today.isoformat(), types)
    backfill = TickBackfill(cfg, store)
    live = LiveFeatures(cfg, context, state, types, StreamTape(tape, stream, types), store, stream,
                        backfill, None, _tick_dir(cfg), clock=lambda: stream.mark_ns,
                        histories=Histories(backfill.initial, backfill.since, store.seen,
                                            cfg.model.backfill_workers,
                                            float(cfg.model.backfill_look_seconds),
                                            clock=lambda: stream.mark_ns))
    return DayScores(cfg, live, stream, entry, exits, context.end_minute, held)


def _tick_dir(cfg: Config) -> Path:
    """The folder of the day's converted ticks, emptied: they serve one process only. A folder of
    its own inside the configured one, so a wrong name never empties another folder's files."""
    folder = cfg.root / cfg.run.data_dir / cfg.model.live_tick_dir / TICK_FOLDER
    if folder.exists():
        shutil.rmtree(folder)
    return folder


# --- the process -------------------------------------------------------------------------------


class _Held:
    """What the bot said it holds, read by the closes and written by the reader thread."""

    def __init__(self) -> None:
        self.symbols: frozenset[str] = frozenset()


def _step_back(cfg: Config) -> None:
    """Below the bot for the processor, and the first to go when the memory runs out."""
    os.nice(cfg.model.process_nice)
    try:
        OOM_FILE.write_text(OOM_FIRST, "ascii")
    except OSError as exc:  # not Linux, or not allowed: said, never fatal
        log.warning("model: the memory priority could not be set (%s)", type(exc).__name__)


def _failure(exc: Exception) -> tuple[str, str, str]:
    """What the bot is told of an exception that ends the day."""
    if isinstance(exc, ModelRefused):
        return FAILED, exc.cause, exc.detail
    if isinstance(exc, MemoryError):
        return FAILED, "out_of_memory", ""
    log.error("model: the process failed", exc_info=exc)
    return FAILED, "process_failed", type(exc).__name__


def main(messages: Connection, answers: Connection,
         build_day: Callable[..., DayScores] = build) -> None:
    """The process's body: `messages` is the pipe from the bot, `answers` the pipe to it. Ends
    when the day does, when it failed, or when the bot is gone, always through os._exit: nothing
    it holds keeps it alive."""
    from tickr.runtime.massive_bars import StreamBars

    signal.signal(signal.SIGINT, signal.SIG_IGN)
    lock = threading.Lock()

    def answer(message: tuple[Any, ...]) -> None:
        try:
            with lock:
                answers.send(message)
        except (EOFError, OSError):  # the bot is gone: nobody to answer
            os._exit(0)

    def read() -> None:
        try:
            while True:
                message = messages.recv()
                if message[0] == HELD:
                    held.symbols = frozenset(message[1])
                else:
                    stream.handle(message)
        except (EOFError, OSError):  # the bot stopped it or is gone
            os._exit(0)
        except Exception as exc:  # noqa: BLE001 - without its reader the day is over
            answer(_failure(exc))
            os._exit(0)

    held = _Held()
    try:
        cfg, day = messages.recv()
        _step_back(cfg)
        calendar = SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)
        tape = StreamBars(cfg, calendar, lambda _symbol: True)
        store = TickStore(day.isoformat())
        stream = RelayedStream(tape, store, lambda symbols: answer((FOLLOW, symbols)))
        threading.Thread(target=read, name="model-reader", daemon=True).start()
        scores = build_day(cfg, calendar, calendar.day(day), stream, tape, store,
                           lambda: held.symbols)
        scores.run(lambda *minute: answer((SCORES, *minute)))
        answer((DONE,))
    except Exception as exc:  # noqa: BLE001 - named to the bot, which goes on without scores
        answer(_failure(exc))
    finally:
        os._exit(0)


if __name__ == "__main__":
    main(Connection(int(sys.argv[1]), writable=False), Connection(int(sys.argv[2]), readable=False))
