"""Sealing a stored secret (a TOTP key) with AES-256-GCM under the data key.

The key is 32 random bytes, base64 in the environment variable `[secrets] data_key_variable`,
read once at start and never logged. Each sealed value is a fresh 12-byte nonce followed by the
ciphertext and tag; the account id and the purpose are the associated data, so a sealed value
copied to another account's row or another purpose does not open.
"""

from __future__ import annotations

import base64
import binascii
import os
import secrets
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_BYTES = 32  # AES-256
NONCE_BYTES = 12  # the GCM nonce size NIST SP 800-38D recommends


class DataKeyError(Exception):
    """The data key variable is missing or not 32 bytes of base64; names the variable only."""


class Unsealed(Exception):
    """A sealed value does not open under this key for this account and purpose."""


@dataclass(frozen=True)
class SecretBox:
    aead: AESGCM

    def seal(self, value: bytes, account_id: str, purpose: str) -> bytes:
        nonce = secrets.token_bytes(NONCE_BYTES)
        return nonce + self.aead.encrypt(nonce, value, _context(account_id, purpose))

    def open(self, sealed: bytes, account_id: str, purpose: str) -> bytes:
        try:
            return self.aead.decrypt(sealed[:NONCE_BYTES], sealed[NONCE_BYTES:],
                                     _context(account_id, purpose))
        except (InvalidTag, ValueError):
            raise Unsealed(purpose) from None


def from_environment(variable: str) -> SecretBox:
    value = os.environ.get(variable)
    if not value:
        raise DataKeyError(f"{variable} is not set")
    try:
        key = base64.b64decode(value.strip(), validate=True)
    except (ValueError, binascii.Error):
        raise DataKeyError(f"{variable} is not base64") from None
    if len(key) != KEY_BYTES:
        raise DataKeyError(f"{variable} is not {KEY_BYTES} bytes")
    return SecretBox(AESGCM(key))


def new_key() -> bytes:
    return base64.b64encode(secrets.token_bytes(KEY_BYTES))


def _context(account_id: str, purpose: str) -> bytes:
    return f"tickr-auth\x00{purpose}\x00{account_id}".encode()
