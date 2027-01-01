"""Sign-up by invite (docs/auth.md, "Invites"): the owner invites an email, and the person who
opens the link adds the account's first passkey with no other proof.

`create` needs a fresh passkey proof of the owner made for inviting. In one transaction it makes
a member account held in setup (`accounts.setup_required`), with its user handle, and one invite:
a pending row of kind INVITE that keeps only the digest of a one-use token and lasts `[invite]
invite_seconds`. The token is returned once, for the link the site mails.

`register_start` takes the token and spends nothing. `register_finish` verifies the new passkey
with user verification, stores it, ends the invite and opens the account's setup
(tickr.auth.accountsetup) in the same transaction, so of two registrations of one invite one
succeeds. Any security change of the account ends the invite
with its other pending rows. Nothing here signs a grant.

`again` (its own owner proof) starts a member over: every factor is retired, the account goes back
to setup and a new invite replaces any other. It also brings a removed member back. `remove` (its
own owner proof) disables the account, so it signs in no more. Both raise the security version,
which ends the account's half-finished ceremonies and, at its bot if it has one, its sign-ins; a
session the site has open is the site's to end. Both refuse an account that is not a member, so
neither can touch the owner. For a member a bot trades for, `remove` only starts the removal: the
bot is emptied first (tickr.auth.removal); where that bot cannot be told, it is refused. The three
return who made the change (`by`, the owner's email) for the receipt the server signs.
"""

from __future__ import annotations

import re
import secrets
from datetime import UTC, datetime
from typing import Any

from tickr.auth import accountsetup, flows, passkey, recovery, removal
from tickr.auth.flows import Factors
from tickr.auth.store import INVITE, MEMBER, Account, Refusal, digest

TOKEN_BYTES = flows.PENDING_TOKEN_BYTES  # an invite token: random bytes, base64url in the link
ACCOUNT_ID_BYTES = 16  # a member's account id: random bytes as hex, never derived from the email
REGISTER = "invite-register"  # pending kind of the first passkey's registration
INVITE_REFUSED = "invite_refused"  # an unknown, used, ended or expired invite
ACCOUNT_EXISTS = "account_exists"
EMAIL_INVALID = "email_invalid"
NO_MEMBER = "no_such_member"
HAS_BOT = "has_bot"
# The journal's word for each change refused, by the purpose of its proof.
REFUSED_EVENTS = {passkey.PROOF_INVITE: "invite_refused",
                  passkey.PROOF_INVITE_AGAIN: "invite_again_refused",
                  passkey.PROOF_REMOVE: "member_remove_refused"}
MAX_EMAIL = 254  # characters of an address a mail server takes (RFC 5321 section 4.5.3.1.3)
# One plain ASCII address: no quotes, spaces, display name or second address (fullmatch).
EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")


def create(factors: Factors, proof: Any, email: object,
           now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    address = email.strip() if isinstance(email, str) else ""
    if len(address) > MAX_EMAIL or not EMAIL.fullmatch(address):
        raise Refusal(EMAIL_INVALID, "not one plain address")
    owner = _owner(factors, proof, passkey.PROOF_INVITE, now)
    with factors.store.ceremony() as work:
        flows.proved(work, owner, now)
        if work.account_by_email(address) is not None:
            work.journal(now, "invite_refused", owner.id, "address has an account")
            raise Refusal(ACCOUNT_EXISTS, "address has an account")
        account = Account(secrets.token_hex(ACCOUNT_ID_BYTES), address, MEMBER, True,
                          setup_required=True)
        work.add_account(account, now)
        work.set_user_handle(account.id, secrets.token_bytes(factors.cfg.recovery.handle_bytes))
        work.journal(now, "invited", account.id, "ok")
        return _issue(factors, work, account, owner, now)


def again(factors: Factors, proof: Any, email: object,
          now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    owner = _owner(factors, proof, passkey.PROOF_INVITE_AGAIN, now)
    with factors.store.ceremony() as work:
        flows.proved(work, owner, now)
        member = _member(work, email, owner, passkey.PROOF_INVITE_AGAIN, now)
        if removal.under_way(work, member.id):
            work.journal(now, REFUSED_EVENTS[passkey.PROOF_INVITE_AGAIN], owner.id,
                         "removal under way")
            raise Refusal(removal.UNDER_WAY, "removal under way")
        work.end_closing(member.id)
        recovery.retire(work, member.id, "invited_again", now)
        work.restart_setup(member.id)
        work.journal(now, "invited_again", member.id, "factors retired")
        return _issue(factors, work, work.account(member.id), owner, now)


def remove(factors: Factors, proof: Any, email: object,
           now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    owner = _owner(factors, proof, passkey.PROOF_REMOVE, now)
    with factors.store.ceremony() as work:
        flows.proved(work, owner, now)
        member = _member(work, email, owner, passkey.PROOF_REMOVE, now)
        made = {"account": member.id, "email": member.email, "by": owner.email}
        bot = factors.cfg.bot_owned_by(member.id)
        if bot is None or not member.active:
            removal.close(work, member, now)
            return made
        if not removal.possible(factors.cfg, bot):
            work.journal(now, REFUSED_EVENTS[passkey.PROOF_REMOVE], owner.id, "member has a bot")
            raise Refusal(HAS_BOT, "member has a bot")
        watch, closing = removal.begin(work, member, owner, now)
        return {**made, "watch": watch, "closing": closing}


def register_start(factors: Factors, token: object,
                   now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    raw = flows.token_of(token)
    with factors.store.ceremony() as work:
        account = _invited(work, digest(raw), now) if raw else None
        if account is None:
            work.journal(now, "invite_register_refused", None, "no open invite")
            raise Refusal(INVITE_REFUSED, "no open invite")
        challenge = secrets.token_bytes(factors.cfg.passkey.challenge_bytes)
        # Only the invite's digest is kept with the registration, never its token.
        registration = factors._pending(work, account.id, REGISTER,
                                        flows._registration_data(challenge,
                                                                 digest(raw).encode()),
                                        now, account.security_version)
        handle = work.user_handle(account.id)
        work.journal(now, "invite_register_started", account.id, "ok")
    return {"registration": registration, "email": account.email,
            "options": flows.creation_options(factors.cfg, account, handle, challenge, [])}


def register_finish(factors: Factors, token: object, credential: Any,
                    now: datetime | None = None, system: str = "") -> dict[str, Any]:
    """Store the first passkey; the setup token for the factors still missing."""
    now = now or datetime.now(UTC)
    raw = flows.token_of(token)
    with factors.store.ceremony() as work:
        found = work.pending(raw, REGISTER, now.timestamp()) if raw else None
        if found is None:
            raise Refusal(passkey.REFUSED, "no pending invite registration")
        account_id, data, _, version = found
        work.end_pending(raw)  # one attempt per registration; the invite stays for another
        challenge, invite = flows._registration_parts(data)
        account = _invited(work, invite.decode(), now)
        if account is None or account.id != account_id or account.security_version != version:
            work.journal(now, "invite_register_refused", account_id, "invite ended")
            raise Refusal(INVITE_REFUSED, "invite ended")
        flows.added(work, factors.cfg, account_id, work.user_handle(account_id), challenge,
                    credential, now, system)
        work.end_pending_of(account_id)  # the invite and every other registration of it
        work.journal(now, "invite_passkey_registered", account_id, "ok")
        return accountsetup.begin(factors, work, account, now)


def _owner(factors: Factors, proof: Any, purpose: str, now: datetime) -> Account:
    """The owner who made `proof` for `purpose`; any other account is refused."""
    signed = passkey.sign_in(factors.store, factors.cfg.passkey, proof, now=now, purpose=purpose)
    if signed.account.role != passkey.LIVE_ROLE:
        with factors.store.ceremony() as work:
            work.journal(now, REFUSED_EVENTS[purpose], signed.account.id, "not the owner")
        raise Refusal(passkey.REFUSED, "not the owner", signed.account.id)
    return signed.account


def _member(work: Any, email: object, owner: Account, purpose: str, now: datetime) -> Account:
    """The member with `email`, for the owner whose proof was made for `purpose`."""
    member = work.account_by_email(email.strip()) if isinstance(email, str) else None
    if member is None or member.role != MEMBER:
        work.journal(now, REFUSED_EVENTS[purpose], owner.id, "no such member")
        raise Refusal(NO_MEMBER, "no such member")
    return member


def _issue(factors: Factors, work: Any, account: Account, owner: Account,
           now: datetime) -> dict[str, Any]:
    token = secrets.token_bytes(TOKEN_BYTES)
    work.add_pending(token, account.id, INVITE, None,
                     now.timestamp() + factors.cfg.invite.invite_seconds,
                     account.security_version)
    return {"account": account.id, "email": account.email, "invite": passkey.b64url(token),
            "expires_in": factors.cfg.invite.invite_seconds, "by": owner.email}


def _invited(work: Any, invite: str, now: datetime) -> Account | None:
    """The account of an open, unexpired invite (by its digest) that is still in setup, at the
    security version it was invited at and without a passkey."""
    found = work.pending_row(invite, INVITE, now.timestamp())
    if found is None:
        return None
    account = flows.current(work, found[0], found[3])
    if account is None or not account.setup_required or work.passkeys_of(account.id):
        return None
    return account
