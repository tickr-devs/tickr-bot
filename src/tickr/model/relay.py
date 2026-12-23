"""The bot's Massive stream carried to the model's process, one way, and never slowing the bot.

Massive gives a plan one stocks connection, the bot holds it (`tickr.model.stream.SharedStream`),
and the model must read every trade and quote of its symbols while the bot keeps only the latest
book. The model computes in a process of its own, so neither its memory nor its processor time is
the trading loop's. This module is what lies between the two:

- `FrameRelay`, in the bot, is the stream's tap: each frame goes on as the text Massive sent, with
  the bot's receipt time, first in first out, by a sender thread. The stream's own threads only
  append to its queue. When more than `[model] relay_max_waiting_bytes` waits (the other side
  reads slower than Massive sends), the pipe breaks or the stream itself ends, the relay fails
  for the run with one cause (`failed`), forgets what waits and detaches from the stream: the bot
  goes on without the model.
- Every `[model] relay_mark_seconds` a MARK follows the frames: everything the bot had received up
  to that receipt time has been sent before it. So "the model has all that had arrived by T" is a
  mark at or after T, never a guess from the clock.
- `RelayedStream`, in the model's process, applies the messages in their order to the bar tape and
  the tick store. It keeps `SharedStream`'s rules: a symbol is live once its trades and its quotes
  are both acknowledged, a drop opens a gap on the bars and on every live symbol, the new
  acknowledgment closes it, and a refusal is one cause. A row of a symbol that is not live is left
  out: the backfill covers the day up to the acknowledgment (`tickr.model.ticks.TickBackfill`).

The messages are tuples: ("frame", text, receipt ns), ("acked", parameter, ns, monotonic ns),
("dropped", ns, monotonic ns, cause), ("mark", ns).
"""

from __future__ import annotations

import collections
import json
import logging
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any

from tickr.config import Config
from tickr.model.errors import ModelRefused
from tickr.model.stream import (
    BARS,
    BARS_PARAM,
    NS_PER_S,
    GapBarSink,
    SharedStream,
    TickSink,
)
from tickr.model.ticks import CHANNELS, KINDS, MARKET, STREAM, stream_row

FEED_BEHIND = "feed_behind"  # why a relay failed: the other side reads too slowly
PIPE_CLOSED = "pipe_closed"  # why a relay failed: the other side is gone
SEND_FAILED = "send_failed"  # why a relay failed: a message could not be sent at all
FRAME, ACKED, DROPPED, MARK = "frame", "acked", "dropped", "mark"

log = logging.getLogger(__name__)


class FrameRelay:
    """The bot's side (module text). `send` puts one message on the pipe and may block. Attached
    to the stream by `start`, detached by `stop` or by its failure."""

    def __init__(self, cfg: Config, stream: SharedStream, send: Callable[[Any], None],
                 mono: Callable[[], int] = time.monotonic_ns) -> None:
        self.stream = stream
        self.send = send
        self.mono = mono
        self.max_bytes = cfg.model.relay_max_waiting_bytes
        self.mark_ns = int(cfg.model.relay_mark_seconds * NS_PER_S)
        self.failed: str | None = None
        self.max_waiting = 0  # the most bytes that ever waited
        self._items: collections.deque[tuple[Any, ...]] = collections.deque()
        self._waiting = 0  # bytes of the frames in `_items`
        self._stopped = False
        self._cond = threading.Condition()
        self._thread = threading.Thread(target=self._run, name="model-relay", daemon=True)

    def start(self) -> None:
        self.stream.set_tap(self)
        self._thread.start()

    def follow(self, symbols: Iterable[str]) -> None:
        self.stream.follow_tap(symbols)

    def tell(self, message: tuple[Any, ...]) -> None:
        """A message of the bot's own to the other side, in its place among the frames."""
        self._put(message)

    def stop(self, timeout_seconds: float) -> None:
        """Detach from the stream and end the sender; what still waits is not sent. The detach
        does not wait for a send that is blocked."""
        with self._cond:
            self._stopped = True
            self._cond.notify_all()
        self.stream.detach_tap(self)
        if self._thread.ident is not None:  # else it could not even be started
            self._thread.join(timeout_seconds)

    # --- the stream's side (StreamTap) ------------------------------------------------------

    def frame(self, raw: str, recv_ns: int) -> None:
        self._put((FRAME, raw, recv_ns), len(raw))

    def acked(self, param: str, at_ns: int, mono_ns: int) -> None:
        self._put((ACKED, param, at_ns, mono_ns))

    def dropped(self, down_ns: int, mono_ns: int, cause: str) -> None:
        self._put((DROPPED, down_ns, mono_ns, cause))

    def ended(self, cause: str) -> None:
        with self._cond:
            self._fail(cause)
            self._cond.notify_all()

    def _put(self, item: tuple[Any, ...], size: int = 0) -> None:
        with self._cond:
            if self._stopped or self.failed is not None:
                return
            self._waiting += size
            self.max_waiting = max(self.max_waiting, self._waiting)
            if self._waiting > self.max_bytes:
                self._fail(FEED_BEHIND)
            else:
                self._items.append(item)
            self._cond.notify_all()

    def _fail(self, cause: str) -> None:
        """Called with the condition held. The detach has a thread of its own: the caller may be
        the stream's, holding its lock, and the sender may be blocked in a send for good."""
        if self.failed is not None:
            return
        self.failed = cause
        log.error("model relay: %s, %d bytes waited at most (bound %d); the model's process gets "
                  "nothing more in this run", cause, self.max_waiting, self.max_bytes)
        threading.Thread(target=self.stream.detach_tap, args=(self,), name="model-relay-detach",
                         daemon=True).start()
        self._items.clear()
        self._waiting = 0

    # --- the sender -------------------------------------------------------------------------

    def _run(self) -> None:
        due = self.mono() + self.mark_ns
        try:
            while True:
                with self._cond:
                    self._cond.wait_for(
                        lambda: self._items or self._stopped or self.failed is not None,
                        max(0, due - self.mono()) / NS_PER_S)
                    if self._stopped or self.failed is not None:
                        return
                    item = self._items.popleft() if self._items else None
                    if item is not None and item[0] == FRAME:
                        self._waiting -= len(item[1])
                if item is not None:
                    self.send(item)
                if self.mono() >= due:
                    # queued behind the frames it speaks of: the router handed them before it
                    # counted them handled
                    until = self.stream.routed_until()
                    if until is not None:
                        self._put((MARK, until))
                    due = self.mono() + self.mark_ns
        except Exception as exc:  # noqa: BLE001 - whatever ends the sender ends the relay
            # OSError: the pipe is broken; ValueError: it is closed on this side
            broken = isinstance(exc, OSError | ValueError)
            log.error("model relay: a send failed (%s)", type(exc).__name__)
            with self._cond:
                self._fail(PIPE_CLOSED if broken else SEND_FAILED)


class RelayedStream:
    """The model's side (module text): the stream as `tickr.model.live.LiveFeatures` and its
    `StreamTape` ask it. One thread calls `handle`; the others read. `ask` sends a wish to follow
    symbols to the bot."""

    def __init__(self, bars: GapBarSink, ticks: TickSink,
                 ask: Callable[[list[str]], None]) -> None:
        self.bars = bars
        self.ticks = ticks
        self.ask = ask
        self.symbols: set[str] = set()  # asked for
        self.mark_ns = 0  # everything received up to here has been applied
        self.failed: ModelRefused | None = None
        self._live: set[str] = set()  # symbols whose trades and quotes are both acknowledged
        self._params: set[str] = set()  # acknowledged on the current connection
        self._open: dict[str, tuple[int, str]] = {}  # gap key -> (down, cause) until acknowledged
        self._bars: list[tuple[int, int | None]] = []  # (acknowledged, dropped) of the bars
        self._cond = threading.Condition()

    # --- applying the bot's messages --------------------------------------------------------

    def handle(self, message: tuple[Any, ...]) -> None:
        """Apply one message. One that cannot be read ends the stream for the run (`failed`)."""
        if self.failed is not None:
            return
        try:
            kind, *rest = message
            if kind == FRAME:
                self._frame(*rest)
            elif kind == ACKED:
                self._acked(*rest)
            elif kind == DROPPED:
                self._dropped(*rest)
            elif kind == MARK:
                with self._cond:
                    self.mark_ns = max(self.mark_ns, rest[0])
                    self._cond.notify_all()
            else:
                raise ModelRefused("relay_message_unknown", repr(kind))
        except ModelRefused as exc:
            self._fail(exc)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            self._fail(ModelRefused("stream_consumer_failed", type(exc).__name__))

    def _fail(self, exc: ModelRefused) -> None:
        with self._cond:
            self.failed = exc
            self._cond.notify_all()

    def _frame(self, raw: str, recv_ns: int) -> None:
        batch = json.loads(raw)
        rows: dict[str, list[dict[str, Any]]] = {kind: [] for kind in KINDS}
        kinds = {CHANNELS[kind]: kind for kind in KINDS}
        for message in batch if isinstance(batch, list) else [batch]:
            ev = message.get("ev")
            if ev == BARS:
                self.bars.add(message, recv_ns)
            elif ev in kinds and message.get("sym") in self._live:
                rows[kinds[ev]].append(stream_row(kinds[ev], message))
        for kind, got in rows.items():
            if got:
                self.ticks.add(kind, got, recv_ns, STREAM)

    def _acked(self, param: str, at_ns: int, mono_ns: int) -> None:
        if param == BARS_PARAM:
            if BARS_PARAM in self._open:
                down, cause = self._open.pop(BARS_PARAM)
                self.bars.gap(down, at_ns, cause)
            with self._cond:
                self._bars.append((at_ns, None))
            return
        self._params.add(param)
        key = param.split(".", 1)[1]
        if key in self._live or not all(f"{CHANNELS[k]}.{key}" in self._params for k in KINDS):
            return
        self._live.add(key)
        self.ticks.subscribe([key], at_ns)
        if self._open.pop(key, None) is not None:
            self.ticks.up(at_ns, mono_ns, [key])

    def _dropped(self, down_ns: int, mono_ns: int, cause: str) -> None:
        with self._cond:
            if self._bars and self._bars[-1][1] is None:
                self._bars[-1] = (self._bars[-1][0], down_ns)
        if BARS_PARAM not in self._open:
            self.bars.down(down_ns, cause)
        gone = sorted(self._live)
        self.ticks.down(gone, down_ns, cause, mono_ns)
        for key in [BARS_PARAM, *gone]:
            self._open.setdefault(key, (down_ns, cause))
        self._live.clear()
        self._params.clear()

    # --- the feature code's side ------------------------------------------------------------

    def add(self, symbol: str) -> bool:
        """Ask for `symbol`'s trades and quotes; True when it is new."""
        if not isinstance(symbol, str) or not symbol or symbol == MARKET or "," in symbol:
            raise ModelRefused("tick_symbol", repr(symbol))
        if symbol in self.symbols:
            return False
        self.symbols.add(symbol)
        self.ask([symbol])
        return True

    def wait_mark(self, at_ns: int, timeout_seconds: float | None = None) -> bool:
        """Wait until everything received up to `at_ns` is applied; False when the stream failed
        or `timeout_seconds` (None: no bound) passed first."""
        with self._cond:
            self._cond.wait_for(lambda: self.failed is not None or self.mark_ns >= at_ns,
                                timeout_seconds)
            return self.failed is None and self.mark_ns >= at_ns

    def bars_live_since(self, cutoff_ns: int) -> int | None:
        """As `SharedStream.bars_live_since`: when the bars delivered at `cutoff_ns` were
        acknowledged, None when none are."""
        with self._cond:
            live = [up for up, down in self._bars
                    if up <= cutoff_ns and (down is None or down > cutoff_ns)]
        return max(live) if live else None

    def bars_refusal(self, cutoff_ns: int) -> str | None:
        """Why the bars received by `cutoff_ns` cannot be decided on (one cause), or None."""
        if self.failed is not None:
            return "stream_consumer_failed"
        if self.mark_ns < cutoff_ns:
            return "stream_backlog"
        cause = self.bars.refusal(cutoff_ns)
        if cause is not None:
            return cause
        return None if self.bars_live_since(cutoff_ns) is not None else "stream_not_acknowledged"
