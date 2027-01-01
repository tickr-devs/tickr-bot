"""What an account signs in with, for its own person: the list the site's Security page shows, and
the removal of one of its passkeys. Setting a password or an authenticator and adding a passkey are
in tickr.auth.flows.

The list needs no passkey check of its own: the site's sign-in answers an account read
(grant.Signer.account_read), good until the account changes or it expires."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from tickr.auth import flows, passkey
from tickr.auth.config import PasskeyConfig
from tickr.auth.grant import Signer
from tickr.auth.store import Refusal, Store

READ_REFUSED = "read_refused"  # the page asks for a sign-in
NO_PASSKEY = "no_passkey"  # the account has no such passkey (any more)
LAST_PASSKEY = "last_passkey"  # an account always keeps one


def listed(store: Store, signer: Signer, token: object, now: datetime) -> dict[str, Any]:
    named = signer.read_account(token, now)
    work = store.read()
    account = flows.current(work, *named) if named else None
    if account is None:
        raise Refusal(READ_REFUSED, "no account read of the account as it is now")
    return {"passkeys": [{"id": passkey.b64url(credential_id), "system": system or None,
                          "created_at": created_at, "last_used_at": last_used_at}
                         for credential_id, system, created_at, last_used_at
                         in work.passkey_list(account.id)],
            "password": work.password_hash(account.id) is not None,
            "totp": work.totp(account.id) is not None}


def remove_passkey(store: Store, rules: PasskeyConfig, proof: Any, named: object,
                   now: datetime | None = None) -> str:
    """Remove the passkey `named` of the proving account, which ends all its sign-ins; the
    account's id. The proof may come from the passkey it removes."""
    now = now or datetime.now(UTC)
    account = passkey.sign_in(store, rules, proof, now=now, purpose=passkey.PROOF_DROP).account
    with store.ceremony() as work:
        flows.proved(work, account, now)
        held = {passkey.b64url(row[0]): row[0] for row in work.passkey_list(account.id)}
        credential_id = held.get(named) if isinstance(named, str) else None
        code = NO_PASSKEY if credential_id is None else LAST_PASSKEY if len(held) == 1 else None
        if code is not None:
            work.journal(now, "passkey_remove_refused", account.id, code)
            raise Refusal(code, code)
        work.remove_passkey(credential_id)
        work.advance(account.id, "passkey_removed", now)
        work.journal(now, "passkey_removed", account.id, "ok")
    return account.id
