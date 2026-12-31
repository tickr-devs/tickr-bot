"""The paired devices of the remote port: one bearer token each, kept as SHA-256 only.

The registry is one JSON file under data_dir (`[api] remote_devices_file`, 0600):
`{"devices": [{"name", "sha256", "created_at", "last_used_at"}]}`. A device name is unique;
pairing a name again replaces that device's token when the new code is redeemed. A token is
never stored, logged or printed: only its hex digest is.

A device signed in with an account grant (POST /session) also has a `session`: its `sha256` is
then a short-lived access token's, and the session holds the family id of its refresh tokens, the
current refresh token's digest and the three expiries (access, refresh, the whole session), and
the step-up public key the sign-in registered, if any (api/stepup.py). A
paired device (`pair`) has no session and its token does not expire.

The file a single phone token used to live in (`[api] remote_token_hash_file`) is migrated once
into the registry as the device "default", created when that file was last written, so a phone
paired before several devices existed keeps working. The callers (api/server.py) hold the
pairing lock around every read-modify-write.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from tickr.api import contract, stepup
from tickr.api.contract import ContractError

LEGACY_NAME = "default"  # the device name a migrated single token gets
LOCAL = "local"  # the device name of a request on the local port (the Mac's own app, no token)
SIMULATOR = "simulator"  # the iOS Simulator's token on the remote port's loopback address
# Names neither a sign-in nor `pair` may take: they name the bot's own access in the journal and
# key its push tokens, and DELETE /session or `revoke` cannot end them.
RESERVED = frozenset({LOCAL, SIMULATOR})
# A device name: letters, digits, space, dot, dash, underscore; starts and ends with a letter
# or digit, so it reads the same in a list and on the command line.
NAME = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9 ._-]*[A-Za-z0-9])?$")
HEX_DIGEST = re.compile(r"^[0-9a-f]{64}$")  # a SHA-256 hex digest
FAMILY = re.compile(r"^[0-9a-f]{32}$")  # a refresh-token family id: 16 random bytes, hex
STEP_UP_KEY = "step_up_key"  # optional session field (api/stepup.py)
STEP_UP_ATTESTED = "step_up_attested"  # optional, true only, beside it (api/attest.py)
REFRESH_KEY = "refresh_key"  # optional session field (api/dpop.py)
# Optional session field: what the device said about itself when it signed in (`About`). A
# session written before it existed has none and lists as an unknown device.
ABOUT = "about"
ABOUT_FIELDS = frozenset({"kind", "model", "os", "app", "signed_in_at"})
# Optional `about` fields: the address a sign-in came from and the one it was last used from
# (`About`), kept only while `[api] device_addresses_enabled`.
ADDRESS_FIELDS = frozenset({"signed_in_from", "last_from"})
KINDS = frozenset({"app", "web"})  # an app's sign-in (POST /session) or a browser's
# Optional session fields of a sign-in bound to its account (api/revocation.py); a session
# written before they existed has none of them and is "unbound".
BINDING = frozenset({"account", "client", "security_version"})
SESSION_FIELDS = {"family", "refresh_sha256", "access_expires_at", "refresh_expires_at",
                  "expires_at"}


class DeviceFileError(Exception):
    """The registry (or the legacy single-token file) cannot be read as written."""


class ReservedName(ValueError):
    """A device name in `RESERVED`, refused for a sign-in or a pairing."""

    def __init__(self, name: str) -> None:
        super().__init__(f"device name {name!r} is reserved for the bot's own access; use "
                         "another name")
        self.name = name


@dataclass(frozen=True)
class Session:
    """A signed-in device's tokens (api/sessions.py): digests and expiries only."""

    family: str  # public id shared by every refresh token of this sign-in
    refresh_sha256: str  # digest of the one live refresh token; every earlier one is retired
    access_expires_at: datetime
    refresh_expires_at: datetime
    expires_at: datetime  # the sign-in's own end: no refresh carries it past this
    # base64 of the step-up public key this sign-in registered (api/stepup.py); a public key,
    # not a secret. None: the device sent none and cannot turn live trading on.
    step_up_key: str | None = None
    # The grant's account (`sub`) and app (`client_id`), and the account's security version the
    # grant carried (0 when it carried none). All None for an unbound sign-in made before
    # sessions were bound; api/revocation.py decides what each may still do.
    account: str | None = None
    client: str | None = None
    security_version: int | None = None
    about: About | None = None  # display only; never decides access
    step_up_attested: bool = False  # Apple attested our app on a real device sent `step_up_key`
    # base64 of the public key the refresh token is bound to (api/dpop.py); a public key, not a
    # secret. The token is then not replaced at a refresh. None: unbound, replaced at each one.
    refresh_key: str | None = None


@dataclass(frozen=True)
class About:
    """What a signed-in device said about itself, for the owner's device list (GET /devices).
    Self-reported and display only: nothing here decides access. Each text field is None when
    the device sent none or sent one out of shape (api/devicelist.py checks the shapes)."""

    kind: str  # one of KINDS
    model: str | None  # an app's hardware model ("iPhone17,1") or a browser's name ("Safari")
    os: str | None  # "iOS 26.1", "macOS 26.1"; a browser's system without its version
    app: str | None  # the app's Tickr-App header ("ios 1.0 (42)"); None for a browser
    signed_in_at: datetime
    # The client address the sign-in came from and the one its token was last used from (the
    # proxy's X-Forwarded-For, api/authlimit.py). Personal data: kept with the sign-in only, so
    # they go when it ends, shown only after a fresh step-up (POST /devices/places), never
    # logged. None: not recorded (off, or a sign-in made before).
    signed_in_from: str | None = None
    last_from: str | None = None


@dataclass(frozen=True)
class Device:
    name: str
    sha256: str  # hex digest of the device's bearer token, never the token
    created_at: datetime
    last_used_at: datetime | None  # last authenticated request, to the minute; None = never
    session: Session | None = None  # set for a device signed in with an account grant


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def valid_name(name: str) -> bool:
    return NAME.match(name) is not None


# Names of browser sessions (api/websession.py); only POST /web/session makes one.
WEB_PREFIX = "web-"


def refuse_reserved(name: str) -> None:
    """ReservedName when `name` is one of the bot's own (`RESERVED`) or a browser session's."""
    if name in RESERVED or name.startswith(WEB_PREFIX):
        raise ReservedName(name)


def match(devices: tuple[Device, ...], token: str) -> Device | None:
    """The device whose token this is, or None. Every stored digest is compared in constant
    time and none is skipped, so the answer's timing depends neither on the token nor on which
    device (if any) it belongs to."""
    presented = digest(token)
    found = None
    for device in devices:
        if hmac.compare_digest(presented, device.sha256):
            found = device
    return found


def used(devices: tuple[Device, ...], name: str, now: datetime,
         address: str | None = None) -> tuple[Device, ...] | None:
    """The registry with `name` marked used at `now`, kept to the minute so a busy phone does
    not rewrite the file on every request, and, given an `address`, used from it (a signed-in
    device's `About.last_from`), moved with the minute too: a client whose requests alternate
    between two addresses writes the file at most once a minute. None when nothing changes."""
    minute = now.astimezone(UTC).replace(second=0, microsecond=0)
    changed = False
    out = []
    for device in devices:
        if device.name == name and device.last_used_at != minute:
            moved = replace(device, last_used_at=minute)
            session = moved.session
            if address is not None and session is not None and session.about is not None \
                    and session.about.last_from != address:
                moved = replace(moved, session=replace(
                    session, about=replace(session.about, last_from=address)))
            changed = changed or moved != device
            device = moved
        out.append(device)
    return tuple(out) if changed else None


def without_ended_addresses(devices: tuple[Device, ...], now: datetime, *,
                            kept: bool = True) -> tuple[Device, ...] | None:
    """The registry with the addresses of every sign-in that can no longer be used dropped: an
    app's whose refresh token ran out, a browser's past its idle or absolute end; with `kept`
    false (addresses are not kept any more) those of every sign-in. Its row stays (a late
    refresh is still told the sign-in ended); None when nothing changes."""
    changed = False
    out = []
    for device in devices:
        s = device.session
        if s is not None and s.about is not None and (
                s.about.signed_in_from is not None or s.about.last_from is not None) and (
                not kept or now >= s.refresh_expires_at
                or (device.name.startswith(WEB_PREFIX) and now >= s.access_expires_at)):
            device = replace(device, session=replace(s, about=replace(
                s.about, signed_in_from=None, last_from=None)))
            changed = True
        out.append(device)
    return tuple(out) if changed else None


def with_device(devices: tuple[Device, ...], device: Device) -> tuple[Device, ...]:
    """Add `device`, replacing one of the same name (a re-paired device), keeping the order."""
    kept = tuple(d for d in devices if d.name != device.name)
    if len(kept) == len(devices):
        return (*devices, device)
    return tuple(device if d.name == device.name else d for d in devices)


def without(devices: tuple[Device, ...], name: str) -> tuple[Device, ...] | None:
    """The registry without `name`; None when no device has that name."""
    kept = tuple(d for d in devices if d.name != name)
    return None if len(kept) == len(devices) else kept


def render(devices: tuple[Device, ...]) -> str:
    return json.dumps({"devices": [_row(d) for d in devices]}, indent=1) + "\n"


def _row(d: Device) -> dict[str, object]:
    row: dict[str, object] = {
        "name": d.name,
        "sha256": d.sha256,
        "created_at": contract.format_time(d.created_at),
        "last_used_at": None if d.last_used_at is None else contract.format_time(d.last_used_at),
    }
    if d.session is not None:
        s = d.session
        session: dict[str, object] = {
            "family": s.family,
            "refresh_sha256": s.refresh_sha256,
            "access_expires_at": contract.format_time(s.access_expires_at),
            "refresh_expires_at": contract.format_time(s.refresh_expires_at),
            "expires_at": contract.format_time(s.expires_at),
        }
        if s.step_up_key is not None:
            session[STEP_UP_KEY] = s.step_up_key
        if s.step_up_attested:
            session[STEP_UP_ATTESTED] = True
        if s.refresh_key is not None:
            session[REFRESH_KEY] = s.refresh_key
        if s.account is not None:
            session["account"] = s.account
            session["client"] = s.client
            session["security_version"] = s.security_version
        if s.about is not None:
            about: dict[str, object] = {
                "kind": s.about.kind, "model": s.about.model, "os": s.about.os,
                "app": s.about.app, "signed_in_at": contract.format_time(s.about.signed_in_at)}
            if s.about.signed_in_from is not None:
                about["signed_in_from"] = s.about.signed_in_from
            if s.about.last_from is not None:
                about["last_from"] = s.about.last_from
            session[ABOUT] = about
        row["session"] = session
    return row


def _about(raw: object) -> About:
    if not isinstance(raw, dict) or not ABOUT_FIELDS <= set(raw) <= ABOUT_FIELDS | ADDRESS_FIELDS \
            or raw["kind"] not in KINDS:
        raise ValueError("about fields")
    texts = (raw["model"], raw["os"], raw["app"])
    if not all(t is None or (isinstance(t, str) and t) for t in texts):
        raise ValueError("about text")
    addresses = (raw.get("signed_in_from"), raw.get("last_from"))
    for field in ADDRESS_FIELDS & set(raw):
        if not isinstance(raw[field], str) or not plain_address(raw[field]):
            raise ValueError("about address")
    return About(raw["kind"], *texts, contract.parse_time(raw["signed_in_at"]), *addresses)


def plain_address(text: str) -> bool:
    """Whether `text` is one IP address in its own canonical form (no prefix, no zone)."""
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    zoned = isinstance(address, ipaddress.IPv6Address) and address.scope_id is not None
    return not zoned and str(address) == text


def _session(raw: object) -> Session:
    if not isinstance(raw, dict) or set(raw) - {STEP_UP_KEY, STEP_UP_ATTESTED, REFRESH_KEY, ABOUT
                                                } not in (
            SESSION_FIELDS, SESSION_FIELDS | BINDING):
        raise ValueError("session fields")
    account, client, version = raw.get("account"), raw.get("client"), raw.get("security_version")
    if "account" in raw and (not isinstance(account, str) or not account
                             or not isinstance(client, str) or not client
                             or type(version) is not int or version < 0):
        raise ValueError("session binding")
    key = raw.get(STEP_UP_KEY)
    if key is not None and not isinstance(key, str):
        raise ValueError("step_up_key")
    if key is not None:
        stepup.parse_key(key)  # BadStepUpKey is a ValueError
    if STEP_UP_ATTESTED in raw and (key is None or raw[STEP_UP_ATTESTED] is not True):
        raise ValueError("step_up_attested")
    bound_to = raw.get(REFRESH_KEY)
    if REFRESH_KEY in raw:
        if not isinstance(bound_to, str):
            raise ValueError("refresh_key")
        stepup.parse_key(bound_to)
    family, refresh = raw["family"], raw["refresh_sha256"]
    if not isinstance(family, str) or not FAMILY.match(family):
        raise ValueError("family")
    if not isinstance(refresh, str) or not HEX_DIGEST.match(refresh):
        raise ValueError("refresh_sha256")
    return Session(family, refresh, contract.parse_time(raw["access_expires_at"]),
                   contract.parse_time(raw["refresh_expires_at"]),
                   contract.parse_time(raw["expires_at"]), key, account, client, version,
                   _about(raw[ABOUT]) if ABOUT in raw else None, STEP_UP_ATTESTED in raw,
                   bound_to)


def parse(text: str) -> tuple[Device, ...]:
    """The registry file's devices; any other shape raises DeviceFileError (never guessed)."""
    try:
        document = json.loads(text)
        if not isinstance(document, dict) or set(document) != {"devices"} \
                or not isinstance(document["devices"], list):
            raise ValueError("devices")
        devices = []
        for row in document["devices"]:
            base = {"name", "sha256", "created_at", "last_used_at"}
            if not isinstance(row, dict) or set(row) not in (base, base | {"session"}):
                raise ValueError("device fields")
            name, sha, used_at = row["name"], row["sha256"], row["last_used_at"]
            if not isinstance(name, str) or not valid_name(name):
                raise ValueError("name")
            if not isinstance(sha, str) or not HEX_DIGEST.match(sha):
                raise ValueError("sha256")
            devices.append(Device(name, sha, contract.parse_time(row["created_at"]),
                                  None if used_at is None else contract.parse_time(used_at),
                                  _session(row["session"]) if "session" in row else None))
    except (ValueError, TypeError, ContractError) as exc:
        raise DeviceFileError(f"not a device list ({type(exc).__name__})") from exc
    if len({d.name for d in devices}) != len(devices):
        raise DeviceFileError("a device name appears twice")
    families = [d.session.family for d in devices if d.session is not None]
    if len(set(families)) != len(families):
        raise DeviceFileError("a refresh-token family appears twice")
    return tuple(devices)


def legacy_device(legacy_path: Path) -> Device:
    """The single phone token's hash file as the device "default", created when the file was
    last written (that is when the phone was paired), never used as far as we know."""
    try:
        sha = legacy_path.read_text("ascii").strip()
        written = datetime.fromtimestamp(legacy_path.stat().st_mtime, UTC)
    except (OSError, UnicodeDecodeError) as exc:
        raise DeviceFileError(f"the single-token hash file is unreadable "
                              f"({type(exc).__name__})") from exc
    if not HEX_DIGEST.match(sha):
        raise DeviceFileError("the single-token hash file holds no SHA-256 digest")
    return Device(LEGACY_NAME, sha, written, None)
