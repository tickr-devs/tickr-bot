"""The mail tickr-auth sends: a durable outbox of link mails and notices, and the budgets of the
requests that ask for one (docs/auth.md, "Mail").

`allow` is asked before an address is looked up, so a known and an unknown address are refused
alike: per client address, per typed address (with `[email] resend_seconds` between two requests
of one kind), in total, and while the outbox is full. Every request is counted in a durable log
when it is made, so no delivery retry or restart resets a budget. `account_allowed` is the
account's own budget: past it a request answers as usual and sends nothing.

`queue` adds one mail in the caller's transaction, so a link and its mail exist together or not at
all; a mail its text cannot be written for is refused there (`mailtext.Unwritable`), and the change
is undone with it. The mail (recipient, language and the values its text needs, a link token among
them) is sealed with AES-256-GCM under the data key, a fresh random nonce each time, the row id and
the kind as associated data, and is erased once sent, dropped or expired. A mail may wait until
`due_at`. One queued at a security version is dropped when the account leaves it
(`store.Ceremony.advance`); a notice of a change that already happened has none.

`send_one` hands one due mail to a `Mailer`: it claims the row for `[email] claim_seconds` and
checks the expiry and the version in the same transaction, then sends outside it. A provider
answer that may or may not have been taken (`MailUncertain`) leaves the claim to lapse and the
same mail is tried again, at most `[email] max_sends` times, so a copy may arrive twice.
`MailRefused` drops the mail. `MailBroken` (no mail can be sent now) gives the attempt back and
keeps the claim, so the mail stays queued until the sender works again. The SES Mailer and the
worker that drains the outbox are in `sesmail`, the texts in `mailtext`.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from tickr.auth import mailtext, passkey
from tickr.auth.config import AuthConfig
from tickr.auth.flows import current, email_key
from tickr.auth.secretbox import SecretBox, Unsealed
from tickr.auth.store import Account, Refusal, Store, digest

ROW_ID_BYTES = 16  # an outbox row id: 16 random bytes, 32 hex characters
SEAL_PURPOSE = "mail-outbox"  # secretbox purpose of a queued mail


class MailUncertain(Exception):
    """The provider may or may not have taken the mail (timeout, lost answer)."""


class MailRefused(Exception):
    """The provider definitely did not take the mail (a refusal it answered)."""


class MailBroken(Exception):
    """The sender cannot send any mail now (account paused, credentials refused, sender not
    allowed): the mail is not counted as an attempt and stays queued; the text is a fixed cause,
    never the provider's own words."""


class Mailer(Protocol):
    def send(self, recipient: str, message: mailtext.Message) -> None:
        """Hand one mail to the provider."""


@dataclass
class Mails:
    cfg: AuthConfig
    store: Store
    box: SecretBox  # the data keys ([secrets] data_key_variable)

    def allow(self, work: Any, kind: str, typed: str, address: str, now: datetime) -> None:
        """Count one request of `kind` for a typed address, or refuse it over budget."""
        db, at, rules = work.db, now.timestamp(), self.cfg.email
        window = rules.request_window_seconds
        db.execute("DELETE FROM mail_requests WHERE at <= ?", (at - window,))
        recipient = f"{kind}:{email_key(typed)}"
        for scope, key, limit, code in (
                ("address", address, rules.requests_per_address, passkey.LIMITED),
                ("recipient", recipient, rules.requests_per_recipient, passkey.LIMITED),
                ("global", "", rules.requests_global, passkey.BUSY)):
            seen = _times(db, scope, key)
            if len(seen) >= limit:
                raise Refusal(code, f"{scope} budget spent",
                              retry_after=_wait(seen[-limit] + window - at))
        last = _times(db, "recipient", recipient)
        if last and last[-1] + rules.resend_seconds > at:
            raise Refusal(passkey.LIMITED, "asked again too soon",
                          retry_after=_wait(last[-1] + rules.resend_seconds - at))
        waiting = db.execute("SELECT COUNT(*) FROM mails WHERE state = 'queued' AND due_at <= ?",
                             (at,)).fetchone()[0]
        if waiting >= rules.max_queued_mail:
            raise Refusal(passkey.BUSY, "mail outbox full")
        for scope, key in (("address", address), ("recipient", recipient), ("global", "")):
            _log(db, at, scope, key)

    def account_allowed(self, work: Any, account_id: str, now: datetime) -> bool:
        """Count one more requested mail of the account; False when its budget is spent."""
        if len(_times(work.db, "account", account_id)) >= self.cfg.email.requests_per_account:
            return False
        _log(work.db, now.timestamp(), "account", account_id)
        return True

    def queue(self, work: Any, account: Account, kind: str, values: dict[str, Any],
              expires_at: float, now: datetime, version: int | None = None,
              due_at: float | None = None) -> None:
        """Add one mail to the account's address. `values` is what `mailtext.render` needs for
        `kind`, besides how long the mail's link lasts, which is taken from `expires_at`;
        `version` ties the mail to the account's security version."""
        at = now.timestamp()
        due_at = at if due_at is None else due_at
        values = {**values, "lasts": round(expires_at - due_at)}
        mailtext.render(kind, account.email, values, self.cfg.server.site_origin)
        row = secrets.token_hex(ROW_ID_BYTES)
        sealed = self.box.seal(json.dumps({"to": account.email, "values": values}).encode(),
                               row, f"{SEAL_PURPOSE}:{kind}")
        work.db.execute("INSERT INTO mails (id, account_id, kind, sealed, version, due_at, "
                        "expires_at, state, claimed_until, sends, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', NULL, 0, ?)",
                        (row, account.id, kind, sealed, version, due_at, expires_at, at))
        work.journal(now, "mail_queued", account.id, kind)

    def send_one(self, mailer: Mailer, now: datetime | None = None) -> bool:
        """Claim and send the oldest due mail; False when none is due."""
        now = now or datetime.now(UTC)
        at = now.timestamp()
        with self.store.ceremony() as work:
            self._sweep(work.db, at)
            row = work.db.execute(
                "SELECT id, account_id, kind, sealed, version, sends FROM mails WHERE state = "
                "'queued' AND due_at <= ? AND (claimed_until IS NULL OR claimed_until <= ?) "
                "ORDER BY due_at, created_at LIMIT 1", (at, at)).fetchone()
            if row is None:
                return False
            row_id, account_id, kind, sealed, version, sends = row
            spent = sends >= self.cfg.email.max_sends
            if spent or (version is not None and current(work, account_id, version) is None):
                _end(work, row_id, "dropped")
                work.journal(now, "mail_dropped", account_id,
                             "send attempts spent" if spent else "account changed")
                return True
            work.db.execute("UPDATE mails SET claimed_until = ?, sends = sends + 1 WHERE id = ?",
                            (at + self.cfg.email.claim_seconds, row_id))
        try:
            mail = json.loads(self.box.open(sealed, row_id, f"{SEAL_PURPOSE}:{kind}"))
        except Unsealed:
            return self._finish(row_id, account_id, now, "dropped", "mail does not open")
        try:
            message = mailtext.render(kind, mail["to"], mail["values"],
                                      self.cfg.server.site_origin)
        except mailtext.Unwritable:  # queued by a release with other texts
            return self._finish(row_id, account_id, now, "dropped", "mail has no text")
        try:
            mailer.send(mail["to"], message)
        except MailBroken as exc:
            # Not this mail's fault: the attempt is given back and the claim kept, so the queue
            # is not drained while the sender is broken; the worker reports and waits.
            with self.store.ceremony() as work:
                work.db.execute("UPDATE mails SET sends = sends - 1 WHERE id = ? AND "
                                "state = 'queued'", (row_id,))
                work.journal(now, "mail_sender_broken", account_id, str(exc))
            raise
        except MailUncertain:
            with self.store.ceremony() as work:
                work.journal(now, "mail_uncertain", account_id, "retried after the claim")
            return True
        except MailRefused:
            return self._finish(row_id, account_id, now, "dropped", "provider refused")
        return self._finish(row_id, account_id, now, "sent", kind)

    def _finish(self, row_id: str, account_id: str, now: datetime, state: str,
                cause: str) -> bool:
        with self.store.ceremony() as work:
            _end(work, row_id, state)
            work.journal(now, f"mail_{state}", account_id, cause)
        return True

    def _sweep(self, db: Any, at: float) -> None:
        """Erase queued mail that expired, and forget mail that ended a request window ago."""
        db.execute("UPDATE mails SET sealed = NULL, state = 'dropped' WHERE state = 'queued' "
                   "AND expires_at <= ?", (at,))
        db.execute("DELETE FROM mails WHERE state != 'queued' AND due_at <= ?",
                   (at - self.cfg.email.request_window_seconds,))


def _times(db: Any, scope: str, key: str) -> list[float]:
    """When the requests of this budget were made, oldest first."""
    return [r[0] for r in db.execute("SELECT at FROM mail_requests WHERE scope = ? AND key = ? "
                                     "ORDER BY at", (scope, digest(key.encode())))]


def _log(db: Any, at: float, scope: str, key: str) -> None:
    db.execute("INSERT INTO mail_requests VALUES (?, ?, ?)", (at, scope, digest(key.encode())))


def _wait(seconds: float) -> int:
    """Whole seconds a refused caller waits, at least one."""
    return max(1, int(seconds) + 1)


def _end(work: Any, row_id: str, state: str) -> None:
    work.db.execute("UPDATE mails SET sealed = NULL, state = ? WHERE id = ? AND "
                    "state = 'queued'", (state, row_id))
