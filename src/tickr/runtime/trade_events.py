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
(`detail-woken`).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable
from typing import Any, Protocol

from tickr.engine.trade_events_probe import order_ids

log = logging.getLogger(__name__)

EVENT = "event"
ENDED = "ended"


class TradeEventSource(Protocol):
    def connect(self, seconds: float) -> Iterable[dict[str, Any]]: ...

    def close(self) -> None: ...


class TradeEventWakes:
    """Runs the subscription on its own daemon thread between `start` and `stop`."""

    def __init__(self, source: Callable[[], TradeEventSource], wake: Callable[[str], None],
                 *, connect_seconds: float, reconnect_seconds: float) -> None:
        self._make_source = source
        self._wake = wake
        self._connect_seconds = connect_seconds
        self._reconnect_seconds = reconnect_seconds
        self._stopping = threading.Event()
        self._lock = threading.Lock()
        self._source: TradeEventSource | None = None
        self._thread: threading.Thread | None = None
        self.events = 0  # trade events received (control messages not counted)
        self.wakes = 0  # order ids passed to the engine
        self.ends = 0  # subscriptions ended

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

    def _run(self) -> None:
        try:
            source = self._make_source()
        except Exception as exc:  # noqa: BLE001 - polling goes on without events
            log.warning("trade events off: source not built (%s)", type(exc).__name__)
            return
        with self._lock:
            self._source = source
        if self._stopping.is_set():
            source.close()
        while not self._stopping.is_set():
            try:
                for record in source.connect(self._connect_seconds):
                    self._take(record)
            except Exception as exc:  # noqa: BLE001 - one bad subscription never ends the thread
                self.ends += 1
                log.warning("trade events: subscription failed (%s)", type(exc).__name__)
            self._stopping.wait(self._reconnect_seconds)

    def _take(self, record: dict[str, Any]) -> None:
        kind = record.get("kind")
        if kind == ENDED:
            self.ends += 1
            log.info("trade events: subscription ended (%s)", record.get("code"))
            return
        if kind != EVENT or record.get("event_name") is not None:
            return  # control messages (subscribed, ping, auth errors) wake nothing
        self.events += 1
        for cid in order_ids(str(record.get("payload") or ""),
                             str(record.get("content_type") or "")):
            self.wakes += 1
            self._wake(cid)
