"""Apple's word that a step-up key was sent by our own app on a real device (App Attest).

A public key does not say where its private half lives. Our app makes the step-up key in the Secure
Enclave, usable only after Face ID or Touch ID, so what has to be proven is that our app sent it:
at sign-in the app has Apple attest a second key of its own over the hash of `client_data`, which
names the step-up key and the sign-in's grant. A grant is signed for one sign-in and redeemed
once, so it is the one-time challenge Apple asks for, and an attestation serves no other sign-in.

`check` follows Apple's "Validating apps that connect to your server": the certificate chain up to
Apple's App Attest root, the nonce, the key id, the app id, an unused counter, the environment and
how the app was signed; on a Mac also that the system runs with its full protections. Nothing is
asked of Apple here and nothing is kept but the answer.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization

PURPOSE = "tickr-step-up-key/v1"  # first line of the attested text
FORMAT = "apple-appattest"
# https://www.apple.com/certificateauthority/Apple_App_Attestation_Root_CA.pem, until 2045
APPLE_ROOT = b"""-----BEGIN CERTIFICATE-----
MIICITCCAaegAwIBAgIQC/O+DvHN0uD7jG5yH2IXmDAKBggqhkjOPQQDAzBSMSYw
JAYDVQQDDB1BcHBsZSBBcHAgQXR0ZXN0YXRpb24gUm9vdCBDQTETMBEGA1UECgwK
QXBwbGUgSW5jLjETMBEGA1UECAwKQ2FsaWZvcm5pYTAeFw0yMDAzMTgxODMyNTNa
Fw00NTAzMTUwMDAwMDBaMFIxJjAkBgNVBAMMHUFwcGxlIEFwcCBBdHRlc3RhdGlv
biBSb290IENBMRMwEQYDVQQKDApBcHBsZSBJbmMuMRMwEQYDVQQIDApDYWxpZm9y
bmlhMHYwEAYHKoZIzj0CAQYFK4EEACIDYgAERTHhmLW07ATaFQIEVwTtT4dyctdh
NbJhFs/Ii2FdCgAHGbpphY3+d8qjuDngIN3WVhQUBHAoMeQ/cLiP1sOUtgjqK9au
Yen1mMEvRq9Sk3Jm5X8U62H+xTD3FE9TgS41o0IwQDAPBgNVHRMBAf8EBTADAQH/
MB0GA1UdDgQWBBSskRBTM72+aEH/pwyp5frq5eWKoTAOBgNVHQ8BAf8EBAMCAQYw
CgYIKoZIzj0EAwMDaAAwZQIwQgFGnByvsiVbpTKwSga0kP0e8EeDS4+sQmTvb7vn
53O5+FRXgeLhpJ06ysC5PrOyAjEAp5U4xDgEgllF7En3VcE3iexZZtKeYnpqtijV
oyFraWVIyd/dganmrduC1bmTBGwD
-----END CERTIFICATE-----
"""
NONCE_OID = x509.ObjectIdentifier("1.2.840.113635.100.8.2")
ACCESS_OID = x509.ObjectIdentifier("1.2.840.113635.100.8.6")
# Apple's one value for a Mac with System Integrity Protection and full security.
MAC_ACCESS = base64.b64decode("MEAMAjExMDowCQwCb2uhAwEB/zAJDAJvYaEDAQH/MAsMBG9kZWyhAwEB/zAV"
                              "DARvc2duoAYMBHJzZWMwBaYDAgEB")
# aaguid of each App Attest environment, its name filled up with zero bytes: a build signed for
# development, or a distributed one.
AAGUIDS = {name: name.encode("ascii").ljust(16, b"\0")
           for name in ("appattestdevelop", "appattest")}
# authData (Web Authentication): app id hash, flags, counter, aaguid, key id length, key id, the
# COSE key, then the extensions, which newer systems add without setting their flag.
RP_END, FLAGS_END, COUNTER_END, AAGUID_END, LENGTH_END = 32, 33, 37, 53, 55
HASH_BYTES = 32
CATEGORY = "apple_validation_category_01"  # UInt32, little-endian; absent on older systems
# How our builds are signed: TestFlight, development, App Store, Developer ID.
OUR_CATEGORIES = frozenset({2, 3, 4, 6})
MAX_DEPTH = 8  # nesting of a decoded CBOR value; the object has 4


class AttestRefused(Exception):
    """The attestation proves nothing; `cause` is ours and quotes nothing of it."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


@dataclass(frozen=True)
class AttestRules:
    """What `[api] step_up_*` accepts."""

    ios_apps: frozenset[str]  # app ids: team id, a dot, the bundle id
    mac_apps: frozenset[str]
    environments: frozenset[str]  # keys of AAGUIDS


def client_data(step_up_key: str, grant: str) -> bytes:
    """The bytes the app hashes (SHA-256) and has attested; both texts as POST /session has them."""
    return "\n".join((PURPOSE, step_up_key, grant)).encode("utf-8")


def check(key_id: str, attestation: str, data_hash: bytes, rules: AttestRules,
          now: datetime) -> str:
    """The app id that attested `data_hash`; AttestRefused unless every step holds."""
    try:
        return _check(base64.b64decode(key_id, validate=True),
                      base64.b64decode(attestation, validate=True), data_hash, rules, now)
    except AttestRefused:
        raise
    # Untrusted bytes: the certificate reader has more ways to fail than it documents, and each of
    # them means the same, that nothing is proven.
    except Exception as exc:
        raise AttestRefused(f"the attestation is malformed ({type(exc).__name__})") from None


def _check(key_id: bytes, attestation: bytes, data_hash: bytes, rules: AttestRules,
           now: datetime) -> str:
    found, end = _cbor(attestation, 0)
    if end != len(attestation) or found["fmt"] != FORMAT:
        raise AttestRefused("not an App Attest object")
    auth = found["authData"]
    leaf, issuer = (x509.load_der_x509_certificate(raw) for raw in found["attStmt"]["x5c"])
    _chain(leaf, issuer, x509.load_pem_x509_certificate(APPLE_ROOT), now)

    if _octets(_extension(leaf, NONCE_OID)) != hashlib.sha256(auth + data_hash).digest():
        raise AttestRefused("it was made for another key or sign-in")
    point = leaf.public_key().public_bytes(serialization.Encoding.X962,
                                           serialization.PublicFormat.UncompressedPoint)
    length = int.from_bytes(auth[AAGUID_END:LENGTH_END], "big")
    if not (length == len(key_id) == HASH_BYTES and hashlib.sha256(point).digest() == key_id
            == auth[LENGTH_END:LENGTH_END + length]):
        raise AttestRefused("the key id is not the attested key's")
    app = next((app for app in sorted(rules.ios_apps | rules.mac_apps)
                if hashlib.sha256(app.encode("utf-8")).digest() == auth[:RP_END]), None)
    if app is None:
        raise AttestRefused("it is another app's")
    if any(auth[FLAGS_END:COUNTER_END]):
        raise AttestRefused("the attested key was used before")
    if auth[COUNTER_END:AAGUID_END] not in {AAGUIDS[name] for name in rules.environments}:
        raise AttestRefused("it is from another App Attest environment")
    if app in rules.mac_apps and _octets(_extension(leaf, ACCESS_OID)) != MAC_ACCESS:
        raise AttestRefused("the Mac runs without its full system protections")
    _, end = _cbor(auth, LENGTH_END + length)
    extensions: object = {}
    if end < len(auth):
        extensions, end = _cbor(auth, end)
    if end != len(auth) or not isinstance(extensions, Mapping):
        raise AttestRefused("the authenticator data is malformed")
    if CATEGORY in extensions \
            and int.from_bytes(extensions[CATEGORY], "little") not in OUR_CATEGORIES:
        raise AttestRefused("the app is not signed as our builds are")
    return app


def _chain(leaf: x509.Certificate, issuer: x509.Certificate, root: x509.Certificate,
           now: datetime) -> None:
    try:
        leaf.verify_directly_issued_by(issuer)
        issuer.verify_directly_issued_by(root)
    except (InvalidSignature, UnsupportedAlgorithm, ValueError, TypeError):
        raise AttestRefused("its certificates are not Apple's") from None
    if not issuer.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
        raise AttestRefused("its certificates are not Apple's")
    if not all(c.not_valid_before_utc <= now <= c.not_valid_after_utc
               for c in (leaf, issuer, root)):
        raise AttestRefused("its certificates are not valid now")


def _extension(leaf: x509.Certificate, oid: x509.ObjectIdentifier) -> bytes:
    value = leaf.extensions.get_extension_for_oid(oid).value
    if not isinstance(value, x509.UnrecognizedExtension):
        raise ValueError("extension")
    return value.value


# DER tags (X.690): the wrapper is SEQUENCE { [n] { OCTET STRING } }.
SEQUENCE, OCTET_STRING, TAGGED, TAGGED_MASK = 0x30, 0x04, 0xA0, 0xE0
SHORT_LENGTH = 0x80  # below: the length itself; 0x81: one byte of length follows


def _octets(der: bytes) -> bytes:
    """The one octet string in Apple's wrapper, which nothing else may stand beside."""
    inner = _der(der, SEQUENCE)
    if inner[0] & TAGGED_MASK == TAGGED:
        inner = _der(inner, inner[0])
    return _der(inner, OCTET_STRING)


def _der(raw: bytes, tag: int) -> bytes:
    start, length = 2, raw[1]
    if length == SHORT_LENGTH + 1:
        start, length = 3, raw[2]
    elif length >= SHORT_LENGTH:
        raise ValueError("length")
    if raw[0] != tag or len(raw) != start + length:
        raise ValueError("tag")
    return raw[start:]


# CBOR major types (RFC 8949) in the object: integers, bytes, text, lists and maps.
UNSIGNED, NEGATIVE, BYTES, TEXT, ARRAY, MAP = range(6)
TYPE_SHIFT, SMALL_MASK = 5, 0x1F  # major type in the upper 3 bits, the argument in the lower 5
SMALL = 24  # below: the argument itself; 24, 25, 26: it follows in 1, 2 or 4 bytes
WIDTHS = {24: 1, 25: 2, 26: 4}


def _cbor(raw: bytes, at: int, depth: int = 0) -> tuple[Any, int]:
    """The CBOR value at `at` and where it ends. Definite lengths only; ValueError or IndexError
    for anything else, and for a repeated map key."""
    if depth > MAX_DEPTH:
        raise ValueError("depth")
    kind, number = raw[at] >> TYPE_SHIFT, raw[at] & SMALL_MASK
    at += 1
    if number >= SMALL:
        if number not in WIDTHS or at + WIDTHS[number] > len(raw):
            raise ValueError("argument")
        number, at = int.from_bytes(raw[at:at + WIDTHS[number]], "big"), at + WIDTHS[number]
    if kind == UNSIGNED:
        return number, at
    if kind == NEGATIVE:
        return -1 - number, at
    if kind in (BYTES, TEXT):
        if at + number > len(raw):
            raise ValueError("length")
        value = raw[at:at + number]
        return (value if kind == BYTES else value.decode("utf-8")), at + number
    if kind == ARRAY:
        items = []
        for _ in range(number):  # each item takes a byte or more, so the input bounds this
            item, at = _cbor(raw, at, depth + 1)
            items.append(item)
        return items, at
    if kind == MAP:
        found: dict[Any, Any] = {}
        for _ in range(number):
            key, at = _cbor(raw, at, depth + 1)
            value, at = _cbor(raw, at, depth + 1)
            if key in found:
                raise ValueError("repeated key")
            found[key] = value
        return found, at
    raise ValueError("type")
