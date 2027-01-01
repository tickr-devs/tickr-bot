"""Every factor lost, or everything but the mailbox (docs/auth.md, "Self-service recovery"): an
emailed link starts a recovery, the account opens for a new setup after `[self_recovery]
wait_seconds`, and until then everyone who holds the mailbox or an old factor can stop it, and a
signed-in app of an account with a bot (`notices`).

`request` answers the same way for every address and mails a start link. `start` opens the
account's one recovery and mails a cancel link at once and the setup link for the end of the wait.
All of it is pending rows of the account at its security version (kinds RECOVERY, _CANCEL and
_SETUP), so any security change ends the recovery. `store.Ceremony.end_recovery` ends it for a
cancel and for every accepted passkey or authenticator code of the account: whoever still has a
factor needs no recovery, or is being robbed of the account.

Nothing about the account changes before `setup_finish`. That one transaction verifies the new
passkey, retires every old factor and sign-in (recovery.retire), stores the new passkey under the
account's own user handle and puts the account back in setup, which `accountsetup` finishes: no
grant is signed until it has a password and TOTP again.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from tickr.auth import accountsetup, flows, mailtext, notices, passkey, recovery
from tickr.auth.flows import Factors
from tickr.auth.mail import Mails
from tickr.auth.store import (
    RECOVERY,
    RECOVERY_CANCEL,
    RECOVERY_LINK,
    RECOVERY_SETUP,
    Account,
    Refusal,
    digest,
)

REGISTER = "self-recovery-register"  # pending kind of the new first passkey's registration
RECOVERY_REFUSED = "recovery_refused"  # an unknown, used, ended or expired token of a recovery
WAITING, READY = "waiting", "ready"  # states of an open recovery


def request(factors: Factors, mails: Mails, email: object, language: str, address: str,
            now: datetime | None = None) -> None:
    """Mail a start link when the address has an account that can be recovered."""
    now = now or datetime.now(UTC)
    typed = email.strip() if isinstance(email, str) else ""
    with factors.store.ceremony() as work:
        mails.allow(work, mailtext.RECOVERY_LINK, typed, address, now)
        account = work.account_by_email(typed) if typed else None
        cause = _not_recoverable(work, account, now)
        if cause is None and not mails.account_allowed(work, account.id, now):
            cause = "account budget spent"
        if cause is not None:
            work.journal(now, "recovery_not_sent", account.id if account else None, cause)
            return
        rules = factors.cfg.self_recovery
        until = now.timestamp() + rules.start_link_seconds
        token = _open(work, account, RECOVERY_LINK, {"language": language}, until)
        mails.queue(work, account, mailtext.RECOVERY_LINK,
                    {"token": token, "wait": rules.wait_seconds, "language": language}, until, now,
                    account.security_version)


def start(factors: Factors, mails: Mails, token: object, started_from: dict[str, Any],
          now: datetime | None = None) -> dict[str, Any]:
    """Open the recovery of a start link; the link then shows and cancels it. Asked again with the
    same link, only its state."""
    now = now or datetime.now(UTC)
    at, rules = now.timestamp(), factors.cfg.self_recovery
    with factors.store.ceremony() as work:
        raw = flows.token_of(token)
        if raw and work.pending(raw, RECOVERY, at) is not None:
            return _state(work, raw, now)
        account, data = _held(work, RECOVERY_LINK, raw, now)
        if work.pending_of(account.id, RECOVERY, at) is not None:
            work.journal(now, "recovery_refused", account.id, "a recovery is open")
            raise Refusal(RECOVERY_REFUSED, "a recovery is open")
        opens_at = at + rules.wait_seconds
        until = opens_at + rules.setup_link_seconds
        language = data["language"]
        work.end_pending_kind(account.id, RECOVERY_LINK)
        work.add_pending(raw, account.id, RECOVERY,
                         json.dumps({"opens_at": opens_at, "from": started_from}).encode(),
                         until, account.security_version)
        cancel_token = _open(work, account, RECOVERY_CANCEL, {}, until)
        setup_token = _open(work, account, RECOVERY_SETUP, {"opens_at": opens_at}, until)
        apps = account.id in factors.cfg.bot_accounts
        if apps:  # a cancel token of its own, which the trading API hands to the signed-in apps
            notices.keep(work, mails.box, account.id,
                         _open(work, account, RECOVERY_CANCEL, {}, until))
        version = account.security_version
        mails.queue(work, account, mailtext.RECOVERY_STARTED,
                    {"token": cancel_token, "opens_at": opens_at, "apps": apps,
                     "language": language},
                    opens_at, now, version)
        mails.queue(work, account, mailtext.RECOVERY_READY,
                    {"token": setup_token, "wait": rules.wait_seconds, "language": language},
                    until, now, version, due_at=opens_at)
        work.journal(now, "recovery_started", account.id, "ok")
        return _state(work, raw, now)


def status(factors: Factors, token: object, now: datetime | None = None) -> dict[str, Any]:
    """The recovery a start link opened, for its page."""
    now = now or datetime.now(UTC)
    with factors.store.ceremony() as work:
        return _state(work, flows.token_of(token), now)


def cancel(factors: Factors, token: object, now: datetime | None = None) -> None:
    """End the recovery of a cancel token, or of the start link that opened it."""
    now = now or datetime.now(UTC)
    at = now.timestamp()
    raw = flows.token_of(token)
    with factors.store.ceremony() as work:
        found = (work.pending(raw, RECOVERY_CANCEL, at) or work.pending(raw, RECOVERY, at)) \
            if raw else None
        if found is None or not work.end_recovery(found[0], now, "cancelled"):
            work.journal(now, "recovery_cancel_refused", None, "no open recovery")
            raise Refusal(RECOVERY_REFUSED, "no open recovery")


def setup_start(factors: Factors, token: object, now: datetime | None = None) -> dict[str, Any]:
    """Options for the account's new first passkey, once the wait is over. The old credentials are
    not excluded: a device that still holds one replaces it."""
    now = now or datetime.now(UTC)
    raw = flows.token_of(token)
    with factors.store.ceremony() as work:
        account = _opened(work, digest(raw) if raw else "", now)
        # None when its old passkeys disagree on the handle; they all end with this recovery.
        handle = work.user_handle(account.id) \
            or secrets.token_bytes(factors.cfg.recovery.handle_bytes)
        challenge = secrets.token_bytes(factors.cfg.passkey.challenge_bytes)
        data = {"challenge": passkey.b64url(challenge), "handle": passkey.b64url(handle),
                "setup": digest(raw)}
        registration = factors._pending(work, account.id, REGISTER, json.dumps(data).encode(),
                                        now, account.security_version)
        work.journal(now, "recovery_register_started", account.id, "ok")
    return {"registration": registration, "email": account.email,
            "options": flows.creation_options(factors.cfg, account, handle, challenge, [])}


def setup_finish(factors: Factors, token: object, credential: Any,
                 now: datetime | None = None, system: str = "") -> dict[str, Any]:
    """Replace every old factor by the new passkey; the setup token for the other two."""
    now = now or datetime.now(UTC)
    raw = flows.token_of(token)
    with factors.store.ceremony() as work:
        found = work.pending(raw, REGISTER, now.timestamp()) if raw else None
        if found is None:
            work.journal(now, "recovery_refused", None, f"no open {REGISTER}")
            raise Refusal(passkey.REFUSED, "no pending recovery registration")
        work.end_pending(raw)  # one attempt per registration; the link stays for another
        data = json.loads(found[1])
        account = _opened(work, data["setup"], now)
        handle = passkey.unb64url(data["handle"])
        # Verified before anything is retired: a refusal commits what came before it.
        key = flows.verified(work, factors.cfg, account.id, handle,
                             passkey.unb64url(data["challenge"]), credential, now)
        recovery.retire(work, account.id, "recovered", now)  # ends the recovery's rows too
        work.set_user_handle(account.id, handle)
        work.restart_setup(account.id)
        work.add_passkey(replace(key, system=system), now)
        work.journal(now, "recovered", account.id, "ok")
        return accountsetup.begin(factors, work, work.account(account.id), now)


def _not_recoverable(work: Any, account: Account | None, now: datetime) -> str | None:
    """Why no link is mailed, None when one is. An account that never had a factor is invited
    again instead; an open recovery is ended or finished first."""
    if account is None or flows.current(work, account.id, account.security_version) is None:
        return "no account that may sign in"
    if not work.passkeys_of(account.id) and work.password_hash(account.id) is None:
        return "no factor to recover"
    if work.pending_of(account.id, RECOVERY, now.timestamp()) is not None:
        return "a recovery is open"
    return None


def _open(work: Any, account: Account, kind: str, data: dict[str, Any],
          expires_at: float) -> str:
    token = secrets.token_bytes(flows.PENDING_TOKEN_BYTES)
    work.add_pending(token, account.id, kind, json.dumps(data).encode(), expires_at,
                     account.security_version)
    return passkey.b64url(token)


def _held(work: Any, kind: str, raw: bytes | None, now: datetime
          ) -> tuple[Account, dict[str, Any]]:
    return _row(work, kind, digest(raw) if raw else "", now)


def _row(work: Any, kind: str, token_digest: str, now: datetime
         ) -> tuple[Account, dict[str, Any]]:
    found = work.pending_row(token_digest, kind, now.timestamp())
    account = flows.current(work, found[0], found[3]) if found else None
    if account is None:
        work.journal(now, "recovery_refused", found[0] if found else None, f"no open {kind}")
        raise Refusal(RECOVERY_REFUSED, f"no open {kind}")
    return account, json.loads(found[1])


def _opened(work: Any, setup_digest: str, now: datetime) -> Account:
    """The account of a setup link whose wait is over."""
    account, data = _row(work, RECOVERY_SETUP, setup_digest, now)
    if data["opens_at"] > now.timestamp():
        work.journal(now, "recovery_refused", account.id, "the wait is not over")
        raise Refusal(RECOVERY_REFUSED, "the wait is not over")
    return account


def _state(work: Any, raw: bytes | None, now: datetime) -> dict[str, Any]:
    account, data = _held(work, RECOVERY, raw, now)
    left = data["opens_at"] - now.timestamp()
    return {"state": WAITING if left > 0 else READY, "email": account.email,
            "opens_at": datetime.fromtimestamp(data["opens_at"], UTC).isoformat(
                timespec="seconds"),
            "seconds_left": max(0, round(left))}
