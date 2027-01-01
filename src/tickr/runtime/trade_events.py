"""The account's gRPC trade events as wake-ups for Detail reads (`[orders] trade_event_wakes`).

Probe M3 (docs/webull-facts.md, M3 trade events) measured each order event arriving 1 to 7 s
before the bot's polling saw the change. This thread holds one subscription
(`broker.webull.SdkTradeEventsSource`), and for every event it passes each `client_order_id`
the payload names to `Engine.wake_detail`, which moves that order's Detail read ahead of its
turn on the next pass. An event is a hint only: nothing is ever sent because of one, nothing is
recorded from one, and the Detail read stays the truth. A missed, late or repeated event only
leaves the order to its normal poll.

A subscription is held for `[orders] event_wake_connect_seconds` (its gRPC deadline) and,
after it ends for any cause, opened again `[orders] event_wake_reconnect_seconds` later. A
source that cannot be built (missing credential or SDK) ends the thread; polling goes on alone.
The thread never touches the store: the engine journals the reads the events moved
(`detail-woken`), and the bot's loop journals what the thread reports (`take_reports`) as
`trade-events` rows:

- `state`: `accepted` (Webull confirmed the subscription, or sent an event), `refused` (it
  answered with an error message, or the subscription ended unconfirmed) or `off` (no source);
- `cause`: of a refusal, the message's name (`AuthError`, ...), else the code it ended with;
- `accepted_at`: the last confirmation; `ended`: the code the last subscription ended with;
- `ends`, `events`: subscriptions ended and events received since the start.

Each combination of state, cause and last end is written at its first answer, and again at the
first one `event_wake_connect_seconds` or more after its last row. So a steady subscription
gives a row each time it is reopened, and one that fails or changes every few seconds gives a
few rows an hour; there the newest row can be up to that much behind the latest answer. Each
`refused` row is a log warning too.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any, Protocol

from tickr.engine.trade_events_probe import order_ids

log = logging.getLogger(__name__)

EVENT = "event"
ENDED = "ended"
# The names of Webull's control messages (`trade_event_record`) that are no refusal.
SUBSCRIBED = "SubscribeSuccess"
PING = "Ping"

TRADE_EVENTS = "trade-events"  # journal kind
ACCEPTED = "accepted"
REFUSED = "refused"
OFF = "off"
NO_ANSWER = "no answer"  # cause of a subscription that ended unconfirmed and without a code


class TradeEventSource(Protocol):
    def connect(self, seconds: float) -> Iterable[dict[str, Any]]: ...

    def close(self) -> None: ...


class TradeEventWakes:
    """Runs the subscription on its own daemon thread between `start` and `stop`."""

    def __init__(self, source: Callable[[], TradeEventSource], wake: Callable[[str], None],
                 *, connect_seconds: float, reconnect_seconds: float,
                 now: Callable[[], datetime]) -> None:
        self._make_source = source
        self._wake = wake
        self._connect_seconds = connect_seconds
        self._reconnect_seconds = reconnect_seconds
        self._now = now
        self._stopping = threading.Event()
        self._lock = threading.Lock()
        self._source: TradeEventSource | None = None
        self._thread: threading.Thread | None = None
        self.events = 0  # trade events received (control messages not counted)
        self.wakes = 0  # order ids passed to the engine
        self.ends = 0  # subscriptions ended
        self._answer: str | None = None  # ACCEPTED or REFUSED, by the current subscription
        self._accepted_at: datetime | None = None
        self._ended: str | None = None  # the code the last subscription ended with
        # When each (state, cause, last end) was last reported.
        self._reported: dict[tuple[str, str | None, str | None], datetime] = {}
        self._reports: list[dict[str, Any]] = []  # not taken by the loop yet

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="trade-events", daemon=True)
        self._thread.start()

    def stop(self, timeout: float) -> None:
        self._stopping.set()
        with self._lock:
            source = self._source
        if source is not None:
            try:
                source.close()
            except Exception as exc:  # noqa: BLE001 - stopping must not fail the shutdown
                log.warning("trade events: close failed (%s)", type(exc).__name__)
        if self._thread is not None:
            self._thread.join(timeout)

    def take_reports(self) -> list[dict[str, Any]]:
        """The `trade-events` rows since the last call, for the bot's loop to journal."""
        with self._lock:
            reports, self._reports = self._reports, []
        return reports

    def _report(self, state: str, cause: str | None) -> None:
        at = self._now()
        told = (state, cause, self._ended)
        before = self._reported.get(told)
        if before is not None and (at - before).total_seconds() < self._connect_seconds:
            return
        self._reported[told] = at
        if state == REFUSED:
            log.warning("trade events: subscription refused (%s)", cause)
        accepted = self._accepted_at
        with self._lock:
            self._reports.append({
                "state": state, "cause": cause, "at": at.isoformat(),
                "accepted_at": None if accepted is None else accepted.isoformat(),
                "ended": self._ended, "ends": self.ends, "events": self.events})

    def _end(self, code: str | None) -> None:
        """The subscription ended. An end `stop` asked for is not Webull's answer."""
        if self._stopping.is_set():
            return
        self.ends += 1
        self._ended = code
        if self._answer is None:
            self._report(REFUSED, code or NO_ANSWER)

    def _run(self) -> None:
        try:
            source = self._make_source()
        except Exception as exc:  # noqa: BLE001 - polling goes on without events
            log.warning("trade events off: source not built (%s)", type(exc).__name__)
            self._report(OFF, type(exc).__name__)
            return
        with self._lock:
            self._source = source
        if self._stopping.is_set():
            source.close()
        while not self._stopping.is_set():
            self._answer = None
            try:
                for record in source.connect(self._connect_seconds):
                    self._take(record)
            except Exception as exc:  # noqa: BLE001 - one bad subscription never ends the thread
                log.warning("trade events: subscription failed (%s)", type(exc).__name__)
                self._end(type(exc).__name__)
            self._stopping.wait(self._reconnect_seconds)

    def _take(self, record: dict[str, Any]) -> None:
        kind = record.get("kind")
        if kind == ENDED:
            self._end(record.get("code"))
            return
        if kind != EVENT:
            return
        name = record.get("event_name")
        if name == PING:
            return
        if name not in (None, SUBSCRIBED):
            self._answer = REFUSED
            self._report(REFUSED, name)
            return
        if name is None:
            self.events += 1
        if name == SUBSCRIBED or self._answer != ACCEPTED:
            self._answer = ACCEPTED
            self._accepted_at = self._now()
            self._report(ACCEPTED, None)
        if name is not None:
            return  # control messages wake nothing
        for cid in order_ids(str(record.get("payload") or ""),
                             str(record.get("content_type") or "")):
            self.wakes += 1
            self._wake(cid)
