"""The broker account the operator chose in the app, kept across restarts.

The file (`[environments.<name>] account_choice_file` in the data folder) holds the environment
and the chosen account's handle: a keyed digest of the broker's account id
(`broker.base.AccountChoice.handle`), never the id. The bot writes it after a choose-account
command and restarts; the broker adapter reads it at the start and trades the listed account
with that handle. No file: the account named by the connection's account variable.

A key entered on the site comes with the account picked for it, so a choice counts only for the key
it was made under: the file then holds that key's generation too.

The digest is keyed by a random key of this bot (`[environments.<name>]
account_handle_key_file`, made once, 0600), not by a broker credential: a handle names the same
account after the broker key is rotated, and a handle seen by an app says nothing of the id.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import uuid
from pathlib import Path

from tickr.api.contract import fsync_dir
from tickr.config import Config

CHOICE_FORMAT = 1  # layout version of the choice file
HANDLE = re.compile(r"^[0-9a-f]{64}$")  # HMAC-SHA256, hex (`account_handle`)
GENERATION = re.compile(r"^[0-9]+\Z")  # a broker key's number, as the handover file holds it
FILE_MODE = 0o600
KEY_BYTES = 32  # the handle key's length (HMAC-SHA256 takes any; 32 = its block's half)


class ChoiceUnreadable(Exception):
    """The choice file exists but cannot be used; the message says why (never its content)."""


def choice_path(config: Config) -> Path:
    return config.root / config.run.data_dir / config.environment.account_choice_file


def key_path(config: Config) -> Path:
    return config.root / config.run.data_dir / config.environment.account_handle_key_file


def handle_key(config: Config) -> bytes:
    """This bot's handle key: read, or made once (random, 0600). The key is written whole to a
    temporary file and linked to its name, which fails when the name exists, so the file is
    never short and two processes starting together read the first key linked. Raises
    ChoiceUnreadable when the file is not a key; never replaced, since a new key would make
    every choice read as missing."""
    path = key_path(config)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(secrets.token_bytes(KEY_BYTES))
                handle.flush()
                os.fsync(handle.fileno())
            with contextlib.suppress(FileExistsError):  # another process linked its key first
                os.link(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        fsync_dir(path.parent)
    try:
        key = path.read_bytes()
    except OSError as exc:
        raise ChoiceUnreadable(f"account handle key is unreadable ({type(exc).__name__})") \
            from None
    if len(key) != KEY_BYTES:
        raise ChoiceUnreadable("account handle key is malformed")
    return key


def account_handle(key: bytes, account_id: str) -> str:
    """The handle of `account_id` under `key` (HMAC-SHA256, hex): never the id."""
    return hmac.new(key, account_id.encode(), hashlib.sha256).hexdigest()


def _generation(config: Config) -> str | None:
    """The generation of the key this process was started with; None for the env file's own.
    Raises ChoiceUnreadable for a value the handover never writes."""
    value = os.environ.get(config.environment.generation_variable) or None
    if value is not None and not GENERATION.match(value):
        raise ChoiceUnreadable("the broker key generation variable is not a number")
    return value


def read_choice(config: Config) -> str | None:
    """The chosen account's handle, or None when no account was chosen under this key. Raises
    ChoiceUnreadable for a file that is unreadable, malformed or for another environment:
    refused, never read as "no choice"."""
    running = _generation(config)
    try:
        with open(choice_path(config), encoding="utf-8") as handle:
            record = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ChoiceUnreadable(f"account choice file is unreadable ({type(exc).__name__})") \
            from None
    if (not isinstance(record, dict)
            or set(record) - {"generation"} != {"format", "environment", "account"}
            or record["format"] != CHOICE_FORMAT or not isinstance(record["account"], str)
            or not HANDLE.match(record["account"])
            or ("generation" in record and not (isinstance(record["generation"], str)
                                                and GENERATION.match(record["generation"])))):
        raise ChoiceUnreadable("account choice file is malformed")
    if record["environment"] != config.environment_name:
        raise ChoiceUnreadable("account choice file is for another environment")
    if record.get("generation") != running:
        return None
    return str(record["account"])


def write_choice(config: Config, handle: str) -> None:
    """Record `handle` as the chosen account: a 0600 temp file renamed into place, so the write
    either fails with nothing changed or the new file is whole and owner-only from the start."""
    if not HANDLE.match(handle):
        raise ValueError("an account handle is 64 lowercase hex characters")
    path = choice_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    generation = _generation(config)
    text = json.dumps({"format": CHOICE_FORMAT, "environment": config.environment_name,
                       "account": handle,
                       **({} if generation is None else {"generation": generation})},
                      sort_keys=True) + "\n"
    temp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()
    fsync_dir(path.parent)


def restore_choice(config: Config, previous: str | None) -> None:
    """Put back the choice that held before a write whose follow-up failed."""
    if previous is None:
        try:
            os.unlink(choice_path(config))
        except FileNotFoundError:
            pass
    else:
        write_choice(config, previous)
