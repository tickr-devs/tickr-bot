"""A stand-in for Apple's App Attest: its own root, and objects in Apple's shape signed under it."""

from __future__ import annotations

import base64
import hashlib
from datetime import datetime, timedelta

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from tickr.api import attest


def cbor(value) -> bytes:
    if isinstance(value, bool):
        raise TypeError("not used here")
    if isinstance(value, int):
        return _head(0, value) if value >= 0 else _head(1, -1 - value)
    if isinstance(value, bytes):
        return _head(2, len(value)) + value
    if isinstance(value, str):
        return _head(3, len(value.encode())) + value.encode()
    if isinstance(value, list):
        return _head(4, len(value)) + b"".join(map(cbor, value))
    return _head(5, len(value)) + b"".join(cbor(k) + cbor(v) for k, v in value.items())


def _head(kind: int, number: int) -> bytes:
    for low, limit, width in ((None, 24, 0), (24, 1 << 8, 1), (25, 1 << 16, 2)):
        if number < limit:
            return bytes([kind << 5 | (number if low is None else low)]) \
                + (number.to_bytes(width, "big") if width else b"")
    raise ValueError("too long")


def _wrapped(tag: int, octets: bytes) -> bytes:
    inner = bytes([0x04, len(octets)]) + octets
    tagged = bytes([0xA0 | tag, len(inner)]) + inner
    return bytes([0x30, len(tagged)]) + tagged


def _certificate(subject, key, issuer, signer, now, *extensions):
    def name(text):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)])
    made = (x509.CertificateBuilder().subject_name(name(subject)).issuer_name(name(issuer))
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=2)))
    for extension in extensions:
        made = made.add_extension(extension, critical=False)
    return made.sign(signer, hashes.SHA256())


class FakeApple:
    def __init__(self, now: datetime, ca: bool = True) -> None:
        self.now = now
        root = ec.generate_private_key(ec.SECP384R1())
        self._issuer = ec.generate_private_key(ec.SECP384R1())
        der = serialization.Encoding.DER
        yes = x509.BasicConstraints(ca=True, path_length=None)
        self.root = _certificate("root", root, "root", root, now, yes).public_bytes(
            serialization.Encoding.PEM)
        self._middle = _certificate(
            "middle", self._issuer, "root", root, now,
            x509.BasicConstraints(ca=ca, path_length=None)).public_bytes(der)

    def attest(self, data: bytes, app: str, *, environment: str = "appattestdevelop",
               counter: int = 0, mac: bytes | None = None, category: int | None = 3,
               extra: bytes = b"", fmt: str = "apple-appattest") -> dict[str, str]:
        """What the app sends: the key id and the object, for the hash of `data`."""
        key = ec.generate_private_key(ec.SECP256R1())
        point = key.public_key().public_bytes(serialization.Encoding.X962,
                                              serialization.PublicFormat.UncompressedPoint)
        key_id = hashlib.sha256(point).digest()
        cose = {1: 2, 3: -7, -1: 1, -2: point[1:33], -3: point[33:]}
        auth = (hashlib.sha256(app.encode()).digest() + b"\x40" + counter.to_bytes(4, "big")
                + attest.AAGUIDS[environment] + (32).to_bytes(2, "big") + key_id + cbor(cose))
        if category is not None:
            auth += cbor({attest.CATEGORY: category.to_bytes(4, "little")})
        auth += extra
        nonce = hashlib.sha256(auth + hashlib.sha256(data).digest()).digest()
        extensions = [x509.UnrecognizedExtension(attest.NONCE_OID, _wrapped(1, nonce))]
        if mac is not None:
            extensions.append(x509.UnrecognizedExtension(attest.ACCESS_OID, _wrapped(3, mac)))
        leaf = _certificate("leaf", key, "middle", self._issuer, self.now, *extensions)
        chain = [leaf.public_bytes(serialization.Encoding.DER), self._middle]
        made = cbor({"fmt": fmt, "attStmt": {"x5c": chain, "receipt": b"r"}, "authData": auth})
        return {"key_id": base64.b64encode(key_id).decode(),
                "object": base64.b64encode(made).decode()}
