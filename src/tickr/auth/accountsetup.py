"""Setting up an account's password and TOTP (docs/auth.md, "Members and setup") with a setup token
instead of a passkey proof for each: for an account held in setup, or one that merely lacks either
(made before the setup, or by `add-account`), which keeps its sign-ins meanwhile.

A setup token is a one-account pending row of kind SETUP at the account's security version, good
for `[pending] setup_seconds` and only while the account is in setup or lacks a factor. It is
opened by the first passkey's registration (tickr.auth.invite) and by every right passkey sign-in of
such an account from the site, so a person who stopped half way comes back with their passkey; a
newer one ends the older. The write that adds the last factor ends setup and every token with it
(store.Ceremony._factor_added). A setup token never signs in and is no grant.

A change here raises no security version: an account in setup has no session to end, one that is not
only gets what it lacked (a factor it has is never replaced here), and a raised version would end
the token in the middle of the setup.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Any

from tickr.auth import flows, passkey
from tickr.auth.flows import Factors
from tickr.auth.store import SETUP, Account, Refusal

SETUP_REFUSED = "setup_refused"  # an unknown, ended or expired setup token
PASSWORD, TOTP = "password", "totp"  # the factors set up here, as `missing` names them


def due(work: Any, account: Account) -> bool:
    """Whether a passkey sign-in from the site goes on to the setup."""
    return account.setup_required or bool(_missing(work, account.id))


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
        account = _held(work, token, now, PASSWORD)
    hashed, note = factors.new_hash(new, account.id, now)
    with factors.store.ceremony() as work:
        # Setup may have ended while the password was hashed.
        account = _held(work, token, now, PASSWORD)
        work.set_password(account.id, hashed, now)
        work.journal(now, "setup_password_set", account.id, note)
        return _missing(work, account.id)


def totp_start(factors: Factors, token: object, now: datetime | None = None) -> dict[str, Any]:
    """Begin the account's TOTP enrolment, confirmed at /totp/enroll/confirm like any other."""
    now = now or datetime.now(UTC)
    secret = secrets.token_bytes(factors.cfg.totp.secret_bytes)
    with factors.store.ceremony() as work:
        account = _held(work, token, now, TOTP)
        return factors.enrolment(work, account, secret, now, flows.ENROLL_MISSING)


def _held(work: Any, token: object, now: datetime, factor: str) -> Account:
    """The account of an open setup token that is at its version and still in setup, or still lacks
    the `factor` about to be added."""
    raw = flows.token_of(token)
    found = work.pending(raw, SETUP, now.timestamp()) if raw else None
    account = flows.current(work, found[0], found[3]) if found else None
    if account is None \
            or not (account.setup_required or factor in _missing(work, account.id)):
        work.journal(now, "setup_refused", found[0] if found else None, "no open setup")
        raise Refusal(SETUP_REFUSED, "no open setup")
    return account


def _missing(work: Any, account_id: str) -> list[str]:
    """The factors the account still has to set up here, in the order the site asks."""
    return [name for name, there in ((PASSWORD, work.password_hash(account_id) is not None),
                                     (TOTP, work.totp(account_id) is not None))
            if not there]
