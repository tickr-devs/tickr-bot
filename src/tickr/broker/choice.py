"""The broker account the operator chose in the app, kept across restarts.

The file (`[environments.<name>] account_choice_file` in the data folder) holds the environment
and the chosen account's handle: a keyed digest of the broker's account id
(`broker.base.AccountChoice.handle`), never the id. The bot writes it after a choose-account
command and restarts; the broker adapter reads it at the start and trades the listed account
with that handle. No file: the account named by the connection's account variable.
"""

from __future__ import annotations

import json
import os
import re

from tickr.api.contract import write_atomic
from tickr.config import Config

CHOICE_FORMAT = 1  # layout version of the choice file
HANDLE = re.compile(r"^[0-9a-f]{64}$")  # HMAC-SHA256, hex (broker/webull/sdk.py)
FILE_MODE = 0o600


class ChoiceUnreadable(Exception):
    """The choice file exists but cannot be used; the message says why (never its content)."""


def choice_path(config: Config) -> os.PathLike[str]:
    return config.root / config.run.data_dir / config.environment.account_choice_file


def read_choice(config: Config) -> str | None:
    """The chosen account's handle, or None when no account was chosen (no file). Raises
    ChoiceUnreadable for a file that is unreadable, malformed or for another environment:
    refused, never read as "no choice"."""
    try:
        with open(choice_path(config), encoding="utf-8") as handle:
            record = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ChoiceUnreadable(f"account choice file is unreadable ({type(exc).__name__})") \
            from None
    if (not isinstance(record, dict) or set(record) != {"format", "environment", "account"}
            or record["format"] != CHOICE_FORMAT or not isinstance(record["account"], str)
            or not HANDLE.match(record["account"])):
        raise ChoiceUnreadable("account choice file is malformed")
    if record["environment"] != config.environment_name:
        raise ChoiceUnreadable("account choice file is for another environment")
    return str(record["account"])


def write_choice(config: Config, handle: str) -> None:
    """Record `handle` as the chosen account, atomically, readable by the bot's user only."""
    if not HANDLE.match(handle):
        raise ValueError("an account handle is 64 lowercase hex characters")
    path = choice_path(config)
    write_atomic(path, json.dumps({"format": CHOICE_FORMAT, "environment":
                                   config.environment_name, "account": handle},
                                  sort_keys=True) + "\n")
    os.chmod(path, FILE_MODE)


def restore_choice(config: Config, previous: str | None) -> None:
    """Put back the choice that held before a write whose follow-up failed."""
    if previous is None:
        try:
            os.unlink(choice_path(config))
        except FileNotFoundError:
            pass
    else:
        write_choice(config, previous)
