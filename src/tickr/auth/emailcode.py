"""The emailed sign-in code: a first step only, finished by a TOTP code (docs/auth.md).

`request` answers the same way for every address: a ceremony token, random each time. Only for
an active account that may sign in and has TOTP enrolled does it also store a code and queue one
mail, in one transaction. Budgets are counted when the request is made (per client address, per
typed address and in total, refused when spent; per account, where a spent budget sends nothing
and answers as usual), from a durable request log, so no delivery retry resets them.

A code row keeps an HMAC-SHA-256 verifier under the verifier key, over length-prefixed fields
(the code, the account, the ceremony, the client, the purpose, the expiry and the account's
security version), never the code. Its mail is sealed with AES-256-GCM under the separate outbox
key, a fresh random nonce each time, the outbox row id and the ceremony as associated data. A
newer request or any security change voids the open code and erases its unsent mail.

`sign_in` checks one code: `[email] max_wrong_codes` wrong ones void it. A right one is spent and
turned into a pending sign-in for the same account, client and security version in the same
transaction; `flows.Factors.totp_sign_in` finishes it. The code alone never yields a grant.

`Outbox.send_one` hands one mail to a `Mailer`: it claims the row for `[email] claim_seconds`
and checks that the code is still open, unexpired and at the account's version in the same
transaction, then sends outside it. A sent mail is erased. A provider answer that may or may not
have been taken (`MailUncertain`) leaves the claim to lapse, and the same sealed mail, with the
same code, is tried again, at most `[email] max_sends` times. `MailRefused` drops the mail.
`MailBroken` (no mail can be sent now) gives the attempt back and keeps the claim, so the mail
stays queued until the sender works again. A mail that arrives after its code was superseded
carries a code that no longer works. The SES Mailer and the worker that drains the outbox are in
`sesmail`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from tickr.auth import passkey
from tickr.auth.config import AuthConfig
from tickr.auth.flows import CODE_REFUSED, SIGN_IN, Factors, current, email_key
from tickr.auth.secretbox import SecretBox, Unsealed
from tickr.auth.store import Refusal, digest

CEREMONY_BYTES = 32  # a ceremony token: 32 random bytes, base64url
OUTBOX_ID_BYTES = 16  # an outbox row id: 16 random bytes, 32 hex characters
PURPOSE = "sign-in"  # the one purpose an emailed code has today, inside its verifier
VERIFIER_LABEL = b"tickr-auth/email-code/v1"
SEAL_PURPOSE = "email-outbox"  # secretbox purpose of a queued mail
LENGTH_BYTES = 4  # each verifier field is prefixed by its length, big-endian
DECIMAL = 10  # the code is decimal digits
SCOPES = ("address", "recipient", "global", "account")  # request budgets (mail_requests.scope)


class MailUncertain(Exception):
    """The provider may or may not have taken the mail (timeout, lost answer)."""


class MailRefused(Exception):
    """The provider definitely did not take the mail (a refusal it answered)."""


class MailBroken(Exception):
    """The sender cannot send any mail now (account paused, credentials refused, sender not
    allowed): the mail is not counted as an attempt and stays queued; the text is a fixed cause,
    never the provider's own words."""


class Mailer(Protocol):
    def send(self, recipient: str, code: str, expires_at: float, ceremony: str) -> None:
        """Hand one mail to the provider. `expires_at` is the code's own absolute expiry (POSIX
        seconds, the same on every retry); `ceremony` is the outbox row id for its logs."""


@dataclass(frozen=True)
class Keys:
    verifiers: dict[int, bytes]  # version -> HMAC key
    newest: int
    outbox: SecretBox


def verifier(key: bytes, code: str, account_id: str, ceremony: str, client: str,
             expires_at: float, version: int) -> bytes:
    """HMAC-SHA-256 over length-prefixed fields, so no two field lists share an input."""
    fields = (VERIFIER_LABEL, code.encode(), account_id.encode(), ceremony.encode(),
              client.encode(), PURPOSE.encode(), repr(float(expires_at)).encode(),
              str(version).encode())
    data = b"".join(len(f).to_bytes(LENGTH_BYTES, "big") + f for f in fields)
    return hmac.new(key, data, hashlib.sha256).digest()


@dataclass
class EmailCodes:
    cfg: AuthConfig
    factors: Factors
    keys: Keys

    def request(self, email: object, client: str, address: str,
                now: datetime | None = None) -> str:
        now = now or datetime.now(UTC)
        at, rules = now.timestamp(), self.cfg.email
        typed = email.strip() if isinstance(email, str) else ""
        token = secrets.token_bytes(CEREMONY_BYTES)
        ceremony = digest(token)
        store = self.factors.store
        with store.ceremony() as work:
            db = work.db
            db.execute("DELETE FROM mail_requests WHERE at <= ?",
                       (at - rules.request_window_seconds,))
            for scope, key, limit, code in (("address", address, rules.requests_per_address,
                                             passkey.LIMITED),
                                            ("recipient", email_key(typed),
                                             rules.requests_per_recipient, passkey.LIMITED),
                                            ("global", "", rules.requests_global, passkey.BUSY)):
                if _count(db, scope, key) >= limit:
                    raise Refusal(code, f"{scope} budget spent")
            queued = db.execute("SELECT COUNT(*) FROM mail_outbox WHERE state = 'queued'"
                                ).fetchone()[0]
            if queued >= rules.max_queued_mail:  # asked before the address is looked up
                raise Refusal(passkey.BUSY, "mail outbox full")
            for scope, key in (("address", address), ("recipient", email_key(typed)),
                               ("global", "")):
                _log(db, at, scope, key)
            account = work.account_by_email(typed) if typed else None
            if account is None or current(work, account.id, account.security_version) is None \
                    or work.totp(account.id) is None:
                work.journal(now, "email_code_not_sent", account.id if account else None,
                             "no account that may finish with TOTP")
                return passkey.b64url(token)
            if _count(db, "account", account.id) >= rules.requests_per_account:
                work.journal(now, "email_code_not_sent", account.id, "account budget spent")
                return passkey.b64url(token)
            _log(db, at, "account", account.id)
            work.void_email_codes(account.id)
            code = str(secrets.randbelow(DECIMAL ** rules.code_digits)).zfill(rules.code_digits)
            expires_at = at + rules.code_seconds
            check = verifier(self.keys.verifiers[self.keys.newest], code, account.id, ceremony,
                             client, expires_at, account.security_version)
            db.execute("INSERT INTO email_codes VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'open', ?)",
                       (ceremony, account.id, client, account.security_version,
                        self.keys.newest, check, expires_at, at))
            row = secrets.token_hex(OUTBOX_ID_BYTES)
            mail = json.dumps({"to": account.email, "code": code}).encode()
            sealed = self.keys.outbox.seal(mail, row, f"{SEAL_PURPOSE}:{ceremony}")
            db.execute("INSERT INTO mail_outbox VALUES (?, ?, ?, 'queued', NULL, 0, ?)",
                       (row, ceremony, sealed, at))
            work.journal(now, "email_code_queued", account.id, "ok")
        return passkey.b64url(token)

    def sign_in(self, token: object, given: object, now: datetime | None = None) -> str:
        """A pending sign-in (finished by `totp_sign_in`) for a right, open, unexpired code."""
        now = now or datetime.now(UTC)
        at = now.timestamp()
        raw = _token(token)
        with self.factors.store.ceremony() as work:
            db = work.db
            row = db.execute("SELECT account_id, client, version, key_version, verifier, "
                             "expires_at, wrong, state FROM email_codes WHERE digest = ?",
                             (digest(raw),)).fetchone() if raw else None
            if row is None or row[7] != "open" or row[5] <= at:
                work.journal(now, "email_code_refused", row[0] if row else None,
                             "no open code for this ceremony")
                raise Refusal(CODE_REFUSED, "no open code")
            account_id, client, version, key_version, stored, expires_at, wrong, _ = row
            ceremony = digest(raw)
            if current(work, account_id, version) is None \
                    or key_version not in self.keys.verifiers:
                _void(db, ceremony)
                work.journal(now, "email_code_refused", account_id, "account or key changed")
                raise Refusal(CODE_REFUSED, "account or key changed", account_id)
            code = given if isinstance(given, str) else ""
            right = len(code) == self.cfg.email.code_digits and code.isascii() \
                and code.isdigit() and hmac.compare_digest(
                    stored, verifier(self.keys.verifiers[key_version], code, account_id,
                                     ceremony, client, expires_at, version))
            if not right:
                db.execute("UPDATE email_codes SET wrong = wrong + 1 WHERE digest = ?",
                           (ceremony,))
                if wrong + 1 >= self.cfg.email.max_wrong_codes:
                    _void(db, ceremony)
                work.journal(now, "email_code_refused", account_id, "wrong code")
                raise Refusal(CODE_REFUSED, "wrong code", account_id)
            db.execute("UPDATE email_codes SET state = 'used' WHERE digest = ?", (ceremony,))
            db.execute("UPDATE mail_outbox SET sealed = NULL, state = CASE state WHEN 'queued' "
                       "THEN 'dropped' ELSE state END WHERE code_digest = ?", (ceremony,))
            pending = self.factors._pending(work, account_id, SIGN_IN, client.encode("ascii"),
                                            now, version)
            work.journal(now, "email_code_accepted", account_id, "second step pending")
        return pending


@dataclass
class Outbox:
    cfg: AuthConfig
    factors: Factors
    keys: Keys

    def send_one(self, mailer: Mailer, now: datetime | None = None) -> bool:
        """Claim and send the oldest due mail; False when none is due."""
        now = now or datetime.now(UTC)
        at = now.timestamp()
        with self.factors.store.ceremony() as work:
            db = work.db
            self._sweep(db, at)
            row = db.execute("SELECT o.id, o.code_digest, o.sealed, o.sends, c.account_id, "
                             "c.version, c.expires_at FROM mail_outbox o JOIN email_codes c ON "
                             "c.digest = "
                             "o.code_digest WHERE o.state = 'queued' AND (o.claimed_until IS "
                             "NULL OR o.claimed_until <= ?) ORDER BY o.created_at LIMIT 1",
                             (at,)).fetchone()
            if row is None:
                return False
            row_id, ceremony, sealed, sends, account_id, version, expires_at = row
            spent = sends >= self.cfg.email.max_sends
            if spent or current(work, account_id, version) is None:
                _drop(db, row_id)
                work.journal(now, "email_mail_dropped", account_id,
                             "send attempts spent" if spent else "account changed")
                return True
            db.execute("UPDATE mail_outbox SET claimed_until = ?, sends = sends + 1 WHERE id = ?",
                       (at + self.cfg.email.claim_seconds, row_id))
        try:
            mail = json.loads(self.keys.outbox.open(sealed, row_id, f"{SEAL_PURPOSE}:{ceremony}"))
        except Unsealed:
            return self._finish(row_id, account_id, now, "dropped", "mail does not open")
        try:
            mailer.send(mail["to"], mail["code"], expires_at, row_id)
        except MailBroken as exc:
            # Not this mail's fault: the attempt is given back and the claim kept, so the queue
            # is not drained while the sender is broken; the worker reports and waits.
            with self.factors.store.ceremony() as work:
                work.db.execute("UPDATE mail_outbox SET sends = sends - 1 WHERE id = ? AND "
                                "state = 'queued'", (row_id,))
                work.journal(now, "email_sender_broken", account_id, str(exc))
            raise
        except MailUncertain:
            with self.factors.store.ceremony() as work:
                work.journal(now, "email_mail_uncertain", account_id, "retried after the claim")
            return True
        except MailRefused:
            return self._finish(row_id, account_id, now, "dropped", "provider refused")
        return self._finish(row_id, account_id, now, "sent", "ok")

    def _finish(self, row_id: str, account_id: str, now: datetime, state: str,
                cause: str) -> bool:
        with self.factors.store.ceremony() as work:
            work.db.execute("UPDATE mail_outbox SET sealed = NULL, state = ? WHERE id = ? AND "
                            "state = 'queued'", (state, row_id))
            work.journal(now, f"email_mail_{state}", account_id, cause)
        return True

    def _sweep(self, db: Any, at: float) -> None:
        """Erase queued mail whose code is no longer open or has expired, and forget codes
        and mail older than the request window."""
        db.execute("UPDATE mail_outbox SET sealed = NULL, state = 'dropped' WHERE state = "
                   "'queued' AND code_digest IN (SELECT digest FROM email_codes WHERE state != "
                   "'open' OR expires_at <= ?)", (at,))
        old = at - self.cfg.email.request_window_seconds
        db.execute("DELETE FROM mail_outbox WHERE state != 'queued' AND code_digest IN (SELECT "
                   "digest FROM email_codes WHERE expires_at <= ?)", (old,))
        db.execute("DELETE FROM email_codes WHERE expires_at <= ? AND digest NOT IN (SELECT "
                   "code_digest FROM mail_outbox)", (old,))


def _count(db: Any, scope: str, key: str) -> int:
    return db.execute("SELECT COUNT(*) FROM mail_requests WHERE scope = ? AND key = ?",
                      (scope, digest(key.encode()))).fetchone()[0]


def _log(db: Any, at: float, scope: str, key: str) -> None:
    db.execute("INSERT INTO mail_requests VALUES (?, ?, ?)", (at, scope, digest(key.encode())))


def _void(db: Any, ceremony: str) -> None:
    db.execute("UPDATE email_codes SET state = 'void' WHERE digest = ?", (ceremony,))
    db.execute("UPDATE mail_outbox SET sealed = NULL, state = 'dropped' WHERE code_digest = ? "
               "AND state = 'queued'", (ceremony,))


def _drop(db: Any, row_id: str) -> None:
    db.execute("UPDATE mail_outbox SET sealed = NULL, state = 'dropped' WHERE id = ?", (row_id,))


def _token(value: object) -> bytes | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        raw = passkey.unb64url(value)
    except ValueError:
        return None
    return raw if len(raw) == CEREMONY_BYTES else None
