"""A software passkey authenticator (P-256, ES256) for the tickr-auth tests."""

from __future__ import annotations

import base64
import hashlib
import json

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from tickr.auth.store import Passkey

UP, UV, BE, BS, AT = 0x01, 0x04, 0x08, 0x10, 0x40
ORIGIN = "https://tickr.bot"
OWNER = "1"
HANDLE = b"owner-user-handle"
CREDENTIAL = b"credential-one"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class Authenticator:
    def __init__(self, credential_id: bytes = CREDENTIAL, handle: bytes = HANDLE) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id, self.handle = credential_id, handle
        self.count = 0

    def cose(self) -> bytes:
        n = self.key.public_key().public_numbers()
        return cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"),
                            -3: n.y.to_bytes(32, "big")})

    def passkey(self, account: str = OWNER, eligible: bool = True) -> Passkey:
        return Passkey(self.credential_id, account, self.handle, self.cose(), 0, eligible)

    def assertion(self, challenge: str, *, origin: str = ORIGIN, rp_id: str = "tickr.bot",
                  flags: int = UP | UV | BE | BS, count: int | None = None,
                  handle: bytes | None = None, extra: dict | None = None) -> dict:
        client = {"type": "webauthn.get", "challenge": challenge, "origin": origin, **(extra or {})}
        client_json = json.dumps(client).encode()
        counter = self.count if count is None else count
        auth = hashlib.sha256(rp_id.encode()).digest() + bytes([flags]) + counter.to_bytes(4, "big")
        signature = self.key.sign(auth + hashlib.sha256(client_json).digest(),
                                  ec.ECDSA(hashes.SHA256()))
        return {"id": b64(self.credential_id), "rawId": b64(self.credential_id),
                "type": "public-key",
                "response": {"clientDataJSON": b64(client_json), "authenticatorData": b64(auth),
                             "signature": b64(signature),
                             "userHandle": b64(self.handle if handle is None else handle)}}

    def registration(self, challenge: str, *, origin: str = ORIGIN, flags: int = UP | UV | BE | BS,
                     extra: dict | None = None) -> dict:
        """A "none"-attestation registration response for this authenticator's key."""
        client = {"type": "webauthn.create", "challenge": challenge, "origin": origin,
                  **(extra or {})}
        client_json = json.dumps(client).encode()
        auth = (hashlib.sha256(b"tickr.bot").digest() + bytes([flags | AT]) + bytes(4)
                + bytes(16) + len(self.credential_id).to_bytes(2, "big") + self.credential_id
                + self.cose())
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
        return {"id": b64(self.credential_id), "rawId": b64(self.credential_id),
                "type": "public-key",
                "response": {"clientDataJSON": b64(client_json),
                             "attestationObject": b64(attestation)}}
