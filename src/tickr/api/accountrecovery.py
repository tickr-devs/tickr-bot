"""The self-service recovery of a tickr.bot account, as this API knows it (docs/auth.md there:
tickr-auth). While one is open, anyone who holds the account's mailbox gets the account when its
wait ends, so every signed-in device is told and may cancel it.

tickr-auth posts the account's state to the revoke listener (api/revoke.py, POST
/internal/recovery); a bot on another server gets it with every fetch of its revoke events instead
(api/revokepull.py). `recovery` is the open one (when the new setup opens, the browser and system
it was started from, and the token that cancels it) or null. A new one raises the
`account-recovery` alert once; a repeat changes nothing. The state is only what tickr-auth last
said: nothing here decides access, and the token does one thing, at tickr-auth: cancel.

GET /signin/recovery shows the caller's own account's state. A signed-in app gets the token after a
fresh step-up (POST /signin/recovery/challenge, then /signin/recovery/cancel) and cancels at
tickr-auth itself, which this API never calls.

File: {"<account id>": {"opens_at", "browser", "system", "cancel"}}, written atomically,
owner-only. An unreadable file is refused (503), never treated as empty, on every route and by the
listener, whose notice names one account only: tickr-auth keeps and repeats the notice. The file is
repaired by removing it: the next fetch says every open recovery again, and where notices are
posted a restart of tickr-auth does.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from tickr.api import contract
from tickr.api.contract import RecoveryStartV1, SigninRecoveryV1

NOTICE_FIELDS = frozenset({"account", "recovery"})
FIELDS = frozenset({"opens_at", "browser", "system", "cancel"})
NAME = re.compile(r"[A-Za-z]{1,32}")  # a browser or system name as tickr-auth sends it (fullmatch)
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")  # base64url of 32 bytes, no padding (fullmatch)


class RecoveryFileError(ValueError):
    """The file, or a notice, is not of the shape above."""


@dataclass(frozen=True)
class Recovery:
    opens_at: datetime  # when the account opens for a new setup
    browser: str | None  # of the request that started it, self-reported; None when not known
    system: str | None
    cancel: str  # the token that cancels it at tickr-auth; never logged


def parse(value: Any) -> Recovery:
    if not isinstance(value, dict) or set(value) != FIELDS:
        raise RecoveryFileError(f"a recovery is exactly {', '.join(sorted(FIELDS))}")
    for name in ("browser", "system"):
        if value[name] is not None and not (isinstance(value[name], str)
                                            and NAME.fullmatch(value[name])):
            raise RecoveryFileError(f"{name} is not a plain name")
    if not isinstance(value["cancel"], str) or not TOKEN.fullmatch(value["cancel"]):
        raise RecoveryFileError("cancel is not a token")
    if not isinstance(value["opens_at"], str):
        raise RecoveryFileError("opens_at is not a time")
    try:
        opens_at = contract.parse_time(value["opens_at"])
    except contract.ContractError as exc:
        raise RecoveryFileError("opens_at is not a contract time") from exc
    return Recovery(opens_at, value["browser"], value["system"], value["cancel"])


def parse_notice(body: Any) -> tuple[str, Recovery | None]:
    """(account, its open recovery or None) of one notice."""
    if not isinstance(body, dict) or set(body) != NOTICE_FIELDS \
            or not isinstance(body["account"], str) or not body["account"]:
        raise RecoveryFileError("a notice is exactly account, recovery")
    return body["account"], None if body["recovery"] is None else parse(body["recovery"])


def load(path: Path) -> dict[str, Recovery]:
    """Every account's open recovery; empty when the file does not exist yet."""
    try:
        data = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as exc:  # UnicodeDecodeError is one
        raise RecoveryFileError("not JSON") from exc
    if not isinstance(data, dict):
        raise RecoveryFileError("not an object")
    return {account: parse(value) for account, value in data.items()}


def render(open_ones: dict[str, Recovery]) -> str:
    return json.dumps({account: {"opens_at": contract.format_time(r.opens_at),
                                 "browser": r.browser, "system": r.system, "cancel": r.cancel}
                       for account, r in sorted(open_ones.items())}, indent=2) + "\n"


def told(open_ones: dict[str, Recovery], account: str, now_open: Recovery | None
         ) -> dict[str, Recovery] | None:
    """The state after one notice; None when it says what is already known."""
    if open_ones.get(account) == now_open:
        return None
    rest = {a: r for a, r in open_ones.items() if a != account}
    return rest if now_open is None else {**rest, account: now_open}


def document(found: Recovery | None) -> SigninRecoveryV1:
    if found is None:
        return SigninRecoveryV1(pending=False, opens_at=None, started_from=None)
    return SigninRecoveryV1(pending=True, opens_at=found.opens_at,
                            started_from=RecoveryStartV1(found.browser, found.system))


def alert_text(account: str, found: Recovery, kept: bool = True) -> str:
    """`kept` false: the file is unreadable, so no app can cancel until it is repaired."""
    where = " on ".join(name for name in (found.browser, found.system) if name) \
        or "an unknown browser"
    return (f"a recovery of account {account!r} was started from {where}. At "
            f"{found.opens_at:%Y-%m-%d %H:%M} UTC whoever has its mailbox can set up a new "
            "passkey, and every device is signed out. If it was not you, cancel it: "
            + ("in a signed-in app, with the link in the email, or by signing in" if kept else
               "with the link in the email or by signing in. The apps cannot: the API's file of "
               "account recoveries is unreadable and needs repair (docs/operations.md)"))
