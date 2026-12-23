"""The day so far of the symbols the model takes up during the day, fetched beside the closes.

A symbol needs its trades and quotes from New York midnight before it can be scored, and the
hand-over from that history to the stream is proven only when the history reaches past the first
stream row of each kind (`tickr.model.ticks`, Coverage). So a history is asked for only once both
rows are there: an earlier one would have to be fetched again. After a drop of the stream the
same holds for the part a followed symbol missed, which is asked for with its `starts`.

`Histories` runs `[model] backfill_workers` fetches at a time in threads of their own. What the
latest close needs (`need`) goes before what is only followed ahead. A close waits for the symbols
of its minute (`wait`, at most `[model] backfill_wait_seconds`) and then decides from the snapshot,
as always: nothing here says that a symbol is complete. A fetch is sent once; when it failed, the
next close asks for the symbol again (`ask`), but not while the snapshot it judges by could not
hold the fetch yet (`unread`): rows fetched a second time could come after their minutes were
converted."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from tickr.model.errors import ModelRefused
from tickr.model.ticks import Window

log = logging.getLogger(__name__)


class Histories:
    """See the module docstring. `fetch(symbol)`: its day so far into the store
    (`TickBackfill.initial`); `part(symbol, starts)`: from `starts[kind]` on (`since`).
    `seen(symbol)`: whether a stream row of each kind arrived since its latest subscription
    (`TickStore.seen`). `look_seconds`: how often a waiting close looks for first stream rows.
    `clock`: the closes' clock (ns), which may run behind the wall clock the pages are stamped
    with: a history counts once it has passed the last."""

    def __init__(self, fetch: Callable[[str], Mapping[str, Window]],
                 part: Callable[[str, Mapping[str, int]], Mapping[str, Window]],
                 seen: Callable[[str], bool], workers: int, look_seconds: float,
                 clock: Callable[[], int] = time.time_ns) -> None:
        self.clock = clock
        self.fetch, self.part, self.seen, self.workers = fetch, part, seen, workers
        self.look_seconds = look_seconds
        self.need: frozenset[str] = frozenset()  # the symbols of the latest close's rows
        self.failed: dict[str, str] = {}  # symbol -> the cause its latest fetch failed with
        self._pool = ThreadPoolExecutor(workers, thread_name_prefix="model-history")
        self._cond = threading.Condition()
        self._asked: dict[str, None] = {}  # not sent yet, in the order asked
        self._starts: dict[str, Mapping[str, int]] = {}  # of those: only this part of the day
        self._running: set[str] = set()
        # symbol -> receipt ns of its latest fetch's last page; none when that fetch failed
        self._ended: dict[str, int] = {}

    def ask(self, symbols: Iterable[str]) -> None:
        """Fetch each symbol once its first stream rows are there."""
        with self._cond:
            for s in symbols:
                if s not in self._running:
                    self._asked[s] = None
                    self._starts.pop(s, None)
        self.step()

    def ask_part(self, symbol: str, starts: Mapping[str, int]) -> None:
        """Fetch only what `symbol` missed, before the others; nothing while it is asked for."""
        with self._cond:
            if symbol not in self._running and symbol not in self._asked:
                self._asked[symbol] = None
                self._starts[symbol] = starts
        self.step()

    def drop(self, symbols: Iterable[str]) -> None:
        """Ask no longer for symbols that need no history any more."""
        with self._cond:
            for s in symbols:
                self._asked.pop(s, None)
                self._starts.pop(s, None)

    def ended(self) -> dict[str, int]:
        """The fetches that are in the store: take it BEFORE a snapshot, for `unread`."""
        with self._cond:
            return dict(self._ended)

    def unread(self, symbol: str, ended: Mapping[str, int], cutoff_ns: int) -> bool:
        """Whether a fetch of `symbol` runs or succeeded that a snapshot of `cutoff_ns`, taken
        after `ended`, may not hold: a later one does."""
        with self._cond:
            last = self._ended.get(symbol)
            return symbol in self._running or (
                last is not None and (last > cutoff_ns or ended.get(symbol) != last))

    def step(self) -> None:
        """Send what can be sent: called again and again, for first rows come at any time."""
        send = []
        with self._cond:
            for s in sorted(self._asked,
                            key=lambda s: s not in self.need and s not in self._starts):
                if len(self._running) >= self.workers:
                    break
                if self.seen(s):
                    del self._asked[s]
                    self._running.add(s)
                    send.append((s, self._starts.pop(s, None)))
        for s, starts in send:  # not under the lock: one already over runs `_done` right here
            sent = (self._pool.submit(self.fetch, s) if starts is None
                    else self._pool.submit(self.part, s, starts))
            sent.add_done_callback(lambda done, s=s: self._done(s, done))

    def _done(self, symbol: str, done: Future[Any]) -> None:
        exc = done.exception()
        cause = None
        if exc is not None:
            cause = exc.cause if isinstance(exc, ModelRefused) else type(exc).__name__
        else:
            cause = next((w.cause for w in done.result().values() if w.cause is not None), None)
        if cause is not None:
            log.warning("model: no history of %s: %s", symbol, cause)
        with self._cond:
            self._running.discard(symbol)
            if cause is None:
                self.failed.pop(symbol, None)
                self._ended[symbol] = max(w.recv_ns for w in done.result().values())
            else:
                self.failed[symbol] = cause
                self._ended.pop(symbol, None)
            self._cond.notify_all()
        self.step()

    def wait(self, symbols: Iterable[str], fresh: Iterable[str], seconds: float) -> None:
        """Until nothing of `symbols` is being fetched or could be, at most `seconds`. A symbol
        without its first rows is waited for only when it is of `fresh` (subscribed just now)."""
        symbols, fresh = set(symbols), set(fresh)
        end = time.monotonic() + seconds

        def open_ones() -> bool:
            now = self.clock()
            return any(s in self._running or self._ended.get(s, 0) > now
                       or (s in self._asked and (s in fresh or self.seen(s)))
                       for s in symbols)

        while True:
            self.step()
            with self._cond:
                left = end - time.monotonic()
                if left <= 0 or not open_ones():
                    return
                self._cond.wait(min(left, self.look_seconds))
