"""The owner's list of signed-in devices (GET /devices, devices-v1) and what a sign-in records
about the device for it (`about`).

At sign-in (POST /session, POST /web/session) and at each refresh the bot keeps what the device
says about itself: an app's hardware model, system and app version from its headers, a browser's
name and system from its User-Agent. All of it is self-reported and display only: a value out of
shape is dropped, never refused, and nothing here decides access.

The list holds the sign-ins of the caller's own account only. Each row has an opaque id, a hash
of the sign-in's refresh family, so the list never shows a device name, a token digest or the
family itself; DELETE /devices names a row by that id. No address and no place is in the list:
`places` builds the separate answer of POST /devices/places, which the server gives only after a
fresh step-up, for one showing.

Signing devices out has its own budget per calling sign-in (`SignOutBudget`): one sign-in, a
stolen one too, cannot send DELETE /devices without bound, and spending its budget never blocks
the account's other devices from signing it out.
"""

from __future__ import annotations

import hashlib
import math
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from tickr.api import devices, places
from tickr.api.authlimit import MIN_RETRY_AFTER_SECONDS
from tickr.api.contract import DeviceAddressV1, DevicePlacesV1, DevicePlaceV1, DevicesV1, DeviceV1

# The apps' own headers, sent on the sign-in and refresh routes only (their docs/api.md
# formats). An absent or malformed value is dropped.
MODEL_HEADER = "Tickr-Device-Model"
OS_HEADER = "Tickr-Device-OS"
MODEL = re.compile(r"^[A-Za-z]+[0-9]+,[0-9]+$")
OS = re.compile(r"^(iOS|iPadOS|macOS) [0-9]+(\.[0-9]+){0,2}$")
MAX_TEXT = 32  # longest model, system or app version kept, characters (the apps' header limit)
ID_TAG = b"tickr-devices-v1\n"  # domain tag of the row id hash
ID_LENGTH = 32  # hex characters of a row id (128 bits of the hash)
ID = re.compile(r"^[0-9a-f]{32}$")
NEVER = datetime.min.replace(tzinfo=UTC)  # sort key of a device never active

# A browser's name and system from its User-Agent: the first rule that matches wins. Versions are
# left out: browsers freeze or fake them.
_BROWSERS = (("Edg/", "Edge"), ("Firefox/", "Firefox"), ("FxiOS/", "Firefox"),
             ("CriOS/", "Chrome"), ("Chrome/", "Chrome"), ("Safari/", "Safari"))
_SYSTEMS = (("iPhone", "iOS"), ("iPad", "iPadOS"), ("Android", "Android"),
            ("Mac OS X", "macOS"), ("Windows", "Windows"), ("CrOS", "ChromeOS"),
            ("Linux", "Linux"))


def _shaped(value: str | None, pattern: re.Pattern[str]) -> str | None:
    if value is None or len(value) > MAX_TEXT or not pattern.match(value):
        return None
    return value


def _first(text: str, rules: tuple[tuple[str, str], ...]) -> str | None:
    return next((name for mark, name in rules if mark in text), None)


def app_about(model: str | None, system: str | None, app: str | None,
              app_pattern: re.Pattern[str], now: datetime,
              address: str | None = None) -> devices.About:
    """What an app's sign-in records from its headers, any value out of shape dropped, and the
    `address` it came from when the server keeps addresses."""
    return devices.About("app", _shaped(model, MODEL), _shaped(system, OS),
                         _shaped(app, app_pattern), now, address, address)


def web_about(user_agent: str | None, now: datetime,
              address: str | None = None) -> devices.About:
    """What a browser's sign-in records from its User-Agent (a known browser and system name, or
    None for each), and the `address` it came from when the server keeps addresses."""
    text = user_agent or ""
    return devices.About("web", _first(text, _BROWSERS), _first(text, _SYSTEMS), None, now,
                         address, address)


def refreshed(about: devices.About | None, model: str | None, system: str | None,
              app: str | None, app_pattern: re.Pattern[str]) -> devices.About | None:
    """An app's record after a refresh: a model, system or app version it sends in shape replaces
    the earlier one (the app was updated); an absent or malformed one keeps it."""
    if about is None or about.kind != "app":
        return about
    return replace(about, model=_shaped(model, MODEL) or about.model,
                   os=_shaped(system, OS) or about.os,
                   app=_shaped(app, app_pattern) or about.app)


def row_id(session: devices.Session) -> str:
    """The opaque id of a sign-in in the list: stable over its refreshes, never its family."""
    return hashlib.sha256(ID_TAG + session.family.encode("ascii")).hexdigest()[:ID_LENGTH]


@dataclass(frozen=True)
class Mine:
    """The caller's own sign-ins: (device name, session) in registry order."""

    rows: tuple[tuple[str, devices.Session], ...]


def of_account(paired: tuple[devices.Device, ...], account: str) -> Mine:
    return Mine(tuple((d.name, d.session) for d in paired
                      if d.session is not None and d.session.account == account))


def document(paired: tuple[devices.Device, ...], mine: Mine, caller: str) -> DevicesV1:
    """devices-v1: the caller's account's sign-ins, the caller's own first, then the most
    recently active."""
    used = {d.name: d.last_used_at for d in paired}
    rows = []
    for name, session in mine.rows:
        about = session.about
        rows.append(DeviceV1(
            id=row_id(session),
            kind=None if about is None else about.kind,
            model=None if about is None else about.model,
            os=None if about is None else about.os,
            app=None if about is None else about.app,
            signed_in_at=None if about is None else about.signed_in_at,
            last_active_at=used.get(name),
            this_device=name == caller))
    # The most recently active first; one never active (no request yet) last.
    rows.sort(key=lambda r: (r.last_active_at is not None, r.last_active_at or NEVER),
              reverse=True)
    rows.sort(key=lambda r: not r.this_device)
    return DevicesV1(devices=tuple(rows))


def places_document(mine: Mine, book: places.PlaceBook, attribution: str) -> DevicePlacesV1:
    """devices-places-v1: each of the caller's account's sign-ins (devices-v1 ids, registry order)
    with the addresses it keeps and the places `book` names for them now."""
    def address(text: str | None) -> DeviceAddressV1 | None:
        if text is None:
            return None
        found = book.place(text)
        if found is None:
            return DeviceAddressV1(text, None, None, None)
        return DeviceAddressV1(text, found.city, found.region, found.country)

    rows = []
    for _, session in mine.rows:
        about = session.about
        rows.append(DevicePlaceV1(row_id(session),
                                  address(None if about is None else about.signed_in_from),
                                  address(None if about is None else about.last_from)))
    return DevicePlacesV1(places=tuple(rows),
                          attribution=attribution if book.configured else None)


def names(mine: Mine, wanted: str | None, caller: str) -> tuple[str, ...] | None:
    """The device names DELETE /devices ends: the one row whose id is `wanted` (None when no row
    of the account has it), or with `wanted` None every row but the caller's own."""
    if wanted is None:
        return tuple(name for name, _ in mine.rows if name != caller)
    found = tuple(name for name, session in mine.rows if row_id(session) == wanted)
    return found or None


class SignOutBudget:
    """At most `limit` DELETE /devices calls per sign-in (its refresh family) in any
    `window_seconds`, in memory and shared by both listeners. `take` counts a call before it acts,
    whatever its answer (204, 404 or 409), so probing ids spends the budget too; a sign-in over it
    is refused until its oldest counted call leaves the window. Memory: one entry per sign-in that
    called within the window."""

    def __init__(self, limit: int, window_seconds: int,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._limit = limit
        self._window = window_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._calls: dict[str, deque[float]] = {}

    def take(self, caller: str) -> int | None:
        """Count one call of `caller`: None when it may go ahead, else the whole seconds (at
        least one) until it may."""
        with self._lock:
            now = self._clock()
            for other in [a for a, calls in self._calls.items() if calls[-1] <= now - self._window]:
                del self._calls[other]  # every call of that sign-in has left the window
            calls = self._calls.setdefault(caller, deque())
            while calls and calls[0] <= now - self._window:
                calls.popleft()
            if len(calls) >= self._limit:
                return max(MIN_RETRY_AFTER_SECONDS, math.ceil(calls[0] + self._window - now))
            calls.append(now)
            return None
