"""Where the credentials worker keeps the broker keys it stored (docs/broker-keys.md): one sealed
file per generation in one environment's folder, on the server's data disk.

A file is a fresh nonce, then AES-256-GCM over the key pair, its account id and
its confirmed access token. The environment
and the generation are its associated data, so a file copied to another name or environment does
not open. The data key is not on that disk: it reaches the worker in memory, from the server's
secret store. The folder belongs to the worker's account alone, so neither the API nor
tickr-auth can read or replace a file.

A file is written once: `put` refuses a generation that is there already, whatever it holds. No
error names a key, a secret, an account id or the operating system's own text.

`broker/keyprocess.py` runs it for an environment that names a `credential_state_file`; none
does yet.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from tickr.api.contract import fsync_dir
from tickr.broker.enrollment import Candidate, one_line

KEY_BYTES = 32  # AES-256
NONCE_BYTES = 12  # the GCM nonce size NIST SP 800-38D recommends
FORMAT = "tickr-broker-key-file/v1"
FILE_MODE = 0o600  # the worker's account only
OTHERS = 0o077  # permission bits of group and others
NAME = re.compile(r"([1-9][0-9]*)\.key")
TEXTS = frozenset({"app_key", "app_secret", "account_id"})  # each a non-empty text
TOKEN = "token"  # noqa: S105 - a field name; null where the broker checks no token


class KeyStoreRefused(Exception):
    """The store could not do what was asked; `cause` says why."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


@dataclass(frozen=True)
class StoredKey:
    """What the bot's start needs. repr shows only that there is one."""

    candidate: Candidate
    account_id: str = field(repr=False)
    token: str | None = field(repr=False)


class SealedKeyStore:
    """The keys of one environment, sealed with `data_key`."""

    def __init__(self, folder: Path, environment: str, data_key: bytes) -> None:
        if len(data_key) != KEY_BYTES:
            raise KeyStoreRefused(f"the data key is not {KEY_BYTES} bytes")
        if folder.is_symlink() or not folder.is_dir():
            raise KeyStoreRefused("the key folder is missing or not a folder")
        found = folder.stat()
        if found.st_uid != os.geteuid() or found.st_mode & OTHERS:
            raise KeyStoreRefused("the key folder is open to another account")
        self._folder = folder
        self._environment = environment
        self._cipher = AESGCM(data_key)

    def put(self, generation: int, candidate: Candidate, account_id: str,
            token: str | None) -> None:
        """Keep the key for `generation`, on disk when this returns; never replaces a file."""
        if generation <= 0:
            raise KeyStoreRefused("a stored key needs a generation")
        if not isinstance(account_id, str) or not one_line(account_id):
            raise KeyStoreRefused("a stored key needs its account")
        if token is not None and (not isinstance(token, str) or not one_line(token)):
            raise KeyStoreRefused("the access token is not one line of text")
        nonce = secrets.token_bytes(NONCE_BYTES)
        sealed = nonce + self._cipher.encrypt(nonce, json.dumps({
            "app_key": candidate.app_key, "app_secret": candidate.app_secret,
            "account_id": account_id, TOKEN: token}).encode("utf-8"), self._context(generation))
        path = self._path(generation)
        temp = self._folder / f".{uuid.uuid4().hex}.tmp"
        cause, linked = None, False
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
            with os.fdopen(fd, "wb") as out:
                out.write(sealed)
                out.flush()
                os.fsync(out.fileno())
            os.link(temp, path)  # unlike a rename, fails when the generation is there already
            linked = True
            fsync_dir(self._folder)
        except FileExistsError:
            cause = "this generation already has a key"
        except OSError:
            cause = "the key could not be written"
            if linked:  # not known to survive a power cut, so not stored
                _discard(path)
        finally:
            _discard(temp)
        if cause is not None:
            raise KeyStoreRefused(cause)

    def get(self, generation: int) -> StoredKey:
        """The key stored for `generation`, exactly as it was put."""
        try:
            sealed = self._path(generation).read_bytes()
        except FileNotFoundError:
            raise KeyStoreRefused("this generation has no key") from None
        except OSError:
            raise KeyStoreRefused("the stored key is unreadable") from None
        opened = None
        try:
            opened = json.loads(self._cipher.decrypt(
                sealed[:NONCE_BYTES], sealed[NONCE_BYTES:], self._context(generation)))
        except (InvalidTag, ValueError):
            pass  # refused below, so the parser's error and what it read are not its context
        if not isinstance(opened, dict) or set(opened) != TEXTS | {TOKEN} \
                or not all(isinstance(value, str) and value for name, value in opened.items()
                           if name != TOKEN or value is not None):
            raise KeyStoreRefused("the stored key does not open")
        return StoredKey(Candidate(opened["app_key"], opened["app_secret"]),
                         opened["account_id"], opened[TOKEN])

    def keep_only(self, generation: int) -> None:
        """Delete every key but that of `generation` (0: all), and files a crash left half
        written. The one to keep must open first: the last good copy is never the one deleted."""
        if generation != 0:
            self.get(generation)
        try:
            for path in list(self._folder.iterdir()):
                named = NAME.fullmatch(path.name)
                if path.suffix == ".tmp" or (named and int(named.group(1)) != generation):
                    path.unlink()
            fsync_dir(self._folder)
        except OSError:
            raise KeyStoreRefused("an unused key could not be deleted") from None

    def _path(self, generation: int) -> Path:
        return self._folder / f"{generation}.key"

    def _context(self, generation: int) -> bytes:
        return "\n".join((FORMAT, self._environment, str(generation))).encode("utf-8")


def _discard(path: Path) -> None:
    """Clean up after a write; a failure here never changes what the write came to. What stays
    is sealed, and `keep_only` deletes it."""
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)
