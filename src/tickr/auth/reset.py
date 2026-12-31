"""A forgotten password (docs/auth.md, "Forgotten password"): an emailed link, then a code from the
account's authenticator app, then a new password.

`request` answers the same way for every address. Only an account that may sign in and has both a
password and TOTP is mailed a link: a pending row of kind LINK at the account's security version,
good for `[reset] link_seconds`. Asking again leaves an earlier link usable, so a stranger who asks
for one cannot end the owner's.

`code` spends the link for a right, unused TOTP code and answers the token of the second step;
`[reset] max_wrong_codes` wrong codes end the link. The link alone changes nothing, so somebody
who reads the mailbox gets nowhere without the authenticator app.

`finish` sets the password and raises the security version: every sign-in, link and half-finished
ceremony of the account ends, the passkeys and TOTP stay. It queues the notice that the password
changed and answers a one-use sign-in token. That token is spent only by the ceremony that signs
the grant (`signed`, server._grant), since a grant waits until the trading API has taken the
revoke: a refused attempt leaves it for the next.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from tickr.auth import flows, mailtext, passkey
from tickr.auth.flows import Factors
from tickr.auth.mail import Mails
from tickr.auth.passkey import SignedIn
from tickr.auth.store import RESET_LINK, Account, Refusal

NEW_PASSWORD = "reset-password"  # pending kind of the step after a right code
SIGN_IN = "reset-sign-in"  # pending kind of the sign-in a finished reset earned
RESET_REFUSED = "reset_refused"  # an unknown, used, ended or expired token of a reset


def request(factors: Factors, mails: Mails, email: object, client: str, language: str,
            address: str, now: datetime | None = None) -> None:
    """Mail a reset link when the address has an account that can use one. `client` is the site
    client the sign-in at the end will be for."""
    now = now or datetime.now(UTC)
    typed = email.strip() if isinstance(email, str) else ""
    rules = factors.cfg.reset
    with factors.store.ceremony() as work:
        mails.allow(work, mailtext.PASSWORD_RESET, typed, address, now)
        account = work.account_by_email(typed) if typed else None
        if account is None or not _can_reset(work, account):
            work.journal(now, "reset_not_sent", account.id if account else None,
                         "no account with a password and TOTP")
            return
        if not mails.account_allowed(work, account.id, now):
            work.journal(now, "reset_not_sent", account.id, "account budget spent")
            return
        until = now.timestamp() + rules.link_seconds
        token = _open(work, account, RESET_LINK, {"client": client, "language": language}, until)
        mails.queue(work, account, mailtext.PASSWORD_RESET,
                    {"token": token, "language": language}, until, now,
                    account.security_version)


def code(factors: Factors, token: object, given: object, now: datetime | None = None,
         account_allowed: Callable[[str], bool] = lambda _: True) -> dict[str, Any]:
    """Spend the link for a right TOTP code; the token that sets the password."""
    now = now or datetime.now(UTC)
    seconds = factors.cfg.reset.password_seconds
    with factors.store.ceremony() as work:
        account, data = factors.code_step(work, RESET_LINK, token, given, now, account_allowed,
                                          factors.cfg.reset.max_wrong_codes, RESET_REFUSED)
        work.journal(now, "reset_code_accepted", account.id, "ok")
        return {"reset": _open(work, account, NEW_PASSWORD, json.loads(data),
                               now.timestamp() + seconds),
                "email": account.email, "expires_in": seconds}


def finish(factors: Factors, mails: Mails, token: object, new: object,
           now: datetime | None = None) -> dict[str, Any]:
    """Set the password; the one-use token that signs in with the change."""
    now = now or datetime.now(UTC)
    problem = factors.passwords.acceptable(new)
    if problem is not None:
        raise Refusal(problem, problem)
    with factors.store.ceremony() as work:  # before the slow checks, so a bad token costs none
        account, _ = _held(work, NEW_PASSWORD, token, now)
    hashed, note = factors.new_hash(new, account.id, now)
    seconds = factors.cfg.pending.seconds
    with factors.store.ceremony() as work:
        account, data = _held(work, NEW_PASSWORD, token, now)
        work.set_password(account.id, hashed, now)
        work.advance(account.id, "password_reset", now)  # ends this token and every other
        work.journal(now, "password_reset", account.id, note)
        mails.queue(work, account, mailtext.PASSWORD_CHANGED, {"language": data["language"]},
                    now.timestamp() + factors.cfg.email.notice_seconds, now)
        return {"sign_in": _open(work, work.account(account.id), SIGN_IN, data,
                                 now.timestamp() + seconds),
                "expires_in": seconds}


def signed(factors: Factors, token: object, now: datetime | None = None) -> SignedIn:
    """The account and client of an open sign-in token, which is not spent here."""
    now = now or datetime.now(UTC)
    with factors.store.ceremony() as work:
        account, data = _held(work, SIGN_IN, token, now)
    return SignedIn(account, b"", data["client"])


def _can_reset(work: Any, account: Account) -> bool:
    return (flows.current(work, account.id, account.security_version) is not None
            and not account.setup_required and work.password_hash(account.id) is not None
            and work.totp(account.id) is not None)


def _open(work: Any, account: Account, kind: str, data: dict[str, str],
          expires_at: float) -> str:
    token = secrets.token_bytes(flows.PENDING_TOKEN_BYTES)
    work.add_pending(token, account.id, kind, json.dumps(data).encode(), expires_at,
                     account.security_version)
    return passkey.b64url(token)


def _held(work: Any, kind: str, token: object, now: datetime) -> tuple[Account, dict[str, str]]:
    raw = flows.token_of(token)
    found = work.pending(raw, kind, now.timestamp()) if raw else None
    account = flows.current(work, found[0], found[3]) if found else None
    if account is None:
        work.journal(now, "reset_refused", found[0] if found else None, f"no open {kind}")
        raise Refusal(RESET_REFUSED, f"no open {kind}")
    return account, json.loads(found[1])
