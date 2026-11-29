"""Delivering revoke events to the trading API (its POST /internal/revoke, api/revoke.py there).

A security change raises the account's security version and queues an outbox row in the same
transaction (store.Ceremony.advance). This sender posts each unacknowledged row, oldest first,
with the bearer token in `[revoke] token_variable`, and marks it delivered on 204 only. A failure
is retried with a doubling wait up to `[revoke] max_retry_seconds`; every retry carries the same
event id and version, and the trading API applies them idempotently. While a row of an account is
unacknowledged, no grant is signed for that account (server._grant). At start, each account's
newest event is sent again, so a trading API restored from an older backup gets its floor back.
Only the event id, account and outcome type reach the log; never the token.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from http import HTTPStatus

from tickr.auth.config import RevokeConfig
from tickr.auth.store import Store

Event = tuple[str, str, int, str]  # (event id, account, version, cause)


class RevokeTokenError(Exception):
    """The token variable is not set; names the variable only."""


def token_from_environment(rules: RevokeConfig) -> str:
    value = os.environ.get(rules.token_variable)
    if not value:
        raise RevokeTokenError(f"{rules.token_variable} is not set")
    return value.strip()


# Loopback only: no proxy from the environment may see the token.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post(rules: RevokeConfig, token: str, event: Event) -> bool:
    """Deliver one event; True only for 204."""
    event_id, account, version, cause = event
    body = json.dumps({"event_id": event_id, "account": account, "security_version": version,
                       "cause": cause}).encode("ascii")
    request = urllib.request.Request(rules.url, data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with _OPENER.open(request, timeout=rules.timeout_seconds) as answer:
            return answer.status == HTTPStatus.NO_CONTENT
    except (urllib.error.URLError, OSError, ValueError) as exc:
        sys.stderr.write(f"auth revoke: event {event_id} not delivered ({type(exc).__name__})\n")
        return False


class Revoker:
    """One background sender. `wake()` after queuing an event delivers it without waiting."""

    def __init__(self, rules: RevokeConfig, store: Store, token: str,
                 send: Callable[[RevokeConfig, str, Event], bool] = post) -> None:
        self.rules = rules
        self.store = store
        self.token = token
        self.send = send
        self._wake = threading.Event()
        self._stop = threading.Event()

    def resend_newest(self) -> None:
        """Send each account's newest event again (at start)."""
        for event in self.store.read().newest_events():
            self.send(self.rules, self.token, event)

    def deliver_due(self) -> bool:
        """Try every unacknowledged event once, oldest first; True when none is left."""
        left = False
        for event in self.store.read().undelivered():
            if self.send(self.rules, self.token, event):
                with self.store.ceremony() as work:
                    work.delivered(event[0], datetime.now(UTC))
            else:
                left = True
        return not left

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def run(self) -> None:
        self.resend_newest()
        wait = self.rules.retry_seconds
        while not self._stop.is_set():
            done = self.deliver_due()
            wait = self.rules.retry_seconds if done else min(wait * 2,
                                                              self.rules.max_retry_seconds)
            # Events queued by another process (the commands) are picked up within the
            # longest wait; the server wakes it at once after a change it made.
            self._wake.wait(self.rules.max_retry_seconds if done else wait)
            self._wake.clear()

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run, name="auth-revoker", daemon=True)
        thread.start()
        return thread
