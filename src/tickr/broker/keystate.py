"""Writes the committed broker key state that `config.credential_state` reads before any entry
(docs/broker-keys.md). The credentials worker is its only writer; the file holds no key.

A change goes in steps, each a whole new file renamed into place:

1. `begin` marks it pending, which closes entries, and gives out the number
   a new key will have;
2. `install` names that generation as the active one, or `clear` says no key is connected; both stay
   pending, because no process runs the new state yet;
3. `settle` ends it, once the caller has checked that what is active is what the file says. It
   also ends a change given up before step 2.

A worker that dies in between leaves the change pending, so entries stay closed until someone
settles it. A generation is given out once, even if its change is given up: a process still
running with an old key must not pass for one that runs the new key, and a key stored for a
change that failed must not be taken for the next one.

`broker/keyprocess.py` runs it for an environment that names a `credential_state_file`; none
does yet.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

from tickr.api.contract import (
    BrokerChangeKind,
    ContractError,
    format_time,
    fsync_dir,
    parse_time,
)
from tickr.config import ACCOUNT_DIGEST, CREDENTIAL_STATE_FORMAT, CREDENTIAL_STATE_KEYS
from tickr.config import PLAIN_FOLDER as PLAIN_NAME

FILE_MODE = 0o644  # the bot and the API read it under their own users; nothing in it is secret


class KeyStateRefused(Exception):
    """A step that does not fit the state on disk; `cause` says why."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


@dataclass(frozen=True)
class Record:
    """The file's content besides its format and environment."""

    owner: str | None
    generation: int  # the active key; 0 = none
    issued: int  # the highest generation ever given out
    account_digest: str | None
    key_last4: str | None  # the active key's last characters, for GET /broker
    account_label: str | None  # its account with the number masked, for GET /broker
    pending: str | None  # the change under way
    changing_since: str | None  # when that change began (wire time)


class KeyState:
    """The state file of one environment."""

    def __init__(self, path: Path, environment: str) -> None:
        self._path = path
        self._environment = environment

    def create(self) -> None:
        """The first file, saying no key was ever connected. Only when an environment is set up:
        a file lost later is restored by a person, because its generation count is lost too."""
        if self._path.exists():
            raise KeyStateRefused("the key state already exists")
        self._write(Record(None, 0, 0, None, None, None, None, None))

    def read(self) -> Record:
        try:
            record = json.loads(self._path.read_text("utf-8"))
        except FileNotFoundError:
            raise KeyStateRefused("the key state is missing") from None
        except (OSError, ValueError):
            raise KeyStateRefused("the key state is unreadable") from None
        if not isinstance(record, dict) or set(record) != CREDENTIAL_STATE_KEYS \
                or record["format"] != CREDENTIAL_STATE_FORMAT:
            raise KeyStateRefused("the key state is malformed")
        if record["environment"] != self._environment:
            raise KeyStateRefused("the key state is for another environment")
        found = Record(record["owner"], record["generation"], record["issued"],
                       record["account_digest"], record["key_last4"], record["account_label"],
                       record["pending"], record["changing_since"])
        if not _sound(found):
            raise KeyStateRefused("the key state is malformed")
        return found

    def begin(self, change: str, seen: int | None, now: datetime) -> int:
        """Mark `change` pending; returns the generation given out for it, which a removal leaves
        unused. `seen`: the generation the owner saw; None = no key. A removal that waits for a
        flat account may be turned into one at once; nothing else replaces a pending change."""
        record = self.read()
        hastened = (record.pending == BrokerChangeKind.REMOVE_WHEN_FLAT
                    and change == BrokerChangeKind.REMOVE_NOW)
        if record.pending is not None and not hastened:
            raise KeyStateRefused(f"another key change is under way ({record.pending})")
        if record.generation != (0 if seen is None else seen):
            raise KeyStateRefused("the active key changed since the owner looked")
        generation = record.issued + 1
        self._write(replace(record, pending=change, issued=generation,
                            changing_since=format_time(now)))
        return generation

    def install(self, owner: str, account_digest: str, key_last4: str,
                account_label: str) -> int:
        """Name the pending key's owner and account; returns the generation `begin` gave it."""
        record = self._pending()
        self._write(replace(record, owner=owner, account_digest=account_digest,
                            key_last4=key_last4, account_label=account_label,
                            generation=record.issued))
        return record.issued

    def clear(self) -> None:
        """No key is connected any more."""
        self._write(replace(self._pending(), owner=None, account_digest=None, key_last4=None,
                            account_label=None, generation=0))

    def settle(self) -> None:
        """The change is over and the file's key is the one in use."""
        self._write(replace(self._pending(), pending=None, changing_since=None))

    def _pending(self) -> Record:
        record = self.read()
        if record.pending is None:
            raise KeyStateRefused("no key change is under way")
        return record

    def _write(self, record: Record) -> None:
        if not _sound(record):
            raise KeyStateRefused("the key state would be malformed")
        text = json.dumps({"format": CREDENTIAL_STATE_FORMAT, "environment": self._environment,
                           **asdict(record)}, sort_keys=True) + "\n"
        temp = self._path.parent / f".{self._path.name}.{uuid.uuid4().hex}.tmp"
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                os.fchmod(out.fileno(), FILE_MODE)  # whatever the umask
                out.write(text)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp, self._path)
            fsync_dir(self._path.parent)
        except OSError:
            raise KeyStateRefused("the key state could not be written") from None
        finally:
            temp.unlink(missing_ok=True)


def _sound(record: Record) -> bool:
    """Whether the values fit each other the way `config.credential_state` needs them."""
    numbers = (record.generation, record.issued)
    if any(type(n) is not int for n in numbers) or not 0 <= record.generation <= record.issued:
        return False
    if record.pending is not None and not (isinstance(record.pending, str)
                                           and PLAIN_NAME.fullmatch(record.pending)):
        return False
    if (record.pending is None) != (record.changing_since is None) \
            or not (record.changing_since is None or _is_time(record.changing_since)):
        return False
    shown = (record.key_last4, record.account_label)
    if record.generation == 0:
        return (record.owner, record.account_digest, *shown) == (None, None, None, None)
    if not all(isinstance(text, str) and text for text in shown):
        return False
    return (isinstance(record.owner, str) and bool(record.owner)
            and isinstance(record.account_digest, str)
            and ACCOUNT_DIGEST.fullmatch(record.account_digest) is not None)


def _is_time(value: object) -> bool:
    try:
        return isinstance(value, str) and parse_time(value) is not None
    except ContractError:
        return False
