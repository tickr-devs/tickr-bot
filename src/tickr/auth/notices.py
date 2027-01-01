"""Telling the trading API that an account's self-service recovery is open or over (its POST
/internal/recovery, api/accountrecovery.py there), so that it alerts the owner and every signed-in
app can cancel it.

`selfrecovery.start` keeps one row per account with a bot (`notices`), with a cancel
token of its own, sealed. What is said follows the store, never a queue: while the recovery's
pending row lives the notice says when it opens, where it was started and that token; once it is
gone, whatever ended it, the notice says null and the row goes. Said again after a restart, which
the trading API takes as no news.

A bot on another server fetches the same with its revoke events (server._bot_events, `said_to`):
the state of each of its accounts in every answer, so there is nothing to acknowledge. Here its row
only goes once the recovery is over.

This sender is apart from the revoke outbox (tickr.auth.revoker): a notice that is not delivered
is retried, and holds back no grant and no revoke. Stderr gets the outcome, never the token.
"""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import Any

from tickr.auth import revoker
from tickr.auth.config import AuthConfig
from tickr.auth.secretbox import SecretBox
from tickr.auth.store import RECOVERY, Ceremony, Store

SEAL_PURPOSE = "recovery-notice"


def keep(work: Ceremony, box: SecretBox, account_id: str, cancel_token: str) -> None:
    """Have the trading API told of the recovery just opened, in the transaction that opens it.
    Only for an account with a bot (`AuthConfig.bot_accounts`): no other has an app that
    could cancel it."""
    work.set_notice(account_id, box.seal(cancel_token.encode("ascii"), account_id, SEAL_PURPOSE))


def body(account_id: str, recovery: dict[str, Any] | None) -> bytes:
    return json.dumps({"account": account_id, "recovery": recovery},
                      sort_keys=True, separators=(",", ":")).encode("ascii")


class Notifier:
    """One background sender. `wake()` after a recovery started or ended says so at once."""

    def __init__(self, cfg: AuthConfig, store: Store, box: SecretBox, token: str,
                 send: Callable[[str, bytes, str, float], str] = revoker.send) -> None:
        self.cfg = cfg
        self.store = store
        self.box = box
        self.token = token
        self.send = send
        self._wake = threading.Event()
        self._said: set[bytes] = set()  # sealed tokens of the open recoveries told since start
        self._reported: str | None = None  # the failed outcome last written

    def tell_once(self, now: datetime | None = None) -> bool:
        """Say what is not said yet; True when nothing is left. An error fails only the account it
        is about: the others are still told."""
        now = now or datetime.now(UTC)
        try:
            rows = self.store.read().notices()
            outcomes = [self._outcome(account_id, sealed, now) for account_id, sealed in rows]
        except Exception as exc:  # noqa: BLE001 - the sender must outlive any one failure
            outcomes = [type(exc).__name__]
        failed = next((o for o in outcomes if o != revoker.DELIVERED), None)
        if failed != self._reported:
            self._reported = failed
            sys.stderr.write("auth notices: " + (f"a recovery notice is not delivered ({failed})"
                             if failed else "delivered after failures") + "\n")
        return failed is None

    def _outcome(self, account_id: str, sealed: bytes, now: datetime) -> str:
        try:
            if account_id in self.cfg.posted_accounts:
                return self._tell(account_id, sealed, now)
            # Its bot fetches it while it is open; an account whose bot is gone is told nothing.
            if account_id not in self.cfg.bot_accounts \
                    or self._recovery(account_id, sealed, now) is None:
                self._end(account_id, sealed)
            return revoker.DELIVERED
        except Exception as exc:  # noqa: BLE001 - e.g. a token whose data key is gone
            return type(exc).__name__

    def _end(self, account_id: str, sealed: bytes) -> None:
        self._said.discard(sealed)
        with self.store.ceremony() as work:
            work.end_notice(account_id, sealed)  # not the row of a recovery opened since

    def said_to(self, accounts: Iterable[str], now: datetime) -> list[dict[str, Any]]:
        """What a bot that fetches is told: each of its accounts with its open recovery or null. One
        whose token does not open is left out (`tell_once` reports it): null would say it is
        over."""
        sealed = dict(self.store.read().notices())
        told = []
        for account_id in accounts:
            try:
                recovery = self._recovery(account_id, sealed[account_id], now) \
                    if account_id in sealed else None
            except Exception:  # noqa: BLE001, S112 - its revoke events must still go out
                continue
            told.append({"account": account_id, "recovery": recovery})
        return told

    def _recovery(self, account_id: str, sealed: bytes, now: datetime) -> dict[str, Any] | None:
        """The account's open recovery as the trading API reads it; None once it is over."""
        held = self.store.read().pending_of(account_id, RECOVERY, now.timestamp())
        if held is None:
            return None
        data = json.loads(held)
        opens_at = datetime.fromtimestamp(data["opens_at"], UTC)
        return {"opens_at": opens_at.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "browser": data["from"]["browser"], "system": data["from"]["system"],
                "cancel": self.box.open(sealed, account_id, SEAL_PURPOSE).decode("ascii")}

    def _tell(self, account_id: str, sealed: bytes, now: datetime) -> str:
        recovery = self._recovery(account_id, sealed, now)
        if recovery is not None and sealed in self._said:
            return revoker.DELIVERED
        outcome = self.send(self.cfg.self_recovery.notice_url, body(account_id, recovery),
                            self.token, self.cfg.revoke.timeout_seconds)
        if outcome != revoker.DELIVERED:
            return outcome
        if recovery is not None:
            self._said.add(sealed)
        else:
            self._end(account_id, sealed)
        return outcome

    def wake(self) -> None:
        self._wake.set()

    def run(self) -> None:
        rules = self.cfg.revoke
        wait = rules.retry_seconds
        while True:
            done = self.tell_once()
            wait = rules.retry_seconds if done else min(wait * 2, rules.max_retry_seconds)
            # A recovery that ran out, or that a command ended, is seen within the longest wait.
            self._wake.wait(rules.max_retry_seconds if done else wait)
            self._wake.clear()

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run, name="auth-notices", daemon=True)
        thread.start()
        return thread
