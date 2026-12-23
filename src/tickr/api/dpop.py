"""Proof that a request comes from the device holding a private key: DPoP (RFC 9449).

An app that signs in with a proof (POST /session) gets a refresh token bound to the key in it,
which the app keeps in the Secure Enclave. Each later refresh carries a new proof by that key.
The token alone then buys nothing, so it need not be replaced at each refresh, and an answer
lost on its way costs the device nothing: it asks again with a new proof (RFC 9700, 4.14.2,
allows a bound refresh token or rotation for a public client).

A proof is one compact JWT in the `DPoP` header: ES256, its public key in the header, and the
method, the address, a random id (`jti`) and the server's nonce in the claims. The nonce is the
server's time and a MAC under a key made at each start, so the device's clock is never used and
a restart voids every proof made before it. Each proof is taken once. Nothing here is stored,
and no proof, nonce or id is ever logged.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

HEADER = "DPoP"  # the request header with the proof (RFC 9449, 4.1)
NONCE_HEADER = "DPoP-Nonce"  # the answer's header with a nonce to sign (RFC 9449, 8)
TYPE = "dpop+jwt"  # the JWT's `typ` (RFC 9449, 4.2)
ALGORITHM = "ES256"  # the one algorithm: ECDSA P-256 SHA-256, what the Secure Enclave signs
COORDINATE_BYTES = 32  # X, Y, r and s of P-256, each (RFC 7518, 3.4 and 6.2.1)
UNCOMPRESSED = b"\x04"  # first byte of an uncompressed X9.63 point (protocol constant)
MAC_KEY_BYTES = 32  # the nonce key: as long as SHA-256's output (RFC 2104)
MAX_PROOF_CHARS = 2048  # a proof of this shape takes about 500; a longer header is no proof
JTI = re.compile(r"^[A-Za-z0-9_-]{16,128}$")  # base64url of at least 96 random bits
BASE64URL = re.compile(r"^[A-Za-z0-9_-]+$")  # no padding, as in every JWT part (RFC 7515)
SEPARATOR = "."  # between the parts of a JWT, and the time and MAC of a nonce
PRIVATE_FIELD = "d"  # the private half of an EC key in a JWK: never sent (RFC 9449, 4.3)


class BadProof(Exception):
    """A proof that is not one valid DPoP JWT for this request, with its one cause."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


class NonceNeeded(Exception):
    """A valid signature without a current nonce: sign again over `nonce`."""

    def __init__(self, nonce: str) -> None:
        super().__init__("sign the nonce in the DPoP-Nonce header")
        self.nonce = nonce


@dataclass(frozen=True)
class Proof:
    """A verified proof: who signed it, and what makes it single-use."""

    key: str  # base64 of the signer's public key, an uncompressed P-256 point
    jti: str
    issued: int  # the nonce's time, whole seconds since the epoch


class ProofBook:
    """Checks proofs, makes nonces and takes each proof once; one per API process."""

    def __init__(self, *, origin: str, nonce_seconds: int) -> None:
        self._origin = origin
        self._lifetime = nonce_seconds
        self._mac_key = secrets.token_bytes(MAC_KEY_BYTES)
        self._taken: dict[bytes, int] = {}  # digest of a taken proof's key and id -> its time
        self._latest = 0  # the latest time seen: a clock set back never revives a nonce
        self._lock = threading.Lock()

    def nonce(self, now: datetime) -> str:
        seconds = str(self._time(now))
        return f"{seconds}{SEPARATOR}{self._mac(seconds)}"

    def check(self, headers: Sequence[str], method: str, path: str,
              now: datetime) -> Proof | None:
        """The verified proof in the request's `DPoP` headers, or None without one. Raises
        BadProof, or NonceNeeded when only the nonce is missing, foreign or old."""
        if not headers:
            return None
        if len(headers) > 1:
            raise BadProof("more than one DPoP header")
        key, claims = _verified(headers[0])
        if claims.get("htm") != method:
            raise BadProof("the proof is for another method")
        if claims.get("htu") != self._origin + path:
            raise BadProof("the proof is for another address")
        jti = claims.get("jti")
        if not isinstance(jti, str) or not JTI.match(jti):
            raise BadProof("the proof has no usable jti")
        if type(claims.get("iat")) is not int:  # required by the RFC; the nonce tells the time
            raise BadProof("the proof has no iat")
        issued = self._issued(claims.get("nonce"), now)
        if issued is None:
            raise NonceNeeded(self.nonce(now))
        return Proof(key, jti, issued)

    def take(self, proof: Proof, now: datetime) -> bool:
        """Use `proof` up; False when it was used before. No stranger can fill the memory:
        a refresh calls this once the token is known to be bound to the proof's key, and a sign-in
        once its grant holds, which it then spends."""
        mark = hashlib.sha256(f"{proof.key}{SEPARATOR}{proof.jti}".encode()).digest()
        time = self._time(now)
        with self._lock:
            self._taken = {m: t for m, t in self._taken.items() if self._current(t, time)}
            if mark in self._taken:
                return False
            self._taken[mark] = proof.issued
            return True

    def _time(self, now: datetime) -> int:
        """`now` in whole seconds since the epoch, never before a time seen earlier: else a clock
        set forward and back would forget a taken proof whose nonce is current again."""
        with self._lock:
            self._latest = max(self._latest, int(now.timestamp()))
            return self._latest

    def _current(self, issued: int, time: int) -> bool:
        return time - issued < self._lifetime

    def _issued(self, nonce: object, now: datetime) -> int | None:
        """The time of a nonce this process made that is still current, else None."""
        if not isinstance(nonce, str) or not nonce.isascii():
            return None
        seconds, _, mac = nonce.partition(SEPARATOR)
        if not hmac.compare_digest(mac, self._mac(seconds)):
            return None
        issued = int(seconds)  # this process wrote it: the MAC holds
        return issued if self._current(issued, self._time(now)) else None

    def _mac(self, seconds: str) -> str:
        return _encode(hmac.digest(self._mac_key, seconds.encode(), "sha256"))


def _verified(token: str) -> tuple[str, dict[str, Any]]:
    """The signer's public key and the claims of a proof whose signature holds."""
    parts = token.split(SEPARATOR)
    if len(token) > MAX_PROOF_CHARS or len(parts) != 3:
        raise BadProof("the DPoP header is not one JWT")
    header, claims = _object(parts[0]), _object(parts[1])
    if header.get("typ") != TYPE or header.get("alg") != ALGORITHM:
        raise BadProof(f"the proof must be {TYPE} signed with {ALGORITHM}")
    jwk = header.get("jwk")
    if not isinstance(jwk, dict) or jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
        raise BadProof("the proof carries no P-256 public key")
    if PRIVATE_FIELD in jwk:
        raise BadProof("the proof carries a private key")
    point = UNCOMPRESSED + _coordinate(jwk.get("x")) + _coordinate(jwk.get("y"))
    signature = _decode(parts[2])
    if len(signature) != 2 * COORDINATE_BYTES:
        raise BadProof("the proof's signature has the wrong length")
    der = encode_dss_signature(int.from_bytes(signature[:COORDINATE_BYTES]),
                               int.from_bytes(signature[COORDINATE_BYTES:]))
    try:
        public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
        public.verify(der, f"{parts[0]}{SEPARATOR}{parts[1]}".encode(), ec.ECDSA(hashes.SHA256()))
    except (ValueError, InvalidSignature) as exc:
        raise BadProof("the proof's signature does not verify") from exc
    return base64.b64encode(point).decode("ascii"), claims


def _coordinate(value: object) -> bytes:
    raw = _decode(value)
    if len(raw) != COORDINATE_BYTES:
        raise BadProof("the proof carries no P-256 public key")
    return raw


def _object(part: str) -> dict[str, Any]:
    try:
        value = json.loads(_decode(part))
    except (ValueError, RecursionError) as exc:
        raise BadProof("the DPoP header is not one JWT") from exc
    if not isinstance(value, dict):
        raise BadProof("the DPoP header is not one JWT")
    return value


def _decode(part: object) -> bytes:
    if not isinstance(part, str) or not BASE64URL.match(part):
        raise BadProof("the DPoP header is not one JWT")
    try:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    except (binascii.Error, ValueError) as exc:
        raise BadProof("the DPoP header is not one JWT") from exc


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
