"""Password sign-in with a TOTP second step, and the factor changes behind a fresh passkey proof.

Sign-in: `password_sign_in` checks the address and password and, whatever the result, answers
the same way on failure (`password_refused`); on success it opens a pending sign-in (a random
token kept as a digest, `[pending] seconds`, bound to the account). `totp_sign_in` finishes it
with a code: `[pending] max_attempts` wrong codes void it, and an accepted code raises the
account's last TOTP step in the same transaction, so a code never works twice. Only then does
the caller get the account for a grant: a password alone never yields one.

Factor changes need a passkey assertion made for that one change (challenge purpose
"password-set", "totp-enroll" or "passkey-register"), in the same request: `set_password`
(length rule and breach check), TOTP enrolment (`totp_enroll_start` seals a new secret into a
pending enrolment, `totp_enroll_confirm` stores it once a code from it is right) and passkey
registration. The exceptions are a forgotten password (`reset`), which needs the emailed link and a
TOTP code, and a self-service recovery (`selfrecovery`), which needs the emailed link and a wait
during which any old factor stops it. An emailed link, a recovery code or a password alone never
authorises a change. Each change is journaled.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import webauthn
from webauthn.helpers.cose import COSEAlgorithmIdentifier
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    CredentialDeviceType,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from tickr.auth import passkey, totp
from tickr.auth.config import AuthConfig
from tickr.auth.passkey import SignedIn
from tickr.auth.password import BreachUnknown, Passwords
from tickr.auth.secretbox import SecretBox, Unsealed
from tickr.auth.store import Account, Passkey, Refusal, Store

PASSWORD_REFUSED = "password_refused"
CODE_REFUSED = "code_refused"
PENDING_TOKEN_BYTES = 32
SIGN_IN = "password-sign-in"  # pending kinds
ENROLL = "totp-enroll"
ENROLL_MISSING = "totp-enroll-missing"  # opened by a setup token (tickr.auth.accountsetup)
TOTP_PURPOSE = "totp"  # secretbox purpose of a stored or enrolling TOTP secret


@dataclass
class Factors:
    cfg: AuthConfig
    store: Store
    passwords: Passwords
    box: SecretBox

    def password_sign_in(self, email: object, password: object,
                         now: datetime | None = None,
                         address_allowed: Callable[[str], bool] = lambda _: True,
                         client: str = "") -> str:
        """`address_allowed` is asked with `email_key(email)` before any hashing: False (that
        address's failure budget is spent) refuses with LIMITED, for known and unknown
        addresses alike. `client` (the app or site the sign-in is for) is kept with the
        pending sign-in and is the only client its grant can be for."""
        now = now or datetime.now(UTC)
        address = email.strip() if isinstance(email, str) else ""
        given = password if isinstance(password, str) else ""
        if not address_allowed(email_key(address)):
            raise Refusal(passkey.LIMITED, "address budget spent")
        with self.store.ceremony() as work:
            account = work.account_by_email(address) if address else None
            stored = work.password_hash(account.id) if account else None
        ok = self.passwords.verify(stored, given)  # outside the write lock: hashing is slow
        with self.store.ceremony() as work:
            if ok and account is not None and current(work, account.id,
                                                      account.security_version) is None:
                # The password or the account changed while it was being checked.
                ok = False
            if not ok or account is None or not account.active \
                    or account.role not in passkey.SIGNING_ROLES:
                work.journal(now, "password_refused", account.id if account else None,
                             "wrong address or password" if not ok else "account may not sign in")
                raise Refusal(PASSWORD_REFUSED, "password refused", email_key(address))
            token = self._pending(work, account.id, SIGN_IN, client.encode("ascii"), now,
                                  account.security_version)
            work.journal(now, "password_accepted", account.id, "second step pending")
        return token

    def totp_sign_in(self, token: object, given: object, now: datetime | None = None,
                     account_allowed: Callable[[str], bool] = lambda _: True) -> SignedIn:
        """The account and the client the pending sign-in was started for."""
        now = now or datetime.now(UTC)
        with self.store.ceremony() as work:
            account, bound = self.code_step(work, SIGN_IN, token, given, now, account_allowed,
                                            self.cfg.pending.max_attempts)
            work.journal(now, "totp_signed_in", account.id, "ok")
        return SignedIn(account, b"", (bound or b"").decode("ascii"))

    def code_step(self, work: Any, kind: str, token: object, given: object, now: datetime,
                  account_allowed: Callable[[str], bool], max_wrong: int,
                  gone: str = CODE_REFUSED) -> tuple[Account, bytes | None]:
        """Spend the pending ceremony of `kind` for a right, unused TOTP code: its account and
        data. `gone` is the refusal when the ceremony is not there (unknown, expired, ended by a
        change, or by this the last of `max_wrong` wrong codes)."""
        raw = token_of(token)
        found = work.pending(raw, kind, now.timestamp()) if raw else None
        if found is None:
            work.journal(now, "totp_refused", None, f"no such pending {kind}")
            raise Refusal(gone, "no pending sign-in")
        account_id, bound, attempts, version = found
        if not account_allowed(account_id):
            raise Refusal(passkey.LIMITED, "account budget spent")
        stored = work.totp(account_id)
        step = None
        if stored is not None:
            try:
                secret = self.box.open(stored[0], account_id, TOTP_PURPOSE)
            except Unsealed:
                work.journal(now, "totp_refused", account_id, "secret does not open")
                raise Refusal(CODE_REFUSED, "secret does not open", account_id) from None
            step = totp.matching_step(secret, given, now.timestamp(), stored[1], self.cfg.totp)
        if step is None:
            work.pending_attempt(raw)
            last = attempts + 1 >= max_wrong
            if last:
                work.end_pending(raw)
            work.journal(now, "totp_refused", account_id,
                         "no TOTP enrolled" if stored is None else "wrong or reused code")
            raise Refusal(gone if last else CODE_REFUSED, "code refused", account_id)
        work.end_pending(raw)
        account = current(work, account_id, version)
        if account is None:
            work.journal(now, "totp_refused", account_id, "account changed or may not sign in")
            raise Refusal(gone, "account may not sign in", account_id)
        work.used_totp_step(account_id, step)
        work.end_recovery(account_id, now, "an authenticator code was used")
        return account, bound

    def set_password(self, proof: Any, new: object, now: datetime | None = None) -> str:
        """Set or replace the password of the proving account; its id."""
        now = now or datetime.now(UTC)
        problem = self.passwords.acceptable(new)
        if problem is not None:
            raise Refusal(problem, problem)
        signed = passkey.sign_in(self.store, self.cfg.passkey, proof, now=now,
                                 purpose=passkey.PROOF_PASSWORD)
        hashed, note = self.new_hash(new, signed.account.id, now)
        with self.store.ceremony() as work:
            proved(work, signed.account, now)
            work.set_password(signed.account.id, hashed, now)
            work.advance(signed.account.id, "password_set", now)
            work.journal(now, "password_set", signed.account.id, note)
        return signed.account.id

    def new_hash(self, new: str, account_id: str, now: datetime) -> tuple[str, str]:
        """The hash of an acceptable new password that is in no known breach, and the breach
        check's note for the journal; outside the write lock, since both are slow."""
        try:
            breached, note = self.passwords.breached(new), "breach check passed"
        except BreachUnknown as exc:
            breached, note = False, f"breach check unavailable ({exc.cause})"
        if breached:
            with self.store.ceremony() as work:
                work.journal(now, "password_refused_breached", account_id, "breached")
            raise Refusal("password_breached", "breached", account_id)
        return self.passwords.hash(new), note

    def totp_enroll_start(self, proof: Any, now: datetime | None = None) -> dict[str, Any]:
        now = now or datetime.now(UTC)
        signed = passkey.sign_in(self.store, self.cfg.passkey, proof, now=now,
                                 purpose=passkey.PROOF_TOTP)
        secret = secrets.token_bytes(self.cfg.totp.secret_bytes)
        with self.store.ceremony() as work:
            proved(work, signed.account, now)
            return self.enrolment(work, signed.account, secret, now)

    def enrolment(self, work: Any, account: Account, secret: bytes, now: datetime,
                  kind: str = ENROLL) -> dict[str, Any]:
        """Open a pending TOTP enrolment of `secret` for an account whose right to enrol was
        just checked, and what its authenticator app needs."""
        sealed = self.box.seal(secret, account.id, TOTP_PURPOSE)
        token = self._pending(work, account.id, kind, sealed, now, account.security_version)
        work.journal(now, "totp_enroll_started", account.id, "ok")
        return {"enrollment": token, "secret": totp.base32(secret),
                "uri": totp.uri(secret, account.email, self.cfg.totp),
                "expires_in": self.cfg.pending.seconds}

    def totp_enroll_confirm(self, token: object, given: object,
                            now: datetime | None = None) -> str | None:
        """Store the enrolment's secret once its first code is right. The account whose sign-ins
        that ended; None when it ended none (a setup, or the first TOTP of one without)."""
        now = now or datetime.now(UTC)
        raw = token_of(token)
        with self.store.ceremony() as work:
            changed = work.pending(raw, ENROLL, now.timestamp()) if raw else None
            found = changed or (work.pending(raw, ENROLL_MISSING, now.timestamp()) if raw else None)
            if found is None:
                raise Refusal(CODE_REFUSED, "no pending enrolment")
            account_id, sealed, attempts, version = found
            account = current(work, account_id, version)
            # Outside a setup only the first TOTP comes without ending the sign-ins.
            if account is None or not (changed or account.setup_required
                                       or work.totp(account_id) is None):
                work.end_pending(raw)
                work.journal(now, "totp_enroll_refused", account_id, "account changed")
                raise Refusal(CODE_REFUSED, "account changed", account_id)
            try:
                secret = self.box.open(sealed, account_id, TOTP_PURPOSE)
            except Unsealed:
                # Sealed with a data key since dropped: the enrolment cannot finish.
                work.end_pending(raw)
                work.journal(now, "totp_enroll_refused", account_id, "secret does not open")
                raise Refusal(CODE_REFUSED, "secret does not open", account_id) from None
            step = totp.matching_step(secret, given, now.timestamp(), -1, self.cfg.totp)
            if step is None:
                work.pending_attempt(raw)
                if attempts + 1 >= self.cfg.pending.max_attempts:
                    work.end_pending(raw)
                work.journal(now, "totp_enroll_refused", account_id, "wrong code")
                raise Refusal(CODE_REFUSED, "code refused", account_id)
            work.set_totp(account_id, sealed, step, now)
            work.end_pending(raw)
            ends = changed and not account.setup_required  # else nothing to end (accountsetup)
            if ends:
                work.advance(account_id, "totp_reset", now)
            work.journal(now, "totp_enrolled", account_id, "ok")
        return account_id if ends else None

    def _pending(self, work: Any, account_id: str, kind: str, data: bytes | None,
                 now: datetime, version: int) -> str:
        total, mine = work.waiting_pending(now.timestamp(), account_id)
        if mine >= self.cfg.pending.max_per_account:
            raise Refusal(passkey.LIMITED, "this account holds its pending sign-ins")
        if total >= self.cfg.pending.max_waiting:
            raise Refusal(passkey.BUSY, "too many pending sign-ins")
        token = secrets.token_bytes(PENDING_TOKEN_BYTES)
        work.add_pending(token, account_id, kind, data,
                         now.timestamp() + self.cfg.pending.seconds, version)
        return passkey.b64url(token)


def current(work: Any, account_id: str, version: int) -> Account | None:
    """The account when it is still active, may sign in and is at the security version a
    ceremony started at; None otherwise (something changed since, so nothing started before it
    may finish)."""
    account = work.account(account_id)
    if account is None or not account.active or account.role not in passkey.SIGNING_ROLES \
            or account.security_version != version:
        return None
    return account


def proved(work: Any, account: Account, now: datetime) -> None:
    """Refuse a change whose passkey proof was made at another security version (a change
    landed between the proof and this commit)."""
    if current(work, account.id, account.security_version) is None:
        work.journal(now, "proof_refused", account.id, "account changed since the proof")
        raise Refusal(passkey.REFUSED, "account changed since the proof", account.id)


def email_key(email: str) -> str:
    """The budget key of a typed address (case and outer spaces ignored), the same for an
    address with or without an account, so the budget does not show which have one."""
    return "email:" + hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()


def token_of(value: object) -> bytes | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        raw = passkey.unb64url(value)
    except ValueError:
        return None
    return raw if len(raw) == PENDING_TOKEN_BYTES else None


REGISTER = "passkey-register"  # pending kind of a passkey registration
RP_NAME = "tickr.bot"  # shown by the passkey sheet when a passkey is created


def creation_options(cfg: AuthConfig, account: Account, handle: bytes, challenge: bytes,
                     exclude: list[bytes]) -> dict[str, Any]:
    """WebAuthn creation options: a discoverable credential with user verification, ES256 or
    RS256, the account's own user handle, its existing credentials excluded."""
    options = webauthn.generate_registration_options(
        rp_id=cfg.passkey.rp_id, rp_name=RP_NAME, user_name=account.email,
        user_id=handle, challenge=challenge, timeout=cfg.pending.seconds * passkey.MILLISECONDS,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=c) for c in exclude],
        supported_pub_key_algs=[COSEAlgorithmIdentifier(a)
                                for a in sorted(passkey.ALLOWED_ALGORITHMS)])
    return json.loads(webauthn.options_to_json(options))


def register_start(factors: Factors, proof: Any, now: datetime | None = None) -> dict[str, Any]:
    """Options for creating one more passkey on the proving account (after a fresh passkey
    proof): the account's user handle, its existing credentials excluded, a discoverable
    credential with user verification, ES256 or RS256."""
    now = now or datetime.now(UTC)
    cfg = factors.cfg
    signed = passkey.sign_in(factors.store, cfg.passkey, proof, now=now,
                             purpose=passkey.PROOF_REGISTER)
    with factors.store.ceremony() as work:
        keys = work.passkeys_of(signed.account.id)
        handle = work.user_handle(signed.account.id)
        if handle is None:  # its passkeys disagree on the handle: resolve that first
            work.journal(now, "passkey_register_refused", signed.account.id, "no stable handle")
            raise Refusal(passkey.REFUSED, "no stable user handle", signed.account.id)
        challenge = secrets.token_bytes(cfg.passkey.challenge_bytes)
        # The proving credential is kept with the challenge: removing it ends the registration.
        proved(work, signed.account, now)
        token = factors._pending(work, signed.account.id, REGISTER,
                                 _registration_data(challenge, signed.credential_id), now,
                                 signed.account.security_version)
        work.journal(now, "passkey_register_started", signed.account.id, "ok")
    options = creation_options(cfg, signed.account, handle, challenge,
                               [k.credential_id for k in keys])
    return {"registration": token, "options": options}


def register_finish(factors: Factors, token: object, credential: Any,
                    now: datetime | None = None, system: str = "") -> None:
    now = now or datetime.now(UTC)
    cfg = factors.cfg
    raw = token_of(token)
    with factors.store.ceremony() as work:
        found = work.pending(raw, REGISTER, now.timestamp()) if raw else None
        if found is None:
            raise Refusal(passkey.REFUSED, "no pending registration")
        account_id, data, _, version = found
        work.end_pending(raw)  # one attempt per registration
        challenge, prover = _registration_parts(data)
        proving = work.passkey(prover)
        if proving is None or proving.account_id != account_id:
            work.journal(now, "passkey_register_refused", account_id, "proving passkey removed")
            raise Refusal(passkey.REFUSED, "proving passkey removed", account_id)
        if current(work, account_id, version) is None:
            work.journal(now, "passkey_register_refused", account_id, "account may not sign in")
            raise Refusal(passkey.REFUSED, "account may not sign in", account_id)
        added(work, cfg, account_id, work.user_handle(account_id) or b"", challenge, credential,
              now, system)
        work.journal(now, "passkey_registered", account_id, "ok")


def added(work: Any, cfg: AuthConfig, account_id: str, handle: bytes, challenge: bytes,
          credential: Any, now: datetime, system: str = "") -> None:
    """Verify a new passkey's creation and store it under `handle`."""
    key = verified(work, cfg, account_id, handle, challenge, credential, now)
    work.add_passkey(replace(key, system=system), now)


def verified(work: Any, cfg: AuthConfig, account_id: str, handle: bytes, challenge: bytes,
             credential: Any, now: datetime) -> Passkey:
    """The new passkey a creation made, checked (this challenge, rp and origin, user
    verification, an allowed algorithm, not cross-origin or embedded, not stored yet); any
    failure is one journaled refusal."""
    try:
        client = json.loads(passkey.unb64url(credential["response"]["clientDataJSON"]))
        if client.get("crossOrigin") not in (None, False) or "topOrigin" in client:
            raise ValueError("cross-origin or embedded ceremony")
        made = webauthn.verify_registration_response(
            credential=credential, expected_challenge=challenge,
            expected_rp_id=cfg.passkey.rp_id, expected_origin=cfg.passkey.origin,
            require_user_verification=True,
            supported_pub_key_algs=[COSEAlgorithmIdentifier(a)
                                    for a in sorted(passkey.ALLOWED_ALGORITHMS)])
    except Exception as exc:  # noqa: BLE001 - every failure is one refusal, committed
        work.journal(now, "passkey_register_refused", account_id, type(exc).__name__)
        raise Refusal(passkey.REFUSED, "registration refused", account_id) from None
    if work.passkey(made.credential_id) is not None:
        work.journal(now, "passkey_register_refused", account_id, "credential exists")
        raise Refusal(passkey.REFUSED, "credential exists", account_id)
    eligible = made.credential_device_type == CredentialDeviceType.MULTI_DEVICE
    return Passkey(made.credential_id, account_id, handle, made.credential_public_key,
                   made.sign_count, eligible)


def _registration_data(challenge: bytes, prover: bytes) -> bytes:
    """The pending registration's data: challenge length (one byte), challenge, then the id
    of the passkey that proved the account."""
    return bytes([len(challenge)]) + challenge + prover


def _registration_parts(data: bytes | None) -> tuple[bytes, bytes]:
    if not data:
        return b"", b""
    size = data[0]
    return data[1:1 + size], data[1 + size:]
