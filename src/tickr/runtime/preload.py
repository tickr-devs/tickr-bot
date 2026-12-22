"""Pre-open history preload: the prior sessions of the screeners' symbols, before the open, and
the running series' bases built from them.

From `[market_data] history_preload_minutes_before_open` before the regular open until the open,
the bot loop (through `Evaluator.tick`) hands it each round of the three screeners the screener
recorder read (runtime.screeners, every `screener_record_seconds`, captured there), keeps the
symbols that pass the universe checks (exchange,
currency, security type: the same rules as discovery, no quote or liquidity check before the
open) and queues those not seen yet today, in screener order. A later loop pass starts ONE batch of
queued symbols (`HistoryReader.prior_sessions`, at most `[market_data] symbols_per_pass` symbols)
on its own thread, the way a discovery pass runs (`spawn`: a daemon thread; in place on a fake
clock), so the loop never waits on the history route; one batch is in flight at a time. The
history goes to the reader's memory and disk cache; for a strategy that keeps a running series
(`needs`), the thread also builds each found symbol's base (the series of its prior sessions),
which the evaluation takes (`take_base`) instead of reading and folding that history at the open.

Only reads: nothing here decides, places or asks anything. A finished batch that settled symbols
writes one `history-preload` journal row on the loop thread (counts, requests, symbols still
queued). Its `error` is the failed history read's or, when the read answered, the first base that
could not be built (the other symbols keep theirs); either one pauses the preload
`history_preload_retry_seconds` (a screener kind not read is the recorder's `screener-skipped`
capture event). Symbols refused by history for the whole day (the reader remembers the refusal)
are not retried this day; a symbol whose own read the source refused (BARS_REFUSED, not kept all
day) stays queued, is counted in the row's `retry`, and pauses the preload the same way; symbols
the open reached first are loaded by the evaluation. A batch that
finishes after the open writes no row, but its bases are still taken. An earlier day's bases are
dropped at the next day's first preload pass or the first base asked for a later day.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from tickr.calendar import MarketDay
from tickr.config import Config
from tickr.data.base import MarketData, ScreenerRow
from tickr.data.discovery import DiscoverySettings, merge, universe_cause
from tickr.data.history import HistoryCause, HistoryRead, HistoryReader
from tickr.engine.core import Engine
from tickr.strategy.series import SeriesNeeds, SymbolSeries

PRELOAD = "history-preload"


Spawn = Callable[[Callable[[], None]], Any]


def run_in_place(run: Callable[[], None]) -> None:
    run()


@dataclass(frozen=True)
class _Batch:
    day: date
    symbols: tuple[str, ...]
    read: HistoryRead | None  # None: the read raised (`failed`)
    failed: Exception | None = None


class HistoryPreload:
    def __init__(self, engine: Engine, config: Config, source: MarketData,
                 history: HistoryReader, *, needs: SeriesNeeds | None = None,
                 spawn: Spawn = run_in_place) -> None:
        self.engine = engine
        self.config = config
        self.source = source
        self.history = history
        self.settings = DiscoverySettings.from_config(config)
        self.needs = needs
        self._spawn = spawn
        self._day: date | None = None
        self._queue: list[str] = []
        self._seen: set[str] = set()
        self._paused_until: datetime | None = None
        self._lock = threading.Lock()  # what the batch thread hands over
        self._running = False
        self._done: _Batch | None = None
        self._bases: dict[str, SymbolSeries] = {}
        self._bases_day: date | None = None

    def _journal(self, body: dict[str, object]) -> None:
        with self.engine.store.transaction():
            self.engine.store.append(PRELOAD, body, run_id=self.engine.run_id)

    def in_window(self, day: MarketDay, now: datetime) -> bool:
        minutes = self.config.market_data.history_preload_minutes_before_open
        return day.regular_open - timedelta(minutes=minutes) <= now < day.regular_open

    def take_base(self, symbol: str, day: date) -> SymbolSeries | None:
        """The base the preload built for `symbol` on trading day `day`, once; None when none
        is held. Asking for a later day drops every base of an earlier one."""
        with self._lock:
            if self._bases_day != day:
                if self._bases_day is not None and self._bases_day < day:
                    self._bases, self._bases_day = {}, None
                return None
            return self._bases.pop(symbol, None)

    def tick(self, day: MarketDay, now: datetime, screened: list[ScreenerRow] | None) -> None:
        """Journal a finished batch; queue the symbols of a screener round (`screened`, None
        when the recorder read none this pass), else start at most one history batch; nothing
        outside the window."""
        if not self.in_window(day, now):
            return
        if self._day != day.ny_date:
            self._day, self._queue, self._seen = day.ny_date, [], set()
            self._paused_until = None
            with self._lock:  # the bases and a finished batch of an earlier day
                if self._bases_day is not None and self._bases_day < day.ny_date:
                    self._bases, self._bases_day = {}, None
                if self._done is not None and self._done.day != day.ny_date:
                    self._done = None
        self._collect(now)
        if screened is not None:
            self._screen(screened)
            return
        if self._paused_until is not None and now < self._paused_until:
            return
        md = self.config.market_data
        if not self._queue:
            return
        with self._lock:
            if self._running or self._done is not None:
                return
            self._running = True
        batch = tuple(self._queue[:md.symbols_per_pass])
        today = day.ny_date
        try:
            self._spawn(lambda: self._run(batch, today))
        except BaseException:  # the thread never started: the next pass may try again
            with self._lock:
                self._running = False
            raise
        self._collect(now)  # run in place: settled in this pass, as before the thread

    def _run(self, batch: tuple[str, ...], day: date) -> None:
        """On the batch thread: read, build the found symbols' bases, hand both over."""
        md = self.config.market_data
        bases: dict[str, SymbolSeries] = {}
        done = _Batch(day, batch, None)  # nothing settled unless the read answers
        try:
            read = self.history.prior_sessions(list(batch), day, md.history_sessions)
        except Exception as exc:  # noqa: BLE001 - journaled by the loop, the preload pauses
            done = _Batch(day, batch, None, exc)
        else:
            failed: Exception | None = None
            for symbol, history in read.found.items() if self.needs is not None else ():
                try:  # one symbol's failure costs no other symbol its base
                    prior = tuple(history.bars_of(d) for d in history.sessions)
                    bases[symbol] = SymbolSeries.of(symbol, history.bars, prior, self.needs)
                except Exception as exc:  # noqa: BLE001 - journaled with the batch's counts
                    failed = failed or exc
            done = _Batch(day, batch, read, failed)
        finally:
            with self._lock:
                if self._bases_day != day:
                    self._bases, self._bases_day = {}, day
                self._bases.update(bases)
                self._done, self._running = done, False

    def _collect(self, now: datetime) -> None:
        """On the loop thread: settle the finished batch's symbols and journal it."""
        with self._lock:
            done, self._done = self._done, None
        if done is None or done.day != self._day:
            return
        md = self.config.market_data
        read = done.read
        # A symbol whose own read the source refused (BARS_REFUSED) settles nothing: it stays
        # queued and the preload pauses, as for a failed read. Every other refusal settles the
        # symbol, CACHE included (a bad file is never fetched over: no retry would cure it).
        retry = set() if read is None else {s for s, r in read.refused.items()
                                            if r.cause is HistoryCause.BARS_REFUSED}
        lasting = set() if read is None else set(read.refused) - retry
        settled = set() if read is None else set(read.found) | lasting
        self._queue = [s for s in self._queue if s not in settled]
        error = (read.error if read is not None else None) or done.failed
        if settled or error is not None or retry:
            body: dict[str, object] = {
                "symbols": len(done.symbols),
                "loaded": 0 if read is None else len(set(read.found) & set(done.symbols)),
                "refused": len(lasting & set(done.symbols)),
                "requests": 0 if read is None else read.requests,
                "queued": len(self._queue)}
            if retry:
                body["retry"] = len(retry & set(done.symbols))
            if error is not None:
                body["error"] = type(error).__name__
            self._journal(body)
        if error is not None or retry:
            self._paused_until = now + timedelta(seconds=float(md.history_preload_retry_seconds))

    def _screen(self, rows: list[ScreenerRow]) -> None:
        instruments, _ = merge(rows)
        fresh = [i.symbol for i in instruments
                 if universe_cause(i, self.settings) is None and i.symbol not in self._seen]
        self._seen.update(fresh)
        self._queue.extend(fresh)
