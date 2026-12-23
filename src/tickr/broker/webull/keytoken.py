"""The access token that comes with a key entered on the site, put where the SDK looks for one
(`SdkTransport`, before its token initialisation).

This token was confirmed in the Webull app while the key was being checked. The SDK hands the
token in its folder to Webull at every start and gets the same one back while it is good, so the
bot needs no second approval. The folder also keeps which key generation its token belongs to:

- the same generation: the folder is left alone, because Webull may have renewed the token since;
- another one: the old key's token is replaced, or removed when the new key came without one.

Without a generation (keys from the env file, or none) a folder without the marker is the SDK's
alone. With the marker its token belongs to a key that is no longer handed over: both go.
"""

from __future__ import annotations

import contextlib
import os
import uuid
from pathlib import Path

from tickr.api.contract import fsync_dir

TOKEN_FILE = "token.txt"  # noqa: S105 - the SDK's own file name (TokenStorage, SDK 3.0.3)
GENERATION_FILE = "generation"  # beside it, ours
FILE_MODE = 0o600
# The SDK's file: the token, when it expires and its state, a line each. It reads an expiry of 0
# as unknown and passes on only the token; both other lines are replaced by Webull's answer.
UNKNOWN_EXPIRY = "0"
NORMAL = "NORMAL"


def place(folder: Path, generation: str | None, token: str | None) -> None:
    """Make `folder` hold the token of the key generation this process was started with."""
    marker, file = folder / GENERATION_FILE, folder / TOKEN_FILE
    placed = None
    with contextlib.suppress(FileNotFoundError):
        placed = marker.read_bytes()  # bytes: a damaged marker is another generation
    if not generation:
        if placed is not None:
            _remove(file)
            _remove(marker)
        return
    if placed == generation.encode("ascii"):
        return
    # The generation goes last: a start that stops halfway does all of it again.
    if token:
        _write(file, f"{token}\n{UNKNOWN_EXPIRY}\n{NORMAL}\n")
    else:
        _remove(file)
    _write(marker, generation)


def _remove(path: Path) -> None:
    path.unlink(missing_ok=True)
    fsync_dir(path.parent)


def _write(path: Path, text: str) -> None:
    """Whole or not at all, and on disk when this returns: the watchdog starts with the same
    folder as the bot, and a marker may not outlive its token in a power cut."""
    temp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        with os.fdopen(fd, "w", encoding="ascii") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
        fsync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)
