"""Signing in with a passkey at tickr-auth (WebAuthn L3 section 7.2), for the apps' native
passkey sheet and the site's pages alike.

`challenge()` hands out a random challenge, kept only as a digest with its purpose and expiry.
It carries no credential list (the sheet offers the device's discoverable passkeys for the RP).
`sign_in()` checks the assertion with the pinned py_webauthn verifier and these policies:
type webauthn.get, the exact origin `[passkey] origin`, rpIdHash of `[passkey] rp_id`, user
present and verified, the stored public key and its registered algorithm, the counter rule
(both zero is fine; otherwise the new value must exceed the stored high-water mark), backup state
only with backup eligibility, eligibility unchanged since registration, no crossOrigin or
topOrigin (no embedded or cross-site ceremony), and a userHandle equal to the one stored with
that credential, whose account is active and has one of SIGNING_ROLES. The challenge is
consumed in the same transaction as the outcome whatever the result, so it is redeemed at most
once across threads and restarts.

Each refusal records one cause in the journal; the caller answers every refusal with the same
public code (`passkey_refused`), so the response tells an attacker nothing about which check
failed.
"""

from __future__ import annotations

import base64
import binascii
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from webauthn import verify_authentication_response
from webauthn.helpers import decode_credential_public_key, parse_authenticator_data
from webauthn.helpers.exceptions import WebAuthnException

from tickr.auth.config import PasskeyConfig
from tickr.auth.store import BOT_ROLES, MEMBER, Account, Passkey, Refusal, Store

PURPOSE = "passkey-sign-in"  # a challenge for signing in
# A proof of presence authorizes exactly one kind of change: its challenge is asked for that
# change and consumed only by it, so a proof made to set a password cannot enrol TOTP or add a
# passkey.
PROOF_PASSWORD = "passkey-proof-password-set"
PROOF_TOTP = "passkey-proof-totp-enroll"
PROOF_REGISTER = "passkey-proof-passkey-register"
PROOF_DROP = "passkey-proof-passkey-remove"  # one of the account's own passkeys
PROOF_CODES = "passkey-proof-recovery-codes"  # a new set of recovery codes
PROOF_INVITE = "passkey-proof-member-invite"  # the owner invites a person (tickr.auth.invite)
PROOF_INVITE_AGAIN = "passkey-proof-member-invite-again"
PROOF_REMOVE = "passkey-proof-member-remove"
LIVE = "passkey-live-on"  # a challenge the site asks for the bot's one Live-on binding
BROKER = "passkey-broker-key"  # a challenge the site asks for one broker key request
PLACES = "passkey-device-places"  # one showing of the device list's addresses on the site
# The names the challenge route takes (config.CHALLENGE_PURPOSES) and the stored purpose.
PURPOSES = {"sign-in": PURPOSE, "password-set": PROOF_PASSWORD,
            "totp-enroll": PROOF_TOTP, "passkey-register": PROOF_REGISTER,
            "passkey-remove": PROOF_DROP, "live-on": LIVE,
            "recovery-codes": PROOF_CODES, "broker-key": BROKER, "device-places": PLACES,
            "member-invite": PROOF_INVITE, "member-invite-again": PROOF_INVITE_AGAIN,
            "member-remove": PROOF_REMOVE}
MEMBER_PROOFS = frozenset({PROOF_INVITE, PROOF_INVITE_AGAIN, PROOF_REMOVE})
REFUSED = "passkey_refused"  # the public code of every failed check
BUSY = "busy"  # too many challenges waiting
LIMITED = "rate_limited"  # the account's failure budget is spent
# COSE algorithms a stored passkey may use: ES256 (-7) and RS256 (-257), what Apple's passkeys and
# allauth's registrations produce (RFC 9053, IANA COSE Algorithms registry).
ALLOWED_ALGORITHMS = frozenset({-7, -257})
SIGNING_ROLES = BOT_ROLES | {MEMBER}  # who may sign in here; the trading API takes BOT_ROLES
# The role the trading API of this server takes a Live confirmation of, and the only one that may
# invite a person.
LIVE_ROLE = "owner"
ADMIN = "admin"  # may sign in, but never confirms Live, a broker key or a places showing
MILLISECONDS = 1000


@dataclass(frozen=True)
class SignedIn:
    account: Account
    credential_id: bytes
    client: str = ""  # the app or site the challenge was asked for; '' for a factor proof
    # What the challenge was asked for: the bot's Live-on binding, its device-places binding,
    # or a broker key request (keygrant.bound); '' for any other.
    binding: str = ""


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64url(text: str) -> bytes:
    if not isinstance(text, str):
        raise ValueError("not base64url text")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def algorithm(public_key: bytes) -> int:
    """The COSE algorithm of a stored public key; ValueError when it is unreadable or not
    one of ALLOWED_ALGORITHMS."""
    try:
        alg = decode_credential_public_key(public_key).alg
    except (WebAuthnException, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"unreadable COSE public key ({type(exc).__name__})") from exc
    if alg not in ALLOWED_ALGORITHMS:
        raise ValueError(f"COSE algorithm {alg} is not allowed")
    return alg


def challenge(store: Store, rules: PasskeyConfig, now: float | None = None,
              purpose: str = PURPOSE, requester: str = "", client: str = "",
              binding: str = "") -> dict[str, Any]:
    """A new challenge for `requester` (the client address key): at most
    `max_waiting_per_address` waiting per requester (LIMITED) and `max_waiting_challenges`
    in all (BUSY)."""
    now = time.time() if now is None else now
    value = secrets.token_bytes(rules.challenge_bytes)
    with store.ceremony() as work:
        total, mine = work.waiting_challenges(now, requester)
        if mine >= rules.max_waiting_per_address:
            raise Refusal(LIMITED, "this address holds its waiting challenges")
        if total >= rules.max_waiting_challenges:
            raise Refusal(BUSY, "too many challenges waiting")
        work.add_challenge(value, purpose, now + rules.challenge_seconds, requester, client,
                           binding)
    return {"challenge": b64url(value), "rp_id": rules.rp_id,
            "timeout_ms": rules.challenge_seconds * MILLISECONDS,
            "user_verification": "required"}


def sign_in(store: Store, rules: PasskeyConfig, credential: Any,
            account_allowed: Callable[[str], bool] = lambda _: True,
            now: datetime | None = None, purpose: str = PURPOSE) -> SignedIn:
    """The account a valid assertion signs in, or Refusal(REFUSED, cause). `account_allowed`
    is asked once the credential names its account and before any signature work: False (the
    account's failure budget is spent) refuses with LIMITED."""
    now = now or datetime.now(UTC)
    with store.ceremony() as work:
        def refuse(cause: str, account_id: str | None = None, charged: bool = True) -> Refusal:
            work.journal(now, "passkey_refused", account_id, cause)
            return Refusal(REFUSED, cause, account_id if charged else None)

        try:
            parts = _parts(credential)
        except ValueError as exc:
            raise refuse(f"malformed credential ({exc})") from None
        raw_id, client_data, auth_data_bytes, user_handle = parts
        try:
            client = json.loads(client_data)
            offered = unb64url(client.get("challenge"))
        except (ValueError, UnicodeDecodeError, AttributeError, binascii.Error):
            raise refuse("clientDataJSON is not readable") from None
        # Consumed first, whatever follows: a challenge is good for one attempt.
        bound = work.consume_challenge(offered, purpose, now.timestamp())
        if bound is None:
            raise refuse("challenge unknown, used or expired")
        if client.get("crossOrigin") not in (None, False) or "topOrigin" in client:
            raise refuse("cross-origin or embedded ceremony")
        key = work.passkey(raw_id)
        if key is None:
            raise refuse("unknown credential")
        if user_handle != key.user_handle:
            # Not charged to the account: a credential id alone must not let anyone spend
            # the owner's budget. Only a matching userHandle with a failed check counts.
            raise refuse("userHandle does not match the credential", key.account_id,
                         charged=False)
        if not account_allowed(key.account_id):
            work.journal(now, "passkey_refused", key.account_id, "account budget spent")
            raise Refusal(LIMITED, "account budget spent")
        account = work.account(key.account_id)
        if account is None or not account.active or account.role not in SIGNING_ROLES:
            raise refuse("account may not sign in", key.account_id)
        try:
            algorithm(key.public_key)
            flags = parse_authenticator_data(auth_data_bytes).flags
            if bool(flags.be) != key.backup_eligible:
                raise refuse("backup eligibility changed since registration", account.id)
            verified = verify_authentication_response(
                credential=credential, expected_challenge=offered, expected_rp_id=rules.rp_id,
                expected_origin=rules.origin, credential_public_key=key.public_key,
                credential_current_sign_count=key.sign_count, require_user_verification=True)
        except Refusal:
            raise
        except Exception as exc:  # noqa: BLE001 - any failure past consumption is a refusal
            # Anything the verifier raises (its own errors, or a TypeError/KeyError from a
            # malformed field it parses) must end as a refusal: an error that escaped the
            # ceremony would roll back the consumed challenge and make it redeemable again.
            raise refuse(f"assertion refused ({type(exc).__name__})", account.id) from None
        work.used_passkey(raw_id, verified.new_sign_count, now)
        work.end_recovery(account.id, now, "a passkey was used")
        work.journal(now, "passkey_signed_in" if purpose == PURPOSE else "passkey_proved",
                     account.id, "ok")
    return SignedIn(account, raw_id, *bound)


def _parts(credential: Any) -> tuple[bytes, bytes, bytes, bytes]:
    """rawId, clientDataJSON, authenticatorData and userHandle of a credential in the
    WebAuthn JSON form; ValueError naming what is missing."""
    if not isinstance(credential, dict) or credential.get("type") != "public-key":
        raise ValueError("not a public-key credential")
    response = credential.get("response")
    if not isinstance(response, dict):
        raise ValueError("no response")
    if credential.get("id") != credential.get("rawId"):
        raise ValueError("id and rawId differ")
    try:
        return (unb64url(credential.get("rawId")), unb64url(response.get("clientDataJSON")),
                unb64url(response.get("authenticatorData")),
                unb64url(response.get("userHandle")))
    except (ValueError, binascii.Error):
        raise ValueError("a field is not base64url") from None


def imported(row: dict[str, Any], account_ids: set[str]) -> Passkey:
    """One passkey of an export file (see `python -m tickr.auth import-passkeys`), checked; a
    ValueError names the first problem. Only passwordless-eligible login passkeys of a known
    account are imported."""
    if row.get("passwordless") is not True:
        raise ValueError("not a passwordless login passkey")
    account_id = row.get("account_id")
    if not isinstance(account_id, str) or account_id not in account_ids:
        raise ValueError("account not in this store")
    credential_id = unb64url(row.get("credential_id"))
    user_handle = unb64url(row.get("user_handle"))
    public_key = unb64url(row.get("public_key"))
    if not credential_id or not user_handle:
        raise ValueError("empty credential id or user handle")
    algorithm(public_key)
    count, eligible = row.get("sign_count"), row.get("backup_eligible")
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise ValueError("sign_count is not a whole number")
    if not isinstance(eligible, bool):
        raise ValueError("backup_eligible is not true or false")
    return Passkey(credential_id, account_id, user_handle, public_key, count, eligible)
