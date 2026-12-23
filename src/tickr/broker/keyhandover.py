"""How the committed broker key gets from the credentials worker to the bot's start
(docs/broker-keys.md): one file per environment, `<environment>.env`, in a folder in the server's
memory. It holds the same variables the bot's env file holds for a key, plus the access token and
the key's generation, as NAME='value' lines. The container entrypoint loads it after the env file
(`ops/docker/entrypoint.sh`) and takes these variables from nowhere else.

Only the worker writes the folder. The bot's account reads the files through their group, and only
the containers that trade or watch mount the folder: the API has the same account but not the
folder. The disk never holds the file; after a reboot the worker writes it again from its sealed
store.

`broker/keyprocess.py` runs it for an environment that names a `credential_state_file`; none
does yet.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
import uuid
from dataclasses import astuple, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from tickr.broker.enrollment import one_line

if TYPE_CHECKING:  # the watchdog reads the handover and must start without the crypto package
    from tickr.broker.keystore import StoredKey

FILE_MODE = 0o640  # the worker writes, the bot's group reads
OTHERS = 0o007  # permission bits of everyone else
GROUP_WRITE = 0o020  # the bot's group only reads
VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")  # a shell variable name (sh)
PLAIN = re.compile(r"[A-Za-z0-9_-]+")  # an environment's name as a file name


class HandoverRefused(Exception):
    """The key could not be handed over; `cause` names no part of it."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


@dataclass(frozen=True)
class Names:
    """The variables one environment's key is read from; the caller builds it from config."""

    app_key: str
    app_secret: str
    account: str
    token: str
    generation: str


def handed(folder: Path, environment: str, generation_name: str) -> int | None:
    """The generation of the key the bot's next start would load; 0: no key; None: not known.
    The lines with the key itself are passed over."""
    try:
        with open(folder / f"{environment}.env", encoding="ascii") as lines:
            for line in lines:
                name, _, value = line.rstrip("\n").partition("=")
                if name == generation_name:
                    number = value.strip("'")
                    return int(number) if number.isdigit() else None
    except FileNotFoundError:
        return 0
    except (OSError, UnicodeDecodeError):
        pass
    return None


class Handover:
    """The file of one environment. `reader_gid`: the group of the bot's account, which the
    folder must have, with its setgid bit, so the files get it."""

    def __init__(self, folder: Path, environment: str, names: Names, reader_gid: int) -> None:
        variables = astuple(names)
        if len(set(variables)) != len(variables) or not all(map(VARIABLE.fullmatch, variables)):
            raise HandoverRefused("the key's variables are not distinct shell variable names")
        if not PLAIN.fullmatch(environment):
            raise HandoverRefused("the environment's name cannot name a file")
        self._path = folder / f"{environment}.env"
        self._names = names
        self._gid = reader_gid

    def give(self, generation: int, key: StoredKey) -> None:
        """Replace the file by one with this key, whole or not at all."""
        names = self._names
        values = {names.app_key: key.candidate.app_key, names.app_secret: key.candidate.app_secret,
                  names.account: key.account_id, names.token: key.token or "",
                  names.generation: str(generation)}
        if generation <= 0 or not all(one_line(v) for n, v in values.items()
                                      if n != names.token or v):
            raise HandoverRefused("the key cannot be written as the bot's start reads it")
        text = "".join(f"{name}='{value}'\n" for name, value in values.items())
        temp = self._path.parent / f".{uuid.uuid4().hex}.tmp"
        cause = None
        try:
            self._check_folder()
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
            with os.fdopen(fd, "w", encoding="ascii") as out:
                os.fchmod(out.fileno(), FILE_MODE)  # whatever the umask
                if os.fstat(out.fileno()).st_gid != self._gid:
                    raise HandoverRefused("the handover folder does not have the bot's group")
                out.write(text)
            os.replace(temp, self._path)
        except OSError:
            cause = "the key could not be handed to the bot"
        finally:
            with contextlib.suppress(OSError):
                temp.unlink(missing_ok=True)
        if cause is not None:
            raise HandoverRefused(cause)

    def _check_folder(self) -> None:
        """Only this account may change what the bot's start runs as shell."""
        found = self._path.parent.lstat()
        if not stat.S_ISDIR(found.st_mode):
            raise HandoverRefused("the handover folder is not a folder")
        if found.st_uid != os.geteuid():
            raise HandoverRefused("the handover folder belongs to another account")
        if found.st_mode & OTHERS:
            raise HandoverRefused("the handover folder is open to every account")
        if found.st_mode & GROUP_WRITE:
            raise HandoverRefused("the bot's group can write the handover folder")

    def withdraw(self) -> None:
        """No key for the bot's next start. Raises unless the file is gone."""
        try:
            self._path.unlink(missing_ok=True)
        except OSError:
            raise HandoverRefused("the key could not be taken back from the bot") from None
