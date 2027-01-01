"""Recovery after every passkey is lost: the operator's approval, then one replacement passkey
(docs/auth.md, "Recovery").

`approve` is run by the operator (`python -m tickr.auth recover`) once the owner has been
verified through the independent channel. In one transaction it retires every factor of the
account (passkeys, password, TOTP, recovery codes), voids every open ceremony, unsent link mail and
older approval, raises the security version (so the trading API ends every session and device
of the account through the revoke outbox; an account without a bot has none there) and binds one
approval to the new version. The approval's secret is returned once to the caller, which writes it
to a new 0600 file; the store keeps its digest.

`register_start` (the secret in a POST body) opens a registration bound to the approval, the
account's own stored user handle, a fresh challenge, the RP and the origin; it spends nothing.
`register_finish` verifies the creation with user verification and, in the same transaction,
stores the passkey and spends the approval: only one registration of an approval can succeed,
and a newer approval or any later security change ends an older one. It yields no grant: the
owner then signs in with the new passkey like any other sign-in.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Any

from tickr.auth import flows, passkey, recoverycodes
from tickr.auth.config import AuthConfig
from tickr.auth.flows import Factors
from tickr.auth.store import Refusal, Store, digest

SECRET_BYTES = 32  # an approval secret: 32 random bytes, base64url
REGISTER = "recovery-register"  # pending kind of a recovery registration


class NotApproved(Exception):
    """The operator's approval was refused; the text says why (no account data)."""


def approve(cfg: AuthConfig, store: Store, account_id: str,
            now: datetime | None = None) -> str:
    """Retire the account's factors and return the secret of its one new approval."""
    now = now or datetime.now(UTC)
    secret = secrets.token_bytes(SECRET_BYTES)
    with store.ceremony() as work:
        account = work.account(account_id)
        if account is None or not account.active or account.role not in passkey.SIGNING_ROLES:
            raise NotApproved("no active account that may sign in has this id")
        handle = work.user_handle(account_id)
        if handle is None and work.passkeys_of(account_id):
            raise NotApproved("the account's passkeys disagree on the user handle")
        if handle is None:
            handle = secrets.token_bytes(cfg.recovery.handle_bytes)
            work.set_user_handle(account_id, handle)
        db = work.db
        version = retire(work, account_id, "recovery_approved", now)
        db.execute("INSERT INTO recovery_approvals VALUES (?, ?, ?, ?, 'open', ?, NULL)",
                   (digest(secret), account_id, version,
                    now.timestamp() + cfg.recovery.approval_seconds, now.isoformat()))
        work.journal(now, "recovery_approved", account_id, "factors retired")
    return passkey.b64url(secret)


def retire(work: Any, account_id: str, cause: str, now: datetime) -> int:
    """Retire every factor of the account (passkeys, password, TOTP, recovery codes, open
    approvals) and raise its security version, which ends every half-finished ceremony and, for
    an account the trading API knows, its sessions there; the new version."""
    db = work.db
    db.execute("UPDATE recovery_approvals SET state = 'void', ended_at = ? WHERE "
               "account_id = ? AND state = 'open'", (now.isoformat(), account_id))
    for table in ("passkeys", "passwords", "totp"):
        db.execute(f"DELETE FROM {table} WHERE account_id = ?", (account_id,))
    recoverycodes.void(work, account_id, now)
    return work.advance(account_id, cause, now)


def register_start(factors: Factors, secret: object,
                   now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    cfg = factors.cfg
    raw = _secret(secret)
    with factors.store.ceremony() as work:
        found = _open(work, digest(raw), now) if raw else None
        if found is None:
            work.journal(now, "recovery_register_refused", None, "no open approval")
            raise Refusal(passkey.REFUSED, "no open approval")
        account = found
        challenge = secrets.token_bytes(cfg.passkey.challenge_bytes)
        token = factors._pending(work, account.id, REGISTER,
                                 flows._registration_data(challenge, digest(raw).encode()), now,
                                 account.security_version)
        handle = work.user_handle(account.id)
        work.journal(now, "recovery_register_started", account.id, "ok")
    return {"registration": token,
            "options": flows.creation_options(cfg, account, handle, challenge, [])}


def register_finish(factors: Factors, token: object, credential: Any,
                    now: datetime | None = None, system: str = "") -> None:
    now = now or datetime.now(UTC)
    raw = flows.token_of(token)
    with factors.store.ceremony() as work:
        found = work.pending(raw, REGISTER, now.timestamp()) if raw else None
        if found is None:
            raise Refusal(passkey.REFUSED, "no pending recovery registration")
        account_id, data, _, version = found
        work.end_pending(raw)  # one attempt per registration
        # Only the approval's digest is kept with the registration, never its secret.
        challenge, approval = flows._registration_parts(data)
        account = _open(work, approval.decode(), now)
        if account is None or account.id != account_id or account.security_version != version:
            work.journal(now, "recovery_register_refused", account_id, "approval ended")
            raise Refusal(passkey.REFUSED, "approval ended", account_id)
        flows.added(work, factors.cfg, account_id, work.user_handle(account_id), challenge,
                    credential, now, system)
        spent = work.db.execute("UPDATE recovery_approvals SET state = 'used', ended_at = ? "
                                "WHERE digest = ? AND state = 'open'",
                                (now.isoformat(), approval.decode())).rowcount
        if spent != 1:  # unreachable inside BEGIN IMMEDIATE; never store a second passkey
            raise RuntimeError("approval spent twice")
        work.journal(now, "recovery_passkey_registered", account_id, "ok")


def _open(work: Any, approval: str, now: datetime) -> Any:
    """The account of an open, unexpired approval (by its digest) bound to its current
    security version."""
    row = work.db.execute("SELECT account_id, version, expires_at, state FROM "
                          "recovery_approvals WHERE digest = ?", (approval,)).fetchone()
    if row is None or row[3] != "open" or row[2] <= now.timestamp():
        return None
    return flows.current(work, row[0], row[1])


def _secret(value: object) -> bytes | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        raw = passkey.unb64url(value)
    except ValueError:
        return None
    return raw if len(raw) == SECRET_BYTES else None
