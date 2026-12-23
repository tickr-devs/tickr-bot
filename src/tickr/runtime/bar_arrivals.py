"""When each minute bar reaches the bot, recorded by the running bot itself.

`BarArrivals` is a third sink beside the bot's own bars and the lists' totals in the stream's one
bars slot (`model.stream.GapBarSink`): every `AM` message with the wall-clock instant its batch was
received, and every connection drop. The account's data plan allows one stream connection, so
`tickr probe-feed-arrival` cannot run beside the bot; this records on the bot's own connection.
The file is in that probe's capture format (`tickr.model.arrival`), one per run and New York day
under `[massive] arrival_dir`, so `tickr report-feed-arrival` reads it as it reads the probe's.

A training row may only use a bar the live bot had in hand at the decision; this is the record
that says when that was. The model's process builds the previous session from it when that day's
published file is not there yet (`tickr.model.serve`), so a file says from when on it is whole: its
start record carries `live`, the acknowledgment of the bars on the connection that delivered the
first record (`live_since`). The day's first bar arrives a minute after the day opens; `live` tells
a bot that listened since the evening before from one that started late. No decision of the
running day depends on the file.

The stream's bar lane only appends to a list; a thread of its own writes the list to the file
and flushes it every `[massive] arrival_flush_seconds`, so a killed bot loses at most the bars of
that long. A failure (a full disk, a file that cannot be opened) is
handed to `on_error` once and ends the recording for the run: it never reaches the lane, the
bars, the lists or the loop. Every record carries the wall clock as both of the format's clocks,
because the shared stream gives its receipts and drops on the wall clock."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from tickr.calendar import NEW_YORK
from tickr.config import Config
from tickr.model import arrival

ARRIVALS_ERROR = "bar-arrivals-error"
# What a bar record keeps of the message: the keys the capture's readers use (the symbol, the bar's
# start, its prices and volume). The averages and accumulated volume are left out.
KEPT_KEYS = ("sym", "s", *arrival.PRICE_KEYS)
NS_PER_S = 10**9  # unit factor
Record = tuple[int, str, Mapping[str, Any]]  # wall ns, the record's kind, its fields


class BarArrivals:
    """See the module docstring. `start` begins the writer thread; `stop` writes what is left and
    ends the file. Without `start` nothing is written until `write` is called (the tests)."""

    def __init__(self, cfg: Config, on_error: Callable[[str, Exception], None],
                 clock: Callable[[], int] = time.time_ns) -> None:
        self.cfg = cfg
        self.clock = clock
        self._on_error = on_error
        # `SharedStream.bars_live_since` of the bot's stream, given once it is built; without it a
        # file claims nothing before its first record
        self.live_since: Callable[[int], int | None] = lambda _at_ns: None
        self._lock = threading.Lock()  # the waiting records
        self._file_lock = threading.Lock()  # the open file: the thread and `stop`
        self._waiting: list[Record] = []
        self._capture: arrival.Capture | None = None
        self._day: str | None = None
        self._done = threading.Event()
        self._thread: threading.Thread | None = None
        self.failed: Exception | None = None

    # --- the stream side (model.stream.GapBarSink) ------------------------------------------

    def _keep(self, at_ns: int, kind: str, fields: Mapping[str, Any]) -> None:
        if self.failed is None and not self._done.is_set():
            with self._lock:
                self._waiting.append((at_ns, kind, fields))

    def add(self, message: Mapping[str, Any], arrived: Any) -> None:
        self._keep(arrived, "bar", {"msg": {k: message[k] for k in KEPT_KEYS if k in message}})

    def down(self, down: Any, cause: str) -> None:
        """The drop's start, in the file of the day it began: its end (`gap`) may come in the
        next day's file, or never."""
        self._keep(down, "down", {"down": down, "cause": cause})

    def gap(self, down: Any, up: Any, cause: str) -> None:
        self._keep(up, "gap", {"down": down, "up": up, "cause": cause})

    def refusal(self, cutoff: Any) -> str | None:
        return None

    # --- the file ---------------------------------------------------------------------------

    @staticmethod
    def _new_york(at_ns: int) -> datetime:
        return datetime.fromtimestamp(at_ns / NS_PER_S, UTC).astimezone(NEW_YORK)

    def _open(self, at_ns: int) -> arrival.Capture:
        """The capture of the New York day of `at_ns`; a new day ends the file before it."""
        start = self._new_york(at_ns)
        day = start.date().isoformat()
        if self._capture is not None and day != self._day:
            self._end(at_ns, "day-end")
        if self._capture is None:
            self._capture = arrival.Capture(
                arrival.capture_folder(self.cfg, day) / f"arrival-{start:%H%M%S}-bot.jsonl.gz",
                float(self.cfg.massive.arrival_flush_seconds), self.clock, time.monotonic_ns)
            self._day = day
            self._capture.write("start", {"w": at_ns, "day": day, "provider": "massive",
                                          "stream": "bot", "live": self.live_since(at_ns)},
                                mono=at_ns)
        return self._capture

    def _end(self, at_ns: int, cause: str) -> None:
        if self._capture is not None:
            capture, self._capture = self._capture, None
            capture.write("stop", {"w": at_ns, "cause": cause}, mono=at_ns)
            capture.close()

    def write(self) -> None:
        """Write every waiting record, then end the file of a day that is over: nothing arrives
        in the night, and only the stop record says that the recorder ran past the last bar. One
        failure ends the recording, see the module."""
        with self._file_lock:
            with self._lock:
                records, self._waiting = self._waiting, []
            if self.failed is not None:
                return
            try:
                for at_ns, kind, fields in records:
                    self._open(at_ns).write(kind, {"w": at_ns, **fields}, mono=at_ns)
                now = self.clock()
                today = self._new_york(now).date().isoformat()
                if self._capture is not None and self._day != today:
                    self._end(now, "day-end")
                if records and self._capture is not None:
                    self._capture.flush()
            except Exception as exc:  # noqa: BLE001 - the recording fails alone (module text)
                self._fail(exc)

    def _fail(self, exc: Exception) -> None:
        self.failed = exc
        self._on_error(ARRIVALS_ERROR, exc)

    # --- the thread -------------------------------------------------------------------------

    def _run(self) -> None:
        while not self._done.wait(float(self.cfg.massive.arrival_flush_seconds)):
            self.write()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="bar-arrivals", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._done.set()
        if self._thread is not None:
            self._thread.join()
        self.write()
        with self._file_lock:
            if self.failed is None:
                try:
                    self._end(self.clock(), "end")
                except Exception as exc:  # noqa: BLE001 - as in `write`
                    self._fail(exc)
