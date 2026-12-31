"""Delivering revoke events to the trading API (its POST /internal/revoke, api/revoke.py there).

A security change raises the account's security version and queues an outbox row in the same
transaction (store.Ceremony.advance). This sender posts each unacknowledged row, oldest first,
with the bearer token in `[revoke] token_variable`, and marks it delivered on 204 only. A failure
is retried with a doubling wait up to `[revoke] max_retry_seconds`; every retry carries the same
event id and version, and the trading API applies them idempotently. While a row of an account is
unacknowledged, no grant is signed for that account (server._grant). At start, each account's
newest event is sent again until it is acknowledged, so a trading API restored from an older
backup gets its floor back.

Anything but 204 keeps the event: the sender fails closed, so the account gets no grant until
the trading API has applied it. Each event carries the store's generation and the revision
of its change, both fixed when it was queued, so a retry or a start-time resend says exactly
what the first send said. A redirect is refused (the token never leaves the configured
url). An answer that cannot succeed without an operator fix (400, 401, 403, 404, 409, 411, 413:
a wrong token, an account the trading API does not list, a body it refuses) is retried like any
other, and stderr says so once per event and outcome, as does a delivery after failures. No
error, from the network or the store, ends the sender's thread. Only the event id, the outcome
and an exception type reach the log; never the token.

Only the accounts of the bot on this server are posted (`posted`). A bot on another server
fetches its own events (server._bot_events), so this service needs no way out to it and waits for
its acknowledgment the same way. An account with no bot has no sign-in anywhere to end: its event
is marked delivered unsent; should it get a bot later, that bot asks for the newest event of each
of its accounts when it starts.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Collection
from datetime import UTC, datetime
from http import HTTPStatus

from tickr.auth.config import RevokeConfig
from tickr.auth.store import Event, Store


class RevokeTokenError(Exception):
    """The token variable is not set; names the variable only."""


def token_from_environment(rules: RevokeConfig) -> str:
    value = os.environ.get(rules.token_variable)
    if not value:
        raise RevokeTokenError(f"{rules.token_variable} is not set")
    return value.strip()


DELIVERED = "delivered"
# Answers that a retry cannot turn into 204 until an operator fixes the cause.
NEEDS_A_FIX = frozenset({HTTPStatus.BAD_REQUEST, HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN,
                         HTTPStatus.NOT_FOUND, HTTPStatus.CONFLICT, HTTPStatus.LENGTH_REQUIRED,
                         HTTPStatus.REQUEST_ENTITY_TOO_LARGE})


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect is a failed delivery: the token goes to the configured url only."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        raise urllib.error.URLError("redirect refused")


# Loopback only: no proxy from the environment may see the token, and no redirect is followed.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirects)


def as_sent(event: Event) -> dict[str, str | int]:
    """One event as the trading API reads it: the account's new security version, and the store
    generation and revision of the change, which the trading API's reconciliation holds the
    account to."""
    return {"event_id": event.event_id, "account": event.account,
            "security_version": event.version, "cause": event.cause,
            "generation": event.generation, "revision": event.revision}


def body(event: Event) -> bytes:
    """The request body of one posted event."""
    return json.dumps(as_sent(event), sort_keys=True, separators=(",", ":")).encode("ascii")


def post(rules: RevokeConfig, token: str, event: Event) -> str:
    """Deliver one event: DELIVERED for 204 only, else the outcome to report."""
    return send(rules.url, body(event), token, rules.timeout_seconds)


def send(url: str, data: bytes, token: str, timeout_seconds: float) -> str:
    """One authenticated post to the trading API's loopback listener, and its outcome."""
    request = urllib.request.Request(url, data=data, method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with _OPENER.open(request, timeout=timeout_seconds) as answer:
            status = answer.status
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code in NEEDS_A_FIX:
            return f"HTTP {exc.code}, retrying cannot help until the cause is fixed"
        return f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
        return type(exc).__name__
    return DELIVERED if status == HTTPStatus.NO_CONTENT else f"HTTP {status}"


class Revoker:
    """One background sender. `wake()` after queuing an event delivers it without waiting."""

    def __init__(self, rules: RevokeConfig, store: Store, token: str,
                 posted: Collection[str], with_bot: Collection[str],
                 send: Callable[[RevokeConfig, str, Event], str] = post) -> None:
        self.rules = rules
        self.store = store
        self.token = token
        self.posted = posted  # accounts of the bot at `rules.url`
        self.with_bot = with_bot  # accounts of any bot
        self.send = send
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._resend: list[Event] | None = None  # newest events still to resend after start
        self._reported: dict[str, str] = {}  # event id -> the failed outcome last written

    def _deliver(self, event: Event) -> bool:
        outcome = self.send(self.rules, self.token, event)
        event_id = event.event_id
        if outcome == DELIVERED:
            if self._reported.pop(event_id, None) is not None:
                sys.stderr.write(f"auth revoke: event {event_id} delivered after failures\n")
            return True
        if self._reported.get(event_id) != outcome:
            self._reported[event_id] = outcome
            sys.stderr.write(f"auth revoke: event {event_id} not delivered ({outcome}); "
                             "no grant for its account until it is\n")
        return False

    def resend_newest(self) -> bool:
        """Send each account's newest event again (from start, until each got 204); True
        when all have."""
        if self._resend is None:
            self._resend = [event for event in self.store.read().newest_events()
                            if event.account in self.posted]
        self._resend = [event for event in self._resend if not self._deliver(event)]
        return not self._resend

    def deliver_due(self) -> bool:
        """Try every unacknowledged event posted here once, oldest first; True when none is
        left."""
        left = False
        for event in self.store.read().undelivered():
            if event.account in self.with_bot and event.account not in self.posted:
                continue  # its bot fetches it
            if event.account not in self.with_bot or self._deliver(event):
                with self.store.ceremony() as work:
                    work.delivered(event.event_id, datetime.now(UTC))
            else:
                left = True
        return not left

    def deliver_once(self) -> bool:
        """One round: the start-time resend, then the outbox. Any error is a failed round
        (written once as its type), never the end of the thread."""
        try:
            resent = self.resend_newest()
            return self.deliver_due() and resent
        except Exception as exc:  # noqa: BLE001 - the sender must outlive any one failure
            sys.stderr.write(f"auth revoke: round failed ({type(exc).__name__})\n")
            return False

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def run(self) -> None:
        wait = self.rules.retry_seconds
        while not self._stop.is_set():
            done = self.deliver_once()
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
