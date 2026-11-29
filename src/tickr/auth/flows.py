"""Password sign-in with a TOTP second step, and the factor changes behind a fresh passkey proof.

Sign-in: `password_sign_in` checks the address and password and, whatever the result, answers
the same way on failure (`password_refused`); on success it opens a pending sign-in (a random
token kept as a digest, `[pending] seconds`, bound to the account). `totp_sign_in` finishes it
with a code: `[pending] max_attempts` wrong codes void it, and an accepted code raises the
account's last TOTP step in the same transaction, so a code never works twice. Only then does
the caller get the account for a grant: a password alone never yields one.

Factor changes need a passkey assertion made for that purpose (challenge purpose "proof"), in
the same request: `set_password` (length rule and breach check) and TOTP enrolment
(`totp_enroll_start` seals a new secret into a pending enrolment, `totp_enroll_confirm` stores it
once a code from it is right). An emailed code, a recovery code or a password never authorises
one. Each change is journaled.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from tickr.auth import passkey, totp
from tickr.auth.config import AuthConfig
from tickr.auth.password import BreachUnknown, Passwords
from tickr.auth.secretbox import SecretBox, Unsealed
from tickr.auth.store import Account, Refusal, Store

PASSWORD_REFUSED = "password_refused"
CODE_REFUSED = "code_refused"
PENDING_TOKEN_BYTES = 32
SIGN_IN = "password-sign-in"  # pending kinds
ENROLL = "totp-enroll"
TOTP_PURPOSE = "totp"  # secretbox purpose of a stored or enrolling TOTP secret


@dataclass
class Factors:
    cfg: AuthConfig
    store: Store
    passwords: Passwords
    box: SecretBox

    def password_sign_in(self, email: object, password: object,
                         now: datetime | None = None) -> str:
        now = now or datetime.now(UTC)
        address = email if isinstance(email, str) else ""
        given = password if isinstance(password, str) else ""
        with self.store.ceremony() as work:
            account = work.account_by_email(address) if address else None
            stored = work.password_hash(account.id) if account else None
        ok = self.passwords.verify(stored, given)  # outside the write lock: hashing is slow
        with self.store.ceremony() as work:
            if not ok or account is None or not account.active \
                    or account.role not in passkey.SIGNING_ROLES:
                work.journal(now, "password_refused", account.id if account else None,
                             "wrong address or password" if not ok else "account may not sign in")
                raise Refusal(PASSWORD_REFUSED, "password refused",
                              account.id if account else None)
            token = self._pending(work, account.id, SIGN_IN, None, now)
            work.journal(now, "password_accepted", account.id, "second step pending")
        return token

    def totp_sign_in(self, token: object, given: object,
                     now: datetime | None = None) -> Account:
        now = now or datetime.now(UTC)
        raw = _token(token)
        with self.store.ceremony() as work:
            found = work.pending(raw, SIGN_IN, now.timestamp()) if raw else None
            if found is None:
                work.journal(now, "totp_refused", None, "no such pending sign-in")
                raise Refusal(CODE_REFUSED, "no pending sign-in")
            account_id, _, attempts = found
            stored = work.totp(account_id)
            step = None
            if stored is not None:
                try:
                    secret = self.box.open(stored[0], account_id, TOTP_PURPOSE)
                except Unsealed:
                    work.journal(now, "totp_refused", account_id, "secret does not open")
                    raise Refusal(CODE_REFUSED, "secret does not open", account_id) from None
                step = totp.matching_step(secret, given, now.timestamp(), stored[1],
                                          self.cfg.totp)
            if step is None:
                work.pending_attempt(raw)
                if attempts + 1 >= self.cfg.pending.max_attempts:
                    work.end_pending(raw)
                work.journal(now, "totp_refused", account_id,
                             "no TOTP enrolled" if stored is None else "wrong or reused code")
                raise Refusal(CODE_REFUSED, "code refused", account_id)
            work.used_totp_step(account_id, step)
            work.end_pending(raw)
            account = work.account(account_id)
            work.journal(now, "totp_signed_in", account_id, "ok")
        return account

    def set_password(self, proof: Any, new: object, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        problem = self.passwords.acceptable(new)
        if problem is not None:
            raise Refusal(problem, problem)
        signed = passkey.sign_in(self.store, self.cfg.passkey, proof, now=now,
                                 purpose=passkey.PROOF)
        try:
            breached, note = self.passwords.breached(new), "breach check passed"
        except BreachUnknown as exc:
            breached, note = False, f"breach check unavailable ({exc.cause})"
        hashed = None if breached else self.passwords.hash(new)
        with self.store.ceremony() as work:
            if hashed is None:
                work.journal(now, "password_refused_breached", signed.account.id, "breached")
                raise Refusal("password_breached", "breached", signed.account.id)
            work.set_password(signed.account.id, hashed, now)
            work.journal(now, "password_set", signed.account.id, note)

    def totp_enroll_start(self, proof: Any, now: datetime | None = None) -> dict[str, Any]:
        now = now or datetime.now(UTC)
        signed = passkey.sign_in(self.store, self.cfg.passkey, proof, now=now,
                                 purpose=passkey.PROOF)
        secret = secrets.token_bytes(self.cfg.totp.secret_bytes)
        sealed = self.box.seal(secret, signed.account.id, TOTP_PURPOSE)
        with self.store.ceremony() as work:
            token = self._pending(work, signed.account.id, ENROLL, sealed, now)
            work.journal(now, "totp_enroll_started", signed.account.id, "ok")
        return {"enrollment": token, "secret": totp.base32(secret),
                "uri": totp.uri(secret, signed.account.email, self.cfg.totp),
                "expires_in": self.cfg.pending.seconds}

    def totp_enroll_confirm(self, token: object, given: object,
                            now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        raw = _token(token)
        with self.store.ceremony() as work:
            found = work.pending(raw, ENROLL, now.timestamp()) if raw else None
            if found is None:
                raise Refusal(CODE_REFUSED, "no pending enrolment")
            account_id, sealed, attempts = found
            secret = self.box.open(sealed, account_id, TOTP_PURPOSE)
            step = totp.matching_step(secret, given, now.timestamp(), -1, self.cfg.totp)
            if step is None:
                work.pending_attempt(raw)
                if attempts + 1 >= self.cfg.pending.max_attempts:
                    work.end_pending(raw)
                work.journal(now, "totp_enroll_refused", account_id, "wrong code")
                raise Refusal(CODE_REFUSED, "code refused", account_id)
            work.set_totp(account_id, sealed, step, now)
            work.end_pending(raw)
            work.journal(now, "totp_enrolled", account_id, "ok")

    def _pending(self, work: Any, account_id: str, kind: str, data: bytes | None,
                 now: datetime) -> str:
        if work.waiting_pending(now.timestamp()) >= self.cfg.pending.max_waiting:
            raise Refusal(passkey.BUSY, "too many pending sign-ins")
        token = secrets.token_bytes(PENDING_TOKEN_BYTES)
        work.add_pending(token, account_id, kind, data,
                         now.timestamp() + self.cfg.pending.seconds)
        return passkey.b64url(token)


def _token(value: object) -> bytes | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        raw = passkey.unb64url(value)
    except ValueError:
        return None
    return raw if len(raw) == PENDING_TOKEN_BYTES else None
