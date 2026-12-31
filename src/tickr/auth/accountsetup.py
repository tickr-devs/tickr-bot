"""Setting up an account that is held in setup (docs/auth.md, "Members and setup"): its password
and TOTP, added with a setup token instead of a passkey proof for each.

A setup token is a one-account pending row of kind SETUP at the account's security version, good
for `[pending] setup_seconds` and only while the account is in setup. It is opened by the first
passkey's registration (tickr.auth.invite) and by every right passkey sign-in of such an account
from the site, so a person who stopped half way comes back with their passkey; a newer one ends
the older. The write that adds the last factor ends setup and every token with it
(store.Ceremony._factor_added). A setup token never signs in and is no grant.

A change here raises no security version: an account in setup has no session to end, and a
raised version would end the token in the middle of the setup.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Any

from tickr.auth import flows, passkey
from tickr.auth.flows import Factors
from tickr.auth.store import SETUP, Account, Refusal

SETUP_REFUSED = "setup_refused"  # an unknown, ended or expired setup token


def begin(factors: Factors, work: Any, account: Account, now: datetime) -> dict[str, Any]:
    """A new setup token of the account, which has a passkey, and what it still lacks."""
    token = secrets.token_bytes(flows.PENDING_TOKEN_BYTES)
    seconds = factors.cfg.pending.setup_seconds
    work.end_pending_kind(account.id, SETUP)
    work.add_pending(token, account.id, SETUP, None, now.timestamp() + seconds,
                     account.security_version)
    work.journal(now, "setup_opened", account.id, "ok")
    return {"setup": passkey.b64url(token), "email": account.email, "expires_in": seconds,
            "missing": _missing(work, account.id)}


def set_password(factors: Factors, token: object, new: object,
                 now: datetime | None = None) -> list[str]:
    """Set the account's password; what it still lacks."""
    now = now or datetime.now(UTC)
    problem = factors.passwords.acceptable(new)
    if problem is not None:
        raise Refusal(problem, problem)
    with factors.store.ceremony() as work:  # before the slow checks, so a bad token costs none
        account = _held(work, token, now)
    hashed, note = factors.new_hash(new, account.id, now)
    with factors.store.ceremony() as work:
        account = _held(work, token, now)  # setup may have ended while the password was hashed
        work.set_password(account.id, hashed, now)
        work.journal(now, "setup_password_set", account.id, note)
        return _missing(work, account.id)


def totp_start(factors: Factors, token: object, now: datetime | None = None) -> dict[str, Any]:
    """Begin the account's TOTP enrolment, confirmed at /totp/enroll/confirm like any other."""
    now = now or datetime.now(UTC)
    secret = secrets.token_bytes(factors.cfg.totp.secret_bytes)
    with factors.store.ceremony() as work:
        account = _held(work, token, now)
        return factors.enrolment(work, account, secret, now)


def _held(work: Any, token: object, now: datetime) -> Account:
    """The account of an open setup token that is still in setup at its version."""
    raw = flows.token_of(token)
    found = work.pending(raw, SETUP, now.timestamp()) if raw else None
    account = flows.current(work, found[0], found[3]) if found else None
    if account is None or not account.setup_required:
        work.journal(now, "setup_refused", found[0] if found else None, "no open setup")
        raise Refusal(SETUP_REFUSED, "no open setup")
    return account


def _missing(work: Any, account_id: str) -> list[str]:
    """The factors the account still has to set up here, in the order the site asks."""
    return [name for name, there in (("password", work.password_hash(account_id) is not None),
                                     ("totp", work.totp(account_id) is not None))
            if not there]
