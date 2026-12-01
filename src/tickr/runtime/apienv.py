"""The API's own env file on the server (docs/deploy-server.md, "The API's env file").

The API is the internet-facing container, so the bot's env file (/run/tickr/env: the account id
and every credential) is never mounted into it. Before the API starts, `tickr-api.service` runs
this module once in a throwaway container (compose service `api-env`, no network) that has the
bot's env file and the output folder mounted. The container's entrypoint has already exported
only the names in TICKR_ENV_ONLY (render-systemd's TICKR_API_ENV_VARIABLES: the active
environment's app key and secret when charts are on, none otherwise). This module writes those
names, and nothing else, as NAME='value' lines into the API's file, which is the only env file
mounted into the API.

Each variable is read by name; the environment is never iterated. A name with no value is left
out, so the API names it as missing. A value the file cannot quote safely (a single quote or a
newline) is refused, never rewritten. Messages name a variable, never its value.

    python -m tickr.runtime.apienv --out /run/tickr-api/env
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

NAMES_VARIABLE = "TICKR_ENV_ONLY"
NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
FILE_MODE = 0o600


class ApiEnvError(Exception):
    """A typed refusal: no file is written."""


def names(listed: str) -> tuple[str, ...]:
    """The comma-separated names, each a shell variable name."""
    out = tuple(part for part in listed.split(",") if part)
    for name in out:
        if not NAME.match(name):
            raise ApiEnvError(f"{NAMES_VARIABLE} holds a name that is not a variable name")
    return out


def text(wanted: tuple[str, ...]) -> str:
    """NAME='value' lines for the names that have a value, read one by one."""
    lines = []
    for name in wanted:
        value = os.environ.get(name, "")
        if not value:
            continue
        if "'" in value or "\n" in value:
            raise ApiEnvError(f"{name}: value holds a single quote or a newline")
        lines.append(f"{name}='{value}'\n")
    return "".join(lines)


def write(out: Path, body: str) -> None:
    """Write `out` atomically with mode 600; its folder must already exist."""
    if not out.parent.is_dir():
        raise ApiEnvError(f"folder {out.parent} does not exist")
    temp = out.with_name(out.name + ".new")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, FILE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(body)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tickr.runtime.apienv")
    parser.add_argument("--out", type=Path, required=True, help="the API's env file to write")
    args = parser.parse_args(argv)
    listed = os.environ.get(NAMES_VARIABLE)
    try:
        if listed is None:
            raise ApiEnvError(f"{NAMES_VARIABLE} is not set")
        wanted = names(listed)
        body = text(wanted)
        write(args.out, body)
    except ApiEnvError as exc:
        print(f"apienv: {exc}", file=sys.stderr)
        return 1
    print(f"apienv: {len(body.splitlines())} of {len(wanted)} variables written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
