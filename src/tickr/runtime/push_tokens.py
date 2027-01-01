"""The apps' APNs tokens: one per paired device and token kind, registered at POST /push-token.

The kind (`PushTokenKind`) says what the token is for: `alert` (the device token the alert
sender pushes to), `activity_start` (a Live Activity push-to-start token) or `activity_update`
(one Live Activity's update token). The alert sender pushes to `alert` tokens, the Live Activity
publisher (`runtime/live_activity.py`) to the activity kinds.

The store is one JSON file under data_dir (`[alerts] push_tokens_file`, 0600, written atomically):
`{"schema_version": 4, "devices": {"<device name>": {"<kind>": {"token", "environment",
"bundle_id", "platform", "registered_at", "expires_at", "family"}}}}`. The API is its writer;
the push sender reads it on each alert and removes a token APNs says is gone (410 or
BadDeviceToken).

`expires_at` is when the registering device is signed out unless it refreshes: its live refresh
token's end (`Session.refresh_expires_at` in api/devices.py, which never passes the sign-in's own
`expires_at`; `sessions.refresh` refuses at the earlier of the two, so this one), moved forward at
each refresh (`renew`). It is null for a device whose access does not expire (a paired device,
`LOCAL`, the Simulator). A token past it is never pushed to: the senders skip it and drop it
(`drop_expired`), so a signed-in device that stopped refreshing stops receiving pushes when it
could no longer refresh, whether or not it ever calls the API again. The sender that drops them
says so once, as a `device-session` line in the alerts feed (`alerts.ended_to_feed`), which the
watchdog relays.

A device key is the name of the device that registered the token, as the API authorized it: the
paired or signed-in device's name in `api/devices.py`, `LOCAL` for the Mac's own app on the local
port (no token there), or the Simulator's reserved name. The name stays the same while a signed-in
device's access tokens rotate at each refresh, so its registration survives a refresh (the
expiry moves forward with it); signing the device out or revoking it, or its
name being taken by a new sign-in or pairing, drops its tokens (`remove_device`). Schema 1 keyed
devices by the SHA-256 of their bearer token, which changes at every refresh; schema 2 carried no
sign-in expiry. Such a file is refused (`OldSchema`), never completed by guessing: delete it and
each app registers again at its next launch.

`family` is the sign-in that registered the token (`Session.family` in api/devices.py, the same
across its refreshes), null for a device without one (paired, `LOCAL`, the Simulator). A sweep
(`keep_devices`) keeps a token only while that same sign-in still holds the name, so a name taken
by a new sign-in never keeps the earlier holder's tokens, and the new holder's are never dropped
for the old one. Schema 3 has no `family`: its entries are read with none and kept while their
name is listed, as before; each app's next registration replaces them with bound ones. A device
token is personal data: it is never logged or put in an error; `short_hash` names one in a journal
line instead.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import sys
import threading
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from tickr.api import contract
from tickr.api.contract import PushPlatform as Platform
from tickr.api.contract import PushTokenKind as Kind

# The name prefix of the site's browser sessions and of their floor key (api/devices.py
# WEB_PREFIX, api/revocation.py `floor_key`), kept here so the alert sender needs no API parser.
WEB_PREFIX = "web-"

SCHEMA_VERSION = 4
# A sign-in id as api/devices.FAMILY writes it (16 random bytes, hex); not imported from there,
# which needs the crypto libraries the alert sender runs without.
FAMILY = re.compile(r"^[0-9a-f]{32}$")
# Names that hold their tokens without being in the device list, as api/devices.LOCAL and
# api/devices.SIMULATOR write them (not imported, for the same reason as FAMILY).
UNLISTED_HOLDERS = frozenset({"local", "simulator"})
# The holder of a name whose sign-in the floors end: matches no token's family.
ENDED = ""
UNBOUND_SCHEMA = 3  # read as written: its entries carry no `family` (see above)
# Refused, never migrated: what each older schema lacks cannot be filled in without a guess.
OLD_SCHEMAS = {
    1: "keyed by bearer-token digests that change at every refresh",
    2: "its tokens carry no sign-in expiry",
}
LOCAL = "local"  # the device key of the Mac's own app: the API's LOCAL_DEVICE name
PRIVATE_MODE = 0o600  # owner read and write only (POSIX mode bits)
# An APNs device token: hex, an even number of digits. Apple documents no fixed length (32 bytes
# today), so any non-empty whole-byte hex up to the HTTP/2 path limit Apple allows is taken.
DEVICE_TOKEN = re.compile(r"^(?:[0-9a-fA-F]{2}){1,100}$")
SHORT_HASH_DIGITS = 8  # hex digits of a token's SHA-256 shown in a journal line
_FIELDS = frozenset({"token", "environment", "bundle_id", "platform"})
_ENTRY = frozenset({"token", "environment", "bundle_id", "platform", "registered_at",
                    "expires_at", "family"})
_UNBOUND_ENTRY = _ENTRY - {"family"}  # schema 3
Key = tuple[str, Kind]  # (device key, token kind): one token each


def stderr_note(line: str) -> None:
    """Where a push sender's notes go by default: one line in the process's log."""
    sys.stderr.write(line + "\n")


class StoreError(Exception):
    """The store file cannot be read as written."""


class OldSchema(StoreError):
    """A file of an older schema (`OLD_SCHEMAS`), which cannot be read without a guess."""


class BadRegistration(ValueError):
    """A POST /push-token body that is refused; the message names the field, never its value."""


@dataclass(frozen=True)
class PushToken:
    kind: Kind
    token: str  # lowercase hex; personal data, never logged
    environment: str  # the build's aps-environment, a key of [alerts] apns_hosts
    bundle_id: str  # the APNs topic, one of [alerts] apns_topics
    platform: Platform
    registered_at: datetime
    # When the registering device is signed out unless it refreshes (its refresh token's end);
    # None for a device whose access does not expire (paired, LOCAL, the Simulator). Never
    # pushed to from this time on.
    expires_at: datetime | None = None
    # The sign-in (`Session.family`) that registered it; None for a device without one, or an
    # entry of schema 3. `keep_devices` keeps a bound token only while that sign-in holds its name.
    family: str | None = None

    def expired(self, now: datetime) -> bool:
        return self.expires_at is not None and now >= self.expires_at


def short_hash(token: str) -> str:
    """A name for a device token in a journal line or error: never the token itself."""
    return hashlib.sha256(token.encode("ascii")).hexdigest()[:SHORT_HASH_DIGITS]


def parse_registration(body: dict[str, Any], topics: tuple[str, ...],
                       environments: Collection[str], now: datetime, *,
                       expires_at: datetime | None, family: str | None = None) -> PushToken:
    """The token a POST /push-token body registers, or BadRegistration naming the field.
    `kind` is optional and `alert` when left out. `expires_at` is when the registering device
    is signed out unless it refreshes (None when its access does not expire) and `family` the
    caller's sign-in (None without one), both from its authorization, never from the body."""
    if not _FIELDS <= set(body) <= _FIELDS | {"kind"}:
        raise BadRegistration('body must be exactly {"token", "environment", "bundle_id", '
                              '"platform"} and optionally "kind"')
    kind = parse_kind(body.get("kind", Kind.ALERT.value))
    token, environment = body["token"], body["environment"]
    bundle_id, platform = body["bundle_id"], body["platform"]
    if not isinstance(token, str) or not DEVICE_TOKEN.match(token):
        raise BadRegistration("token must be the device token in hex")
    if not isinstance(environment, str) or environment not in environments:
        raise BadRegistration("environment is not an APNs environment ([alerts] apns_hosts: "
                              + ", ".join(sorted(environments)) + ")")
    if not isinstance(bundle_id, str) or bundle_id not in topics:
        raise BadRegistration("bundle_id is not one of the apps' bundle ids ([alerts] "
                              "apns_topics)")
    if not isinstance(platform, str) or platform not in set(Platform):
        raise BadRegistration('platform must be "ios" or "macos"')
    return PushToken(kind, token.lower(), environment, bundle_id, Platform(platform), now,
                     expires_at, family)


def parse_kind(value: Any) -> Kind:
    """A token kind from a body or query, or BadRegistration."""
    if not isinstance(value, str) or value not in set(Kind):
        raise BadRegistration("kind must be one of " + ", ".join(k.value for k in Kind))
    return Kind(value)


def _parse(text: str) -> dict[Key, PushToken]:
    body = json.loads(text)
    if not isinstance(body, dict) or set(body) != {"schema_version", "devices"}:
        raise ValueError("keys must be exactly schema_version and devices")
    if body["schema_version"] in OLD_SCHEMAS:
        raise OldSchema(body["schema_version"])
    if body["schema_version"] not in (SCHEMA_VERSION, UNBOUND_SCHEMA):
        raise ValueError(f"schema_version {body['schema_version']!r}")
    shape = _ENTRY if body["schema_version"] == SCHEMA_VERSION else _UNBOUND_ENTRY
    if not isinstance(body["devices"], dict):
        raise ValueError("devices must be an object")
    out = {}
    for device, kinds in body["devices"].items():
        if not isinstance(kinds, dict):
            raise ValueError("a device's tokens must be an object")
        for kind_name, entry in kinds.items():
            kind = Kind(kind_name)  # ValueError for an unknown kind
            if not isinstance(entry, dict) or set(entry) != shape:
                raise ValueError("a token entry is out of shape")
            family = entry.get("family")
            if family is not None and not (isinstance(family, str) and FAMILY.match(family)):
                raise ValueError("a family is not a sign-in id")
            if not isinstance(entry["token"], str) or not DEVICE_TOKEN.match(entry["token"]):
                raise ValueError("a device token is not hex")
            if not (isinstance(entry["bundle_id"], str)
                    and isinstance(entry["environment"], str)):
                raise ValueError("a bundle_id or environment is not text")
            expires = entry["expires_at"]
            out[(device, kind)] = PushToken(kind, entry["token"], entry["environment"],
                                            entry["bundle_id"], Platform(entry["platform"]),
                                            contract.parse_time(entry["registered_at"]),
                                            None if expires is None
                                            else contract.parse_time(expires), family)
    return out


def _text(tokens: dict[Key, PushToken]) -> str:
    devices: dict[str, dict[str, Any]] = {}
    for (device, kind), t in sorted(tokens.items()):
        devices.setdefault(device, {})[kind.value] = {
            "token": t.token, "environment": t.environment, "bundle_id": t.bundle_id,
            "platform": t.platform.value, "registered_at": contract.format_time(t.registered_at),
            "expires_at": None if t.expires_at is None else contract.format_time(t.expires_at),
            "family": t.family}
    return json.dumps({"schema_version": SCHEMA_VERSION, "devices": devices},
                      indent=2, sort_keys=True) + "\n"


def _write_private(path: Path, text: str) -> None:
    """Atomically, readable by the owner only (0600) from the first byte."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_MODE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), PRIVATE_MODE)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        contract.fsync_dir(path.parent)  # the new directory entry survives a power cut too
    finally:
        tmp.unlink(missing_ok=True)


class PushTokenStore:
    """Read-modify-write under a lock held across processes: the API (register, delete) and
    the bot or watchdog (removing a token APNs refused) are different processes writing the
    same file. Each read-modify-write holds this process's lock and an exclusive `flock` on a
    sibling lock file (the store itself is replaced atomically, so it cannot carry the lock).
    An entry is removed only while it still holds that same token."""

    def __init__(self, path: Path, devices_path: Path | None = None,
                 revocation_path: Path | None = None) -> None:
        self.path = path
        self.lock_path = path.with_name(f".{path.name}.lock")
        self._lock = threading.Lock()
        # The API's device list (`[api] remote_devices_file`): who holds each name now, read at
        # every send so a recipient whose sign-in ended is never pushed to, even while its
        # tokens could not yet be dropped. None only where no API runs, so no sign-in exists.
        self.devices_path = devices_path
        # The API's revocation floors (`[api] remote_revocation_file`): a sign-in they end is
        # no holder, even before the device list drops it.
        self.revocation_path = revocation_path

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, PRIVATE_MODE)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)  # released when fd is closed
                yield
            finally:
                os.close(fd)

    def _floors(self) -> tuple[dict[str, int], bool]:
        """The API's revocation floors (api/revocation.py `load`, read the same way here):
        each account's floor and whether every unbound sign-in has ended. None recorded when
        the file is missing; StoreError when it cannot be read."""
        if self.revocation_path is None:
            return {}, False
        try:
            document = json.loads(self.revocation_path.read_text("ascii"))
        except FileNotFoundError:
            return {}, False
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise StoreError(f"floor file unreadable: {type(exc).__name__}") from None
        if not isinstance(document, dict) or set(document) != {"accounts", "unbound_revoked"} \
                or not isinstance(document["accounts"], dict) \
                or not isinstance(document["unbound_revoked"], bool) \
                or any(type(v) is not int for v in document["accounts"].values()):
            raise StoreError("floor file out of shape")
        return dict(document["accounts"]), document["unbound_revoked"]

    def holders(self) -> dict[str, str | None]:
        """Each listed device name and the sign-in (family) holding it, None for a device
        without one, ENDED for a sign-in the floors already end (its removal from the list
        may still be pending: api/revocation.py `refused`, the same rule, with a browser
        session judged by the site's floor key). Empty when the list
        is missing (nothing paired or signed in). StoreError when the list or the floors
        cannot be read. Read here without the API's parser, which needs libraries the alert
        sender runs without; only the fields used are checked."""
        if self.devices_path is None:
            return {}
        try:
            document = json.loads(self.devices_path.read_text("ascii"))
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise StoreError(f"device list unreadable: {type(exc).__name__}") from None
        floors, unbound_revoked = self._floors()
        out: dict[str, str | None] = {}
        rows = document.get("devices") if isinstance(document, dict) else None
        if not isinstance(rows, list):
            raise StoreError("device list out of shape")
        for row in rows:
            session = row.get("session") if isinstance(row, dict) else None
            family = session.get("family") if isinstance(session, dict) else None
            if not isinstance(row, dict) or not isinstance(row.get("name"), str) \
                    or (session is not None and not (isinstance(family, str)
                                                     and FAMILY.match(family))):
                raise StoreError("device list out of shape")
            if session is not None:
                account, version = session.get("account"), session.get("security_version")
                if account is None:
                    ended = unbound_revoked
                else:
                    web = row["name"].startswith(WEB_PREFIX)
                    floor = floors.get(f"{WEB_PREFIX}{account}" if web else account)
                    ended = floor is None or not isinstance(version, int) or version < floor
                if ended:
                    family = ENDED
            out[row["name"]] = family
        return out

    def phone_registered(self, now: datetime) -> bool:
        """Whether a phone or tablet whose sign-in still holds is registered for alert pushes. A
        Mac does not count (it is not carried along), nor do the local app and the Simulator.
        StoreError when the registrations, the device list or the floors cannot be read."""
        return any(t.kind is Kind.ALERT and t.platform is Platform.IOS
                   and not t.expired(now) and name not in UNLISTED_HOLDERS
                   for (name, _), t in self.held(self.read()).items())

    def current(self, tokens: dict[Key, PushToken],
                note: Callable[[str], None] | None = None) -> dict[Key, PushToken]:
        """The tokens whose name is held now by the sign-in that registered them, and the
        unbound ones whose name is listed without a sign-in (a paired device) or is the local
        app's or the Simulator's. A name a revoke took off the list keeps none, bound or not.
        While the list cannot be read, only the local app's and the Simulator's are kept.
        Without a list (`devices_path` None: no API, so no sign-in or pairing) all are kept.
        An unreadable list is told to `note` (one line, no token), stderr by default."""
        if self.devices_path is None:
            return dict(tokens)
        try:
            holders = self.holders()
        except StoreError as exc:
            (note or stderr_note)(f"push: device list unreadable ({exc}); pushing to the local app "
                              "and the Simulator only")
            return {k: t for k, t in tokens.items()
                    if t.family is None and k[0] in UNLISTED_HOLDERS}
        return self._held(tokens, holders)

    def held(self, tokens: dict[Key, PushToken]) -> dict[Key, PushToken]:
        """The same as `current`, quietly and with no fallback: StoreError while the device list
        cannot be read, for a caller that must not take the local app's tokens for all."""
        if self.devices_path is None:
            return dict(tokens)
        return self._held(tokens, self.holders())

    @staticmethod
    def _held(tokens: dict[Key, PushToken],
              holders: dict[str, str | None]) -> dict[Key, PushToken]:
        return {k: t for k, t in tokens.items()
                if (t.family is not None and holders.get(k[0]) == t.family)
                or (t.family is None and (k[0] in UNLISTED_HOLDERS
                                          or (k[0] in holders and holders[k[0]] is None)))}

    def read(self) -> dict[Key, PushToken]:
        """Every (device, kind)'s token; empty when the file is missing; StoreError when
        unreadable."""
        try:
            text = self.path.read_text("utf-8")
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeDecodeError) as exc:
            raise StoreError(f"{self.path.name} unreadable: {type(exc).__name__}") from None
        try:
            return _parse(text)
        except OldSchema as exc:
            version = exc.args[0]
            raise OldSchema(f"{self.path.name} is schema {version}, {OLD_SCHEMAS[version]}; "
                            "delete it, each app registers again at its next launch") from None
        except (ValueError, TypeError, KeyError, contract.ContractError) as exc:
            # The message never holds file content: a ValueError above names a field only.
            raise StoreError(f"{self.path.name} out of shape: {type(exc).__name__}") from None

    def register(self, device: str, token: PushToken) -> None:
        """Store `token` for `device` and its kind, replacing only that kind's earlier one. The
        same token of that kind under another device name (the device signed in again under
        a new name) is dropped: one device is pushed once."""
        with self._locked():
            tokens = {k: t for k, t in self.read().items()
                      if not (t.kind is token.kind and t.token == token.token)}
            tokens[(device, token.kind)] = token
            _write_private(self.path, _text(tokens))

    def remove(self, device: str, kind: Kind = Kind.ALERT) -> bool:
        """Drop `device`'s token of `kind`; whether there was one."""
        with self._locked():
            tokens = self.read()
            if tokens.pop((device, kind), None) is None:
                return False
            _write_private(self.path, _text(tokens))
            return True

    def remove_device(self, device: str) -> int:
        """Drop every token of `device` (signed out or revoked); how many there were."""
        with self._locked():
            tokens = self.read()
            kept = {k: t for k, t in tokens.items() if k[0] != device}
            if len(kept) < len(tokens):
                _write_private(self.path, _text(kept))
            return len(tokens) - len(kept)

    def keep_devices(self, holders: dict[str, str | None]) -> tuple[str, ...]:
        """Keep only the tokens of a listed holder: `holders` maps each device name to the
        sign-in (`Session.family`) that holds it now, None for a device without one. A token is
        dropped when its name is not listed (a sign-in that ended while its tokens could not be
        dropped) or when it is bound to another sign-in than the one holding the name now (an
        earlier holder of a reused name). An unbound token (schema 3, or a paired device's) is
        kept only while its name is held by a device without a sign-in: under a name a sign-in
        holds, nothing proves it is that sign-in's, so it goes and the app registers again at
        its next launch. The names whose tokens were dropped, sorted. Safe to repeat."""
        with self._locked():
            tokens = self.read()
            kept = {k: t for k, t in tokens.items()
                    if k[0] in holders and t.family == holders[k[0]]}
            if len(kept) < len(tokens):
                _write_private(self.path, _text(kept))
            return tuple(sorted({k[0] for k in tokens if k not in kept}))

    def bind(self, signed_in: dict[str, str]) -> int:
        """Give each unbound token (schema 3) whose name a sign-in holds now that sign-in's
        family: `signed_in` maps each name held by a sign-in to its family. The API does this
        once at start, under the pairing locks, so a token registered before binding keeps its
        recipient (the trust the earlier release gave it: a name a new sign-in took had its
        tokens dropped then). How many were bound."""
        with self._locked():
            tokens = self.read()
            bound = {k: replace(t, family=signed_in[k[0]]) for k, t in tokens.items()
                     if t.family is None and k[0] in signed_in}
            if bound:
                _write_private(self.path, _text(tokens | bound))
            return len(bound)

    def renew(self, device: str, expires_at: datetime, family: str | None) -> int:
        """Move the expiry of `device`'s expiring tokens registered by sign-in `family` to
        `expires_at` (it refreshed); how many there were. A token without an expiry is left
        without one, and one of another sign-in (an earlier holder of the name) is never
        extended."""
        with self._locked():
            tokens = self.read()
            renewed = {k: replace(t, expires_at=expires_at) for k, t in tokens.items()
                       if k[0] == device and t.expires_at is not None and t.family == family}
            if renewed:
                _write_private(self.path, _text(tokens | renewed))
            return len(renewed)

    def drop_expired(self, now: datetime) -> tuple[str, ...]:
        """Drop every token whose device is signed out by `now`; the names of the devices whose
        tokens were dropped, sorted (each once). An entry registered again or renewed meanwhile
        carries its later expiry and is kept. Under the store lock, so of two senders that see
        the same ended sign-in only one drops it and gets its name."""
        with self._locked():
            tokens = self.read()
            kept = {k: t for k, t in tokens.items() if not t.expired(now)}
            if len(kept) < len(tokens):
                _write_private(self.path, _text(kept))
            return tuple(sorted({k[0] for k in tokens if k not in kept}))

    def remove_token(self, token: str) -> bool:
        """Drop every entry still holding `token` (APNs said it is gone); whether any was."""
        with self._locked():
            devices = self.read()
            kept = {k: t for k, t in devices.items() if t.token != token}
            if len(kept) == len(devices):
                return False
            _write_private(self.path, _text(kept))
            return True
