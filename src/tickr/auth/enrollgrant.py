"""The operator's signed grant for the one enrollment of the trading API (`sync.enroll`).

An enrollment is never asked for by possession of the socket alone. The operator's machine
holds an Ed25519 key; its public half is `[sync] enroll_public_key` here. The flow is:

1. the API asks for a challenge on the enrollment socket (`sync.challenge`): 32 random bytes,
   stored as a SHA-256 digest with this deployment, recipient and an expiry
   `[sync] enroll_challenge_seconds` ahead, one pending per recipient;
2. the operator signs {"v", "purpose", "deployment", "recipient", "reservation", "challenge",
   "expires_at"} with that key (`sign`), after creating its create-only reservation record;
3. the API sends the grant; `check` proves the signature before reading a claim, then the
   claims against this deployment, recipient and the clock, and `sync.enroll` consumes the
   challenge in the transaction that records the enrollment.

The grant is not a secret: it names one pending challenge, so a second delivery, a replay after
the enrollment, or a store restored to before the challenge finds no pending challenge and is
refused. A grant's text is `base64url(payload) "." base64url(signature)`, the signature over the
exact payload bytes.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass
from datetime import datetime

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

GRANT_VERSION = 1  # the one payload layout this code reads (protocol constant)
PURPOSE = "tickr-auth-enroll"  # a grant for nothing else (protocol constant)
FIELDS = frozenset({"v", "purpose", "deployment", "recipient", "reservation", "challenge",
                    "expires_at"})
KEY_BYTES = 32  # an Ed25519 public key (RFC 8032), raw
SIGNATURE_BYTES = 64  # an Ed25519 signature (RFC 8032)
CHALLENGE_BYTES = 32  # random bytes of an enrollment challenge
RESERVATION = re.compile(r"[0-9a-f]{32}")  # the operator's reservation id (fullmatch)
MAX_GRANT_CHARS = 1024  # far above a real grant (~400); longer is refused unread

# Causes a grant is refused with (never with grant data).
BAD_GRANT = "bad_grant"  # not two base64url parts, a payload out of shape, or too long
BAD_SIGNATURE = "bad_signature"  # not signed by the configured operator key
WRONG_DEPLOYMENT = "wrong_deployment"
WRONG_RECIPIENT = "wrong_recipient"
GRANT_EXPIRED = "grant_expired"  # at or past its expiry, or one too far ahead


class GrantRefused(Exception):
    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


@dataclass(frozen=True)
class Grant:
    deployment: str
    recipient: str
    reservation: str
    challenge: bytes
    expires_at: int  # Unix seconds


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64url(text: str) -> bytes:
    if not isinstance(text, str) or not re.fullmatch(r"[A-Za-z0-9_-]*", text):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def load_public_key(text: str) -> Ed25519PublicKey:
    """`[sync] enroll_public_key`: standard base64 of the 32 raw key bytes; ValueError else."""
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("not base64") from None
    if len(raw) != KEY_BYTES:
        raise ValueError(f"not {KEY_BYTES} bytes")
    return Ed25519PublicKey.from_public_bytes(raw)


def sign(payload: dict[str, object], key: Ed25519PrivateKey) -> str:
    """The grant text of `payload` (the operator's side; tests use it too)."""
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
    return f"{b64url(body)}.{b64url(key.sign(body))}"


def check(text: object, key: Ed25519PublicKey, deployment: str, recipient: str,
          max_ahead_seconds: int, now: datetime) -> Grant:
    """The grant `text` carries, or GrantRefused with the first check that failed. No claim
    is read before the signature holds."""
    if not isinstance(text, str) or len(text) > MAX_GRANT_CHARS or text.count(".") != 1:
        raise GrantRefused(BAD_GRANT)
    body_part, signature_part = text.split(".")
    try:
        body, signature = unb64url(body_part), unb64url(signature_part)
    except (ValueError, binascii.Error):
        raise GrantRefused(BAD_GRANT) from None
    if len(signature) != SIGNATURE_BYTES:
        raise GrantRefused(BAD_GRANT)
    try:
        key.verify(signature, body)
    except InvalidSignature:
        raise GrantRefused(BAD_SIGNATURE) from None
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, ValueError):
        raise GrantRefused(BAD_GRANT) from None
    if not isinstance(payload, dict) or set(payload) != FIELDS \
            or type(payload["v"]) is not int or payload["v"] != GRANT_VERSION \
            or payload["purpose"] != PURPOSE \
            or not isinstance(payload["deployment"], str) \
            or not isinstance(payload["recipient"], str) \
            or not isinstance(payload["reservation"], str) \
            or not RESERVATION.fullmatch(payload["reservation"]) \
            or type(payload["expires_at"]) is not int:
        raise GrantRefused(BAD_GRANT)
    try:
        challenge = unb64url(payload["challenge"])
    except (ValueError, binascii.Error):
        raise GrantRefused(BAD_GRANT) from None
    if len(challenge) != CHALLENGE_BYTES:
        raise GrantRefused(BAD_GRANT)
    if payload["deployment"] != deployment:
        raise GrantRefused(WRONG_DEPLOYMENT)
    if payload["recipient"] != recipient:
        raise GrantRefused(WRONG_RECIPIENT)
    current = int(now.timestamp())
    if not current < payload["expires_at"] <= current + max_ahead_seconds:
        raise GrantRefused(GRANT_EXPIRED)
    return Grant(deployment, recipient, payload["reservation"], challenge,
                 payload["expires_at"])
