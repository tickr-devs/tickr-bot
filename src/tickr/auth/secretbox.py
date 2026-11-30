"""Sealing a stored secret (a TOTP key) with AES-256-GCM under a versioned data key.

The keys are in the environment variable `[secrets] data_key_variable` as comma-separated
`<version>:<base64 of 32 bytes>`, newest last, read once at start and never logged. A sealed value
is one version byte, a fresh 12-byte nonce, then the ciphertext and tag. New values are sealed
with the newest key; a value sealed with an older key still opens while that key is listed, so a
key rotates by appending a new version, running `python -m tickr.auth reseal`, then dropping the
old one. The version, the account id and the purpose are the associated data, so a sealed value
copied to another account's row, another purpose or another version does not open.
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
MAX_VERSION = 255  # one byte


class DataKeyError(Exception):
    """The data key variable is missing or malformed; names the variable only."""


class Unsealed(Exception):
    """A sealed value does not open under these keys for this account and purpose."""


@dataclass(frozen=True)
class SecretBox:
    keys: dict[int, AESGCM]  # version -> key
    newest: int

    def seal(self, value: bytes, account_id: str, purpose: str) -> bytes:
        nonce = secrets.token_bytes(NONCE_BYTES)
        version = bytes([self.newest])
        return version + nonce + self.keys[self.newest].encrypt(
            nonce, value, _context(self.newest, account_id, purpose))

    def open(self, sealed: bytes, account_id: str, purpose: str) -> bytes:
        if len(sealed) <= 1 + NONCE_BYTES or sealed[0] not in self.keys:
            raise Unsealed(purpose)
        version = sealed[0]
        nonce, body = sealed[1:1 + NONCE_BYTES], sealed[1 + NONCE_BYTES:]
        try:
            return self.keys[version].decrypt(nonce, body, _context(version, account_id, purpose))
        except (InvalidTag, ValueError):
            raise Unsealed(purpose) from None

    def sealed_with_newest(self, sealed: bytes) -> bool:
        return bool(sealed) and sealed[0] == self.newest


def from_environment(variable: str) -> SecretBox:
    value = os.environ.get(variable)
    if not value:
        raise DataKeyError(f"{variable} is not set")
    return parse(value, variable)


def parse(value: str, variable: str) -> SecretBox:
    raw, newest = parse_keys(value, variable)
    return SecretBox({version: AESGCM(key) for version, key in raw.items()}, newest)


def parse_keys(value: str, variable: str) -> tuple[dict[int, bytes], int]:
    """The versioned keys of `value` (version -> 32 bytes) and the newest version."""
    keys: dict[int, bytes] = {}
    newest = None
    for entry in value.strip().split(","):
        number, _, encoded = entry.strip().partition(":")
        try:
            version = int(number)
            key = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise DataKeyError(f"{variable}: an entry is not <version>:<base64>") from None
        if not 1 <= version <= MAX_VERSION or version in keys or len(key) != KEY_BYTES:
            raise DataKeyError(f"{variable}: versions 1-{MAX_VERSION}, distinct, "
                               f"{KEY_BYTES}-byte keys")
        keys[version] = key
        newest = version
    return keys, newest


def new_key(version: int) -> bytes:
    return f"{version}:".encode() + base64.b64encode(secrets.token_bytes(KEY_BYTES))


def _context(version: int, account_id: str, purpose: str) -> bytes:
    return f"tickr-auth\x00{version}\x00{purpose}\x00{account_id}".encode()
