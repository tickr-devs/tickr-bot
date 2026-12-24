"""Build past days' answers before anyone asks for them.

Picking a past day in Trades asks for its trades, flow, watching, symbols, movers, observers and
skipped signals. The first answer for a day parses its captured bars, its decision file and its
screener and discovery files (hundreds of megabytes on a busy day): a minute or more of CPU, which
looked like a day that would not open. Those files never change once the day is over, so the API
builds past days ahead, in a background thread, and keeps the answers and bars index on disk
(api/settled.py):

- the newest past day with captured bars at once, whatever the hour: the first time the API
  answers on a new New York date (its start, or the first request after midnight);
- then the other past days the disk keeps, newest first (the days without captured bars that were
  picked before come last) and one at a time, only while `quiet`
  says so (outside the bot's trading day and with disk to spare). After a release or a
  config change the kept answers are still served (api/settled.py), and the whole list is built
  again with the new code, in the night. A
  list cut short by the trading day goes on with the first request after it.

A day whose answers are already kept is skipped, and so is one that a build from the same inputs
could not keep whole (`ApiServer.past_day_done`). A day that is asked for before its turn is built
by its own request.

Display only: warming writes only the API's own cache of past days, never reads the broker, and
a failure only means the first request for that day builds it and answers with its own cause.
"""

from __future__ import annotations

import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from datetime import date

from tickr.api.causes import safe_cause

Days = Callable[[date], Sequence[date]]  # the past days to keep built as of a date, newest first
Done = Callable[[date, date], bool]  # whether building one past day (day, today) adds nothing
Warm = Callable[[date, date], None]  # builds and keeps one past day (day, today)


class PastDayWarmer:
    """One warming thread at a time, over one list of days per New York date. Thread safe;
    shared by both listeners."""

    def __init__(self, days: Days, done: Done, warm: Warm, quiet: Callable[[], bool],
                 errors: tuple[type[BaseException], ...]) -> None:
        self.days = days
        self.done = done
        self.warm = warm
        self.quiet = quiet  # whether days other than the newest may be built now
        self.errors = errors  # what a failed read of a day's files raises
        self.enabled = False  # set by make_server(warm=True); the tests' servers never warm
        self._lock = threading.Lock()
        self._for: date | None = None  # the New York date `_left` was listed on
        self._left: deque[date] | None = None  # the days not yet looked at; None = not listed
        self.thread: threading.Thread | None = None  # the last one started (tests join it)

    def on_request(self, today: date) -> None:
        """Called on each request: starts the thread when there is something it may build."""
        if not self.enabled:
            return
        with self._lock:
            if self.thread is not None and self.thread.is_alive():
                return
            if self._for != today:
                self._for, self._left = today, None
            elif not self._left or not self.quiet():
                return
            self.thread = threading.Thread(target=self._run, args=(today,), daemon=True,
                                           name="warm-past-days")
            self.thread.start()

    def _run(self, today: date) -> None:
        # Only the one live thread reads or writes `_left` between two `on_request` starts.
        try:
            newest = self._left is None
            if self._left is None:
                self._left = deque()  # a list that fails is not tried again this date
                self._left = deque(self.days(today))
            while self._left and (newest or self.quiet()):
                newest = False
                self._build(self._left.popleft(), today)
        except self.errors as exc:
            sys.stderr.write(f"api could not list the past days to build: {safe_cause(exc)}\n")

    def _build(self, day: date, today: date) -> None:
        """One day; a failure is logged and left to that day's own request."""
        try:
            if self.done(day, today):
                return
            started = time.monotonic()
            self.warm(day, today)
            seconds = time.monotonic() - started
            sys.stderr.write(f"api warmed past day {day.isoformat()} in {seconds:.1f} s\n")
        except self.errors as exc:
            # A refusal's own text (a child's exit code or signal), else the type name only.
            sys.stderr.write(f"api could not warm past day {day.isoformat()}: "
                             f"{safe_cause(exc)}\n")
