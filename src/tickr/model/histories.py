"""The day so far of the symbols the model takes up during the day, fetched beside the closes.

A symbol needs its trades and quotes from New York midnight before it can be scored, and the
hand-over from that history to the stream is proven only when the history reaches past the first
stream row of each kind (`tickr.model.ticks`, Coverage). So a history is asked for only once both
rows are there: an earlier one would have to be fetched again.

`Histories` runs `[model] backfill_workers` fetches at a time in threads of their own. What a
close needs now goes before what is only followed ahead. A close waits for the symbols of its
minute (`wait`, at most `[model] backfill_wait_seconds`) and then decides from the snapshot, as
always: nothing here says that a symbol is complete. A fetch is sent once; when it failed, or a
later drop left a hole, the next close asks for the symbol again (`ask`)."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from tickr.model.errors import ModelRefused
from tickr.model.ticks import Window

STEP_SECONDS = 0.05  # how often a waiting close looks for first stream rows

log = logging.getLogger(__name__)


class Histories:
    """See the module docstring. `fetch(symbol)`: its day so far into the store
    (`TickBackfill.initial`). `seen(symbol)`: whether a stream row of each kind arrived since its
    latest subscription (`TickStore.seen`). `clock`: the closes' clock (ns), which may run behind
    the wall clock the pages are stamped with: a history counts once it has passed the last."""

    def __init__(self, fetch: Callable[[str], Mapping[str, Window]], seen: Callable[[str], bool],
                 workers: int, clock: Callable[[], int] = time.time_ns) -> None:
        self.clock = clock
        self.fetch, self.seen, self.workers = fetch, seen, workers
        self.failed: dict[str, str] = {}  # symbol -> the cause its latest fetch failed with
        self._pool = ThreadPoolExecutor(workers, thread_name_prefix="model-history")
        self._cond = threading.Condition()
        self._asked: dict[str, bool] = {}  # not sent yet, in the order asked -> needed now
        self._running: set[str] = set()
        self._ended: dict[str, int] = {}  # symbol -> receipt ns of its latest fetch's last page

    def ask(self, symbols: Iterable[str], now: bool = False) -> None:
        """Fetch each symbol once its first stream rows are there; `now`: before the others."""
        with self._cond:
            for s in symbols:
                if s not in self._running:
                    self._asked[s] = now or self._asked.get(s, False)
        self.step()

    def step(self) -> None:
        """Send what can be sent: called again and again, for first rows come at any time."""
        send = []
        with self._cond:
            for s in sorted(self._asked, key=lambda s: not self._asked[s]):
                if len(self._running) >= self.workers:
                    break
                if self.seen(s):
                    del self._asked[s]
                    self._running.add(s)
                    send.append(s)
        for s in send:  # not under the lock: a fetch that is over already runs `_done` right here
            self._pool.submit(self.fetch, s).add_done_callback(
                lambda done, s=s: self._done(s, done))

    def _done(self, symbol: str, done: Future[Any]) -> None:
        exc = done.exception()
        cause = None
        if exc is not None:
            cause = exc.cause if isinstance(exc, ModelRefused) else type(exc).__name__
            log.warning("model: no history of %s: %s", symbol, cause)
        with self._cond:
            self._running.discard(symbol)
            if cause is None:
                self.failed.pop(symbol, None)
                self._ended[symbol] = max(w.recv_ns for w in done.result().values())
            else:
                self.failed[symbol] = cause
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
                self._cond.wait(min(left, STEP_SECONDS))
