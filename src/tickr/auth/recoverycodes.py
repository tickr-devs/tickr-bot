"""Recovery codes: a saved code plus the password opens a recovery request, nothing more
(docs/auth.md, "Recovery codes").

`new_set` needs a fresh passkey proof made for this change (purpose "recovery-codes"). It makes
`[recovery] codes_count` codes of `code_bytes` random bytes each, returns them once, and stores
only an HMAC-SHA-256 verifier of each, under a versioned key used for nothing else and bound to
the account. In the same transaction it voids the account's previous set and raises the security
version.

`open_request` checks the address and the password as a password sign-in does, then exactly one
code, and in one transaction spends that code and records a recovery request. It yields no
grant, no session and no factor change: the operator still verifies the owner independently and
then runs `recover`. Every failure is the same public refusal as a wrong password.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from tickr.auth import passkey
from tickr.auth.config import AuthConfig
from tickr.auth.flows import PASSWORD_REFUSED, Factors, _proved, current, email_key
from tickr.auth.store import Refusal

LABEL = b"tickr-auth/recovery-code/v1"
LENGTH_BYTES = 4  # each verifier field is prefixed by its length, big-endian
SEPARATORS = " -"  # what a person may type between groups of a code


@dataclass(frozen=True)
class CodeKeys:
    keys: dict[int, bytes]  # version -> HMAC key
    newest: int


def verifier(key: bytes, account_id: str, code: str) -> bytes:
    fields = (LABEL, account_id.encode(), code.encode())
    return hmac.new(key, b"".join(len(f).to_bytes(LENGTH_BYTES, "big") + f for f in fields),
                    hashlib.sha256).digest()


def normal(code: object) -> str:
    """A typed code without separators, lower case; '' when it is not one."""
    if not isinstance(code, str):
        return ""
    text = "".join(c for c in code if c not in SEPARATORS).lower()
    return text if text.isascii() and text.isalnum() else ""


@dataclass
class RecoveryCodes:
    cfg: AuthConfig
    factors: Factors
    keys: CodeKeys

    def new_set(self, proof: Any, now: datetime | None = None) -> list[str]:
        now = now or datetime.now(UTC)
        signed = passkey.sign_in(self.factors.store, self.cfg.passkey, proof, now=now,
                                 purpose=passkey.PROOF_CODES)
        account = signed.account
        codes = [base64.b32encode(secrets.token_bytes(self.cfg.recovery.code_bytes))
                 .decode().rstrip("=").lower() for _ in range(self.cfg.recovery.codes_count)]
        key = self.keys.keys[self.keys.newest]
        with self.factors.store.ceremony() as work:
            _proved(work, account, now)
            void(work, account.id, now)
            for code in codes:
                work.db.execute("INSERT INTO recovery_codes VALUES (?, ?, ?, 'open', ?, NULL)",
                                (verifier(key, account.id, code), account.id, self.keys.newest,
                                 now.isoformat()))
            work.advance(account.id, "recovery_codes_set", now)
            work.journal(now, "recovery_codes_set", account.id, f"{len(codes)} codes")
        return codes

    def open_request(self, email: object, password: object, code: object,
                     now: datetime | None = None,
                     address_allowed: Callable[[str], bool] = lambda _: True) -> None:
        now = now or datetime.now(UTC)
        address = email.strip() if isinstance(email, str) else ""
        given = password if isinstance(password, str) else ""
        if not address_allowed(email_key(address)):
            raise Refusal(passkey.LIMITED, "address budget spent")
        store = self.factors.store
        with store.ceremony() as work:
            account = work.account_by_email(address) if address else None
            stored = work.password_hash(account.id) if account else None
        ok = self.factors.passwords.verify(stored, given)  # slow: outside the write lock
        typed = normal(code)
        with store.ceremony() as work:
            if not ok or account is None or not typed \
                    or current(work, account.id, account.security_version) is None:
                work.journal(now, "recovery_request_refused", account.id if account else None,
                             "address, password or account")
                raise Refusal(PASSWORD_REFUSED, "refused", email_key(address))
            spent = 0
            for version, key in self.keys.keys.items():
                spent += work.db.execute(
                    "UPDATE recovery_codes SET state = 'used', ended_at = ? WHERE verifier = ? "
                    "AND account_id = ? AND key_version = ? AND state = 'open'",
                    (now.isoformat(), verifier(key, account.id, typed), account.id,
                     version)).rowcount
            if spent != 1:
                work.journal(now, "recovery_request_refused", account.id, "no such open code")
                # Charged to the same key the address budget checks (the typed address), so
                # wrong codes from rotating client addresses spend it like wrong passwords.
                raise Refusal(PASSWORD_REFUSED, "refused", email_key(address))
            work.db.execute("INSERT INTO recovery_requests (account_id, opened_at) VALUES (?, ?)",
                            (account.id, now.isoformat()))
            work.journal(now, "recovery_requested", account.id, "code spent")


def void(work: Any, account_id: str, now: datetime) -> None:
    """Void the account's open recovery codes (a new set, or a recovery approval)."""
    work.db.execute("UPDATE recovery_codes SET state = 'void', ended_at = ? WHERE account_id = ? "
                    "AND state = 'open'", (now.isoformat(), account_id))
