"""Keeps the API's checkpoint of tickr-auth's authority current: every `[api]
auth_sync_poll_seconds` one snapshot is fetched over tickr-auth's socket (api/authsocket.py) and
applied (`authsync.Reconciler.snapshot`). Only a snapshot applied and written renews freshness, so
when tickr-auth is gone, slow or refused, the checkpoint simply ages until every account is
refused (`snapshot_stale`); nothing here decides for an account. Runs only while `[api]
auth_sync_enabled` is true.

stderr gets one line when the outcome changes (applied, or one cause), never a snapshot's
content. No error ends the poller's thread.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from tickr.api import authsocket, authsync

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
                 fetch: Callable[[authsocket.Source], str] = authsocket.fetch) -> None:
        self.reconciler = reconciler
        self.rules = rules
        self._log = log
        self._fetch = fetch
        self._stop = threading.Event()
        self._last: str | None = None  # the outcome last logged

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
            self._stop.wait(self.rules.poll_seconds)

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run, name="auth-sync-poll", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()
