"""The access token that comes with a key entered on the site, put where the SDK looks for one
(`SdkTransport`, before its token initialisation).

This token was confirmed in the Webull app while the key was being checked. The SDK hands the
token in its folder to Webull at every start and gets the same one back while it is good, so the
bot needs no second approval. The folder also keeps which key generation its token belongs to:

- the same generation: the folder is left alone, because Webull may have renewed the token since;
- another one: the old key's token is replaced, or removed when the new key came without one.

Without a generation (keys from the env file) nothing here acts.
"""

from __future__ import annotations

import contextlib
import os
import uuid
from pathlib import Path

TOKEN_FILE = "token.txt"  # noqa: S105 - the SDK's own file name (TokenStorage, SDK 3.0.3)
GENERATION_FILE = "generation"  # beside it, ours
FILE_MODE = 0o600
# The SDK's file: the token, when it expires and its state, a line each. It reads an expiry of 0
# as unknown and passes on only the token; both other lines are replaced by Webull's answer.
UNKNOWN_EXPIRY = "0"
NORMAL = "NORMAL"


def place(folder: Path, generation: str | None, token: str | None) -> None:
    """Make `folder` hold the token of the key generation this process was started with."""
    if not generation:
        return
    marker, file = folder / GENERATION_FILE, folder / TOKEN_FILE
    with contextlib.suppress(FileNotFoundError):
        if marker.read_text("ascii") == generation:
            return
    # The generation goes last: a start that stops halfway does all of it again.
    if token:
        _write(file, f"{token}\n{UNKNOWN_EXPIRY}\n{NORMAL}\n")
    else:
        file.unlink(missing_ok=True)
    _write(marker, generation)


def _write(path: Path, text: str) -> None:
    """Whole or not at all: the watchdog starts with the same folder as the bot."""
    temp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        with os.fdopen(fd, "w", encoding="ascii") as out:
            out.write(text)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
