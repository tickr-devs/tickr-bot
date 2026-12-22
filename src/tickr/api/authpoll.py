"""Keeps the API's checkpoint of tickr-auth's authority current: every `[api]
auth_sync_poll_seconds` one snapshot is fetched over tickr-auth's socket (api/authsocket.py) and
applied (`authsync.Reconciler.snapshot`). Only a snapshot applied and written renews freshness, so
when tickr-auth is gone, slow or refused, the checkpoint simply ages until every account is
refused (`snapshot_stale`); nothing here decides for an account. Runs only while `[api]
auth_sync_enabled` is true.

stderr gets one line when the outcome changes (applied, or one cause), never a snapshot's
content. No error ends the poller's thread.

After every poll, whether or not it raised, the standing as a whole (`Reconciler.condition`) is
compared with the last one alerted, and each change is alerted once (`auth-authority`, through
`alert`): not set up, unreadable, distrusted (one cause for every account: another generation or
a conflict), stale, accounts blocked (by cause and count, never a name), or reconciled again.
Each text ends with the time of the change, so the alerter's repeat filter never drops a change
that returns to an earlier standing. A change counts as alerted only once `alert` returned; one
that raised is logged and tried again at the next poll. The first poll of a process alerts
whatever it finds that is not ready, so a restart repeats a standing refusal once.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from tickr.api import authsocket, authsync, contract

MALFORMED = authsync.MALFORMED  # the text was fetched from tickr-auth but is out of shape
APPLIED = "applied"  # the outcome logged when a snapshot is applied


@dataclass(frozen=True)
class SyncSettings:
    """`[api] auth_sync_*`: the checkpoint file, how fresh it must be, where snapshots come
    from and how often they are fetched, and what the explicit enrollment asks
    (api/authprovision.py `enroll`; never the poller)."""
    checkpoint: Path
    freshness: authsync.Freshness
    source: authsocket.Source
    poll_seconds: int
    enroll: authsocket.Source | None = None  # the enrollment socket, same peer and bounds
    deployment: str = authsocket.NO_DEPLOYMENT  # this deployment's id, "none" until installed
    recipient: str = authsocket.RECIPIENT  # the logical recipient this API enrolls as


class Poller:
    """One background thread fetching and applying snapshots until stopped."""

    def __init__(self, reconciler: authsync.Reconciler, rules: SyncSettings,
                 log: Callable[[str], None] = sys.stderr.write,
                 fetch: Callable[[authsocket.Source], str] = authsocket.fetch,
                 alert: Callable[[str], None] | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self.reconciler = reconciler
        self.rules = rules
        self._log = log
        self._fetch = fetch
        self._alert = alert
        self._now = now
        self._stop = threading.Event()
        self._last: str | None = None  # the outcome last logged
        self._standing: authsync.Condition | None = None  # the condition last alerted

    def poll_once(self) -> str | None:
        """Fetch and apply one snapshot; None when applied, else why it was not."""
        try:
            cause = self.reconciler.snapshot(self._fetch(self.rules.source))
        except authsocket.FetchError as exc:
            cause = exc.cause
        except authsync.SnapshotError:
            cause = MALFORMED
        outcome = cause or APPLIED
        if outcome != self._last:
            self._last = outcome
            self._log("auth sync: snapshots applied\n" if cause is None
                      else f"auth sync: snapshot not applied ({cause})\n")
        return cause

    def check_standing(self) -> str | None:
        """Alert the condition once when it changed; the text alerted, or None. An alert that
        raises leaves the change unalerted (logged), so the next call tries again."""
        now = self.reconciler.condition()
        if now == self._standing:
            return None
        previous = self._standing
        if previous is None and now == authsync.Condition(authsync.READY):
            self._standing = now
            return None  # a process that starts ready has nothing to report
        text = f"{standing_text(now, previous)} (since {contract.format_time(self._now())})"
        if self._alert is not None:
            try:
                self._alert(text)
            except Exception as exc:  # noqa: BLE001 - kept unalerted, tried at the next poll
                self._log(f"auth sync: alert failed ({type(exc).__name__})\n")
                return None
        self._standing = now
        self._log(f"auth sync: {text}\n")
        return text

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:  # noqa: BLE001 - the poller outlives any one failure
                # An outcome like the others: logged once until something else happens.
                outcome = f"failed:{type(exc).__name__}"
                if outcome != self._last:
                    self._last = outcome
                    self._log(f"auth sync: poll failed ({type(exc).__name__})\n")
            try:
                self.check_standing()  # after a poll that raised too: that is when it ages
            except Exception as exc:  # noqa: BLE001 - the poller outlives any one failure
                self._log(f"auth sync: standing unreadable ({type(exc).__name__})\n")
            self._stop.wait(self.rules.poll_seconds)

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run, name="auth-sync-poll", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()


RECONCILED = "tickr.bot sign-ins are reconciled with tickr-auth"  # ready, nothing refused before
STANDING = {
    authsync.READY: "tickr.bot sign-ins are reconciled with tickr-auth again",
    authsync.UNINITIALIZED: "tickr.bot sign-ins are refused: no authority checkpoint is set up "
                            "(run auth-sync-enroll once, docs/auth.md)",
    authsync.UNREADABLE: "tickr.bot sign-ins are refused: the authority checkpoint cannot be "
                         "read or written (check the file and restart the API)",
    authsync.DISTRUSTED: "tickr.bot sign-ins are refused for every account: tickr-auth's "
                         "authority is distrusted ({cause}); only an operator recovery clears it",
    authsync.STALE: "tickr.bot sign-ins are refused: no snapshot from tickr-auth applied recently "
                    "(is tickr-auth running?)",
}


BLOCKED = "accounts blocked until an operator clears them: {held}"


def standing_text(condition: authsync.Condition,
                  previous: authsync.Condition | None = None) -> str:
    """One alert line for `condition` (causes and counts only, never an account). "Again" is
    said only when `previous` was a refusal as a whole; a change of the blocked accounts alone
    leads with the block."""
    held = ", ".join(f"{count} by {cause}" for cause, count in condition.blocked)
    if condition.state == authsync.READY:
        recovered = previous is not None and previous.state != authsync.READY
        if condition.blocked and not recovered:
            return f"{BLOCKED.format(held=held)}; other tickr.bot sign-ins are reconciled"
        text = STANDING[authsync.READY] if recovered else RECONCILED
    else:
        text = STANDING[condition.state].format(cause=condition.cause)
    if condition.blocked:
        text += "; " + BLOCKED.format(held=held)
    return text
