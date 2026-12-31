"""The step-up for live-on: a device key that needs Face ID or Touch ID, and one-use challenges.

At sign-in (POST /session) an app may send `step_up_key`: base64 of a P-256 public key in
X9.63 uncompressed form (65 bytes). The app creates it in the Secure Enclave with
biometry-only access; a public key does not prove that, so with `[api] step_up_attested_only` it
serves only once Apple attested that our app sent it (api/attest.py). The owner authorization file
stays the control that does not depend on either. The key is kept
with the device and replaced only by a new sign-in.

For live-on the app asks for a challenge (`ChallengeBook.issue`), signs `signed_text(...)` with
that key (ECDSA P-256 SHA-256, DER, base64) and sends both. `ChallengeBook.redeem` spends the
challenge once, whatever the outcome, and `verify` checks the signature. Only challenge
digests are kept. Nothing here turns live trading on: it only says whether the step-up holds.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

ALGORITHM = "ecdsa-p256-sha256"  # the one step-up algorithm (protocol name)
POINT_BYTES = 65  # X9.63 uncompressed P-256 point: 0x04 then X and Y (protocol constant)
UNCOMPRESSED = 0x04  # first byte of an uncompressed point (protocol constant)
PURPOSE = "tickr-live-on"  # first line of the signed text: a signature for nothing else
# First line of the text an app signs to see its devices' addresses and places once (POST
# /devices/places): a live-on signature never shows them, and one of these never turns live on.
PLACES_PURPOSE = "tickr-device-places"
# First line of the text an app signs to cancel its account's recovery
# (POST /signin/recovery/cancel).
RECOVERY_CANCEL_PURPOSE = "tickr-recovery-cancel"


class StepUpCause(StrEnum):
    """Why a step-up was refused (error-v1 causes in api/reasons.py)."""

    KEY_MISSING = "step_up_key_missing"
    EXPIRED = "step_up_expired"
    INVALID = "step_up_invalid"
    UNATTESTED = "step_up_unattested"


CAUSE_TEXT = {
    StepUpCause.KEY_MISSING: ("this device has no step-up key: sign in again on a device with "
                              "Face ID or Touch ID"),
    StepUpCause.EXPIRED: "the challenge expired or was used: ask for a new one",
    StepUpCause.INVALID: "the step-up signature does not verify",
    StepUpCause.UNATTESTED: ("Apple has not confirmed this device's step-up key: sign in again in "
                             "the app on an iPhone, an iPad or a Mac with macOS 27"),
}


class StepUpRefused(Exception):
    def __init__(self, cause: StepUpCause) -> None:
        super().__init__(CAUSE_TEXT[cause])
        self.cause = cause


class BadStepUpKey(ValueError):
    """A `step_up_key` that is not a base64 uncompressed P-256 point."""


@dataclass(frozen=True)
class DeviceKey:
    """A sign-in's step-up key: base64 of its point, and whether Apple attested it."""

    key: str
    attested: bool


def parse_key(text: str) -> bytes:
    """The 65 point bytes of a sign-in's `step_up_key`; BadStepUpKey for anything else."""
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise BadStepUpKey("step_up_key is not base64") from exc
    if len(raw) != POINT_BYTES or raw[0] != UNCOMPRESSED:
        raise BadStepUpKey("step_up_key is not an uncompressed P-256 point (65 bytes)")
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
    except ValueError as exc:
        raise BadStepUpKey("step_up_key is not a point on P-256") from exc
    return raw


def signed_text(challenge: str, environment: str, generation: int, account_digest: str,
                device: str) -> bytes:
    """The bytes the app signs: one line each, so no field can run into the next."""
    for part in (challenge, environment, account_digest, device):
        if not part or "\n" in part:
            raise StepUpRefused(StepUpCause.INVALID)
    return "\n".join((PURPOSE, challenge, environment, str(generation), account_digest,
                      device)).encode("utf-8")


def places_text(challenge: str) -> bytes:
    """The bytes the app signs to see its account's device places once."""
    return _purpose_text(PLACES_PURPOSE, challenge)


def recovery_cancel_text(challenge: str) -> bytes:
    """The bytes the app signs to cancel its account's open recovery."""
    return _purpose_text(RECOVERY_CANCEL_PURPOSE, challenge)


def _purpose_text(purpose: str, challenge: str) -> bytes:
    """The purpose, then the one-use challenge issued to this device (`ChallengeBook.redeem`
    checks whose it is)."""
    if not challenge or "\n" in challenge:
        raise StepUpRefused(StepUpCause.INVALID)
    return "\n".join((purpose, challenge)).encode("utf-8")


def verify(key: bytes, signature: str, text: bytes) -> None:
    """StepUpRefused(INVALID) unless `signature` (base64 DER) is `key`'s over `text`."""
    try:
        der = base64.b64decode(signature, validate=True)
        public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), key)
        public.verify(der, text, ec.ECDSA(hashes.SHA256()))
    except (binascii.Error, ValueError, InvalidSignature) as exc:
        raise StepUpRefused(StepUpCause.INVALID) from exc


@dataclass(frozen=True)
class Challenge:
    text: str  # base64url of random bytes, given to the app once and never kept
    expires_at: datetime


class ChallengeBook:
    """One-use challenges in memory: a restart voids every open one, which is the safe side
    (the app asks again). Each is bound to the device it was issued to."""

    def __init__(self, *, lifetime_seconds: int, challenge_bytes: int, max_open: int) -> None:
        for name, value in (("lifetime_seconds", lifetime_seconds),
                            ("challenge_bytes", challenge_bytes), ("max_open", max_open)):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive whole number")
        self._lifetime = timedelta(seconds=lifetime_seconds)
        self._bytes = challenge_bytes
        self._max_open = max_open
        self._open: dict[str, tuple[str, datetime]] = {}  # digest -> (device, expiry)
        self._lock = threading.Lock()

    def issue(self, device: str, now: datetime) -> Challenge:
        text = base64.urlsafe_b64encode(secrets.token_bytes(self._bytes)).decode("ascii")
        expires = now + self._lifetime
        with self._lock:
            self._open = {d: v for d, v in self._open.items() if v[1] > now}
            # One open challenge per device: a new one replaces it, so no device can pile
            # them up; the book as a whole is bounded too.
            self._open = {d: v for d, v in self._open.items() if v[0] != device}
            if len(self._open) >= self._max_open:
                oldest = min(self._open, key=lambda d: self._open[d][1])
                del self._open[oldest]
            self._open[_digest(text)] = (device, expires)
        return Challenge(text, expires)

    def void(self, device: str) -> None:
        """Drop `device`'s open challenge: its sign-in ended or was replaced."""
        with self._lock:
            self._open = {d: v for d, v in self._open.items() if v[0] != device}

    def redeem(self, text: str, device: str, now: datetime) -> None:
        """Spend `text` for `device`; StepUpRefused(EXPIRED) when it is unknown, used,
        expired or another device's. Spent even when the signature later fails."""
        with self._lock:
            entry = self._open.pop(_digest(text), None)
        if entry is None or entry[0] != device or entry[1] <= now:
            raise StepUpRefused(StepUpCause.EXPIRED)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
