"""Revocation floors of signed-in devices: which sign-ins may still use their tokens.

tickr-auth gives every account a security version that rises with each security change
(password set, factor removed, account disabled, recovery, sign out everywhere) and puts it in
the grant (`signin.VERSION_CLAIM`). A sign-in keeps the version its grant carried
(`devices.Session.security_version`). This file keeps, per account, the lowest version a sign-in
may hold (its floor): a sign-in below its account's floor has lost access and refresh at once.

The floor is written before anything it ends is cleaned up, so the floor alone decides: a crash
between the floor write and the cleanup leaves sessions in the device list that are already
refused, and the next revoke, sign-in or refresh sweeps them (`swept`). Floors only rise.

One JSON file under data_dir (`[api] remote_revocation_file`, 0600):
`{"accounts": {"<account>": <floor>}, "unbound_revoked": <bool>}`. A sign-in made before sessions
were bound to an account has no account; the first revoke of any account ends all of those
(`unbound_revoked`), since every one of them predates it. A paired device (no session) is never
judged here. A sign-in bound to an account with no floor recorded is refused (fail closed): every
bound sign-in writes its account's floor first. A file that cannot be read as written refuses
every sign-in (`FloorFileError`), never a guess.

The site's browser sessions (devices named `devices.WEB_PREFIX`...) keep their own floor per
account, under the key `web-<account>` (`floor_key`): while the site and the apps sign in through
different issuers, their security versions are not comparable, so a version from the site's
issuer must never refuse an app's grant that carries none. A revoke raises the site's floor and,
only when the apps sign in through the same issuer, the apps' floor too (`api/revoke.py`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from tickr.api.devices import WEB_PREFIX, Device, Session

REVOKED = "this sign-in was ended by a security change on the account; sign in again"
NO_FLOOR = "this sign-in's account has no revocation floor recorded; sign in again"


class FloorFileError(Exception):
    """The floor file cannot be read as written; names its shape, never its content."""


@dataclass(frozen=True)
class Floors:
    accounts: dict[str, int] = field(default_factory=dict)  # account -> lowest allowed version
    unbound_revoked: bool = False  # every sign-in without an account has ended


def load(path: Path) -> Floors:
    """The floors in `path`; none when the file is absent."""
    try:
        text = path.read_text("ascii")
    except FileNotFoundError:
        return Floors()
    except (OSError, UnicodeDecodeError) as exc:
        raise FloorFileError(f"unreadable ({type(exc).__name__})") from None
    try:
        document = json.loads(text)
    except ValueError:
        raise FloorFileError("not JSON") from None
    if not isinstance(document, dict) or set(document) != {"accounts", "unbound_revoked"} \
            or not isinstance(document["accounts"], dict) \
            or not isinstance(document["unbound_revoked"], bool):
        raise FloorFileError("not a floor list")
    for account, floor in document["accounts"].items():
        if not account or type(floor) is not int or floor < 0:
            raise FloorFileError("not a floor entry")
    return Floors(dict(document["accounts"]), document["unbound_revoked"])


def render(floors: Floors) -> str:
    return json.dumps({"accounts": dict(sorted(floors.accounts.items())),
                       "unbound_revoked": floors.unbound_revoked}) + "\n"


def floor_key(account: str, web: bool) -> str:
    """The key of `account`'s floor for the site's browser sessions (`web`) or the apps'."""
    return f"{WEB_PREFIX}{account}" if web else account


def raised(floors: Floors, account: str, version: int, unbound: bool = False) -> Floors:
    """`floors` with the floor under `account` (a `floor_key`) at least `version` (and every
    unbound sign-in ended when `unbound`); never lower than before."""
    accounts = dict(floors.accounts)
    accounts[account] = max(accounts.get(account, 0), version)
    return Floors(accounts, floors.unbound_revoked or unbound)


def refused(session: Session, floors: Floors, web: bool = False) -> str | None:
    """Why this sign-in (a browser session's when `web`) may no longer use its tokens, or None
    when it still may."""
    if session.account is None:
        return REVOKED if floors.unbound_revoked else None
    floor = floors.accounts.get(floor_key(session.account, web))
    if floor is None:
        return NO_FLOOR
    version = session.security_version or 0
    return REVOKED if version < floor else None


def is_web(device: Device) -> bool:
    """Whether `device` is one of the site's browser sessions (as `websession.is_web`)."""
    return device.name.startswith(WEB_PREFIX)


def swept(paired: tuple[Device, ...], floors: Floors
          ) -> tuple[tuple[Device, ...], tuple[str, ...]]:
    """The devices whose sign-in `floors` still allows, and the names of the others."""
    kept, ended = [], []
    for device in paired:
        if device.session is not None and refused(device.session, floors,
                                                  is_web(device)) is not None:
            ended.append(device.name)
        else:
            kept.append(device)
    return tuple(kept), tuple(ended)
