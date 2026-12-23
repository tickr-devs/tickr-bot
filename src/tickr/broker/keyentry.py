"""The sealed form a broker key travels in from the site to the credentials worker
(docs/broker-keys.md). The page encrypts the key pair to the worker's public key, so the API
that relays it, which the internet can reach, never sees it.

RSA-OAEP with SHA-256, which every browser's WebCrypto has. The OAEP label holds the owner, the
environment and the key generation the owner saw, so an envelope opens only for the change it was
made for. Sealing proves nothing about who sealed it (the public key is public): the worker opens
an envelope only for a broker grant that names its digest (`api/brokergrant.py`).

`broker/keyprocess.py` holds the private key once it runs. No refusal carries any part of the
content.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from tickr.broker.enrollment import Candidate, EnrollmentRefused

CONTEXT = "tickr-broker-key/v1"  # first line of the label: an envelope means nothing else
FIELDS = frozenset({"app_key", "app_secret"})  # exactly what an envelope holds
PUBLIC_EXPONENT = 65537  # the usual RSA exponent (FIPS 186-5)
MIN_KEY_BITS = 3072  # smallest RSA key taken (NIST SP 800-57: 128-bit strength)


class EnvelopeRefused(Exception):
    """An envelope or a key this module will not use; `cause` never holds any of its content."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


def label(owner: str, environment: str, generation: int | None) -> bytes:
    """The OAEP label. `generation`: the active one the owner saw; None for the first key."""
    if not owner or not environment or "\n" in owner + environment:
        raise EnvelopeRefused("the owner or the environment cannot be sealed for")
    seen = "none" if generation is None else str(generation)
    return "\n".join((CONTEXT, owner, environment, seen)).encode()


def digest(envelope: str) -> str:
    """What a broker grant names an envelope by: base64url SHA-256 of its text, no padding."""
    return base64.urlsafe_b64encode(hashlib.sha256(envelope.encode()).digest()) \
        .rstrip(b"=").decode("ascii")


def _oaep(context: bytes) -> padding.OAEP:
    return padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(),
                        label=context)


def new_private_key() -> bytes:
    """A new key for the worker, as `Opener` takes it (PKCS#8 PEM)."""
    return rsa.generate_private_key(public_exponent=PUBLIC_EXPONENT, key_size=MIN_KEY_BITS) \
        .private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                       serialization.NoEncryption())


class Opener:
    """The worker's private key. repr shows nothing of it."""

    def __init__(self, private_pem: bytes) -> None:
        try:
            key = serialization.load_pem_private_key(private_pem, password=None)
        except (ValueError, TypeError, UnsupportedAlgorithm):
            raise EnvelopeRefused("the worker's key is not a readable private key") from None
        if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < MIN_KEY_BITS:
            raise EnvelopeRefused(f"the worker's key is not RSA of {MIN_KEY_BITS} bits or more")
        self._key = key

    def public_key(self) -> str:
        """The public half as the site pins it: base64 of the SPKI DER."""
        return base64.b64encode(self._key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)).decode("ascii")

    def open(self, envelope: str, granted_digest: str, owner: str, environment: str,
             generation: int | None) -> Candidate:
        """The key pair in `envelope`, if the grant names this envelope and it was sealed for
        this owner, environment and generation."""
        try:  # first: only ASCII passes, so the digest below can always be taken
            sealed = base64.b64decode(envelope, validate=True)
        except (binascii.Error, ValueError):
            raise EnvelopeRefused("the envelope is not base64") from None
        if digest(envelope) != granted_digest:
            raise EnvelopeRefused("the grant is for another envelope")
        content = self._content(sealed, label(owner, environment, generation))
        if content is None:  # not for this key or label, or not JSON: one cause, no detail
            raise EnvelopeRefused("the envelope cannot be opened for this change")
        if not isinstance(content, dict) or set(content) != FIELDS \
                or not all(isinstance(value, str) for value in content.values()):
            raise EnvelopeRefused("the envelope does not hold a key pair")
        try:
            return Candidate(content["app_key"], content["app_secret"])
        except EnrollmentRefused as refused:
            raise EnvelopeRefused(refused.cause) from None

    def _content(self, sealed: bytes, context: bytes) -> object:
        """The JSON inside, or None. It returns instead of raising because a parser's error holds
        the text it failed on, and a refusal raised while handling it would keep that error, the
        key included, as its `__context__`."""
        try:
            return json.loads(self._key.decrypt(sealed, _oaep(context)))
        except ValueError:
            return None
