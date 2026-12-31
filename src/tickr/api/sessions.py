"""The tokens of a device signed in with an account grant (POST /session): a short-lived access
token and a rotating refresh token.

Sign-in gives the device both. The access token is its bearer token on every request until
`access_expires_at`. Before then (or after) the app trades the refresh token for a new pair at
POST /session/refresh: the presented refresh token is retired in the same write that records the
new one, so at most one refresh token per device is ever live. A refresh token is
`<family>.<secret>`: the family is a public id shared by every refresh token of one sign-in, so
a retired token is told from an unknown one without keeping a digest of every token ever
issued. A retired token presented again means a copy exists (or the device lost the answer to
its own refresh): the whole sign-in is revoked and the owner alerted. Nothing here outlives the
sign-in's own end (`expires_at`); after it the device signs in again.

A refresh token bound to a key of its device (`Session.refresh_key`, api/dpop.py) is not
replaced: each refresh proves the key instead, and gives a new access token and a later
`refresh_expires_at`. No token is ever retired, so a lost answer costs the device nothing. The
right token without a proof by its key means a copy exists, but it buys nothing: it is refused
and reported (`RefreshRefused.unproven`), and the sign-in stays.

Only digests are stored (api/devices.py); the tokens leave this module once, in `Issued`, for
the one answer that carries them. Callers hold the pairing locks around the read-modify-write.
"""

from __future__ import annotations

import hmac
import secrets
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from tickr.api.devices import FAMILY, Device, Session, digest

FAMILY_BYTES = 16  # a family id: 16 random bytes, 32 hex characters (devices.FAMILY)
SEPARATOR = "."  # between family and secret; token_urlsafe never writes one


@dataclass(frozen=True)
class Lifetimes:
    """How long each token lives, from `[api]` in config/bot.toml."""

    access_seconds: int
    refresh_seconds: int
    session_seconds: int


@dataclass(frozen=True)
class Issued:
    """A new token pair, for the one answer that carries it; never stored or logged."""

    access_token: str
    refresh_token: str
    access_expires_at: datetime
    refresh_expires_at: datetime


class RefreshRefused(Exception):
    """A refresh token that buys nothing, with the one cause the app is told. `revoked` names
    the device whose sign-in it ended (a retired token presented again, or an expired sign-in),
    or is None when the token belongs to no device. `reused` tells a retired token presented
    again (a copy may exist) from a sign-in that simply ran out. `unproven` is the device whose
    bound token came without its key: a copy exists, but it buys nothing, so the sign-in stays."""

    def __init__(self, cause: str, revoked: str | None = None, reused: bool = False,
                 unproven: Device | None = None):
        super().__init__(cause)
        self.unproven = unproven
        self.cause = cause
        self.revoked = revoked
        self.reused = reused


def sign_in(name: str, now: datetime, lifetimes: Lifetimes, token_bytes: int,
            refresh_key: str | None = None) -> tuple[Device, Issued]:
    """A new signed-in device `name` with its first token pair, the refresh token bound to
    `refresh_key` when the device proved one."""
    family = secrets.token_hex(FAMILY_BYTES)
    expires_at = now + timedelta(seconds=lifetimes.session_seconds)
    issued, session = _pair(family, now, expires_at, lifetimes, token_bytes)
    return Device(name, digest(issued.access_token), now, None,
                  replace(session, refresh_key=refresh_key)), issued


def refresh(devices: tuple[Device, ...], presented: str, now: datetime, lifetimes: Lifetimes,
            token_bytes: int, proven: str | None = None) -> tuple[tuple[Device, ...], Issued]:
    """The registry with the presented refresh token's device given a new pair, and that pair;
    a bound token stays the same in both. `proven` is the key the request proved, if any.
    Raises RefreshRefused; when it names a revoked device, the caller removes it."""
    device, session = signed_in(devices, presented)
    held = is_current(session, presented)
    if not held and session.refresh_key is not None:
        # A bound sign-in has had one refresh token only, so this one was never issued: it
        # shows no copy, and anyone who knows the family could otherwise end the sign-in.
        raise RefreshRefused("this refresh token was never issued; sign in again")
    if not held:
        raise RefreshRefused("this refresh token was used already, so a copy of it may exist: "
                             "the device is signed out; sign in again", device.name, reused=True)
    if now >= session.refresh_expires_at or now >= session.expires_at:
        raise RefreshRefused("the sign-in has expired; sign in again", device.name)
    if session.refresh_key is not None and proven != session.refresh_key:
        raise RefreshRefused("this refresh token needs a proof by the key of its device",
                             unproven=device)
    issued, renewed = _pair(session.family, now, session.expires_at, lifetimes, token_bytes)
    if session.refresh_key is not None:
        issued = replace(issued, refresh_token=presented)
        renewed = replace(renewed, refresh_sha256=session.refresh_sha256)
    # The step-up key, the binding and the device's record belong to the sign-in, not to one
    # token pair: a refresh keeps them.
    fresh = replace(device, sha256=digest(issued.access_token),
                    session=replace(renewed, step_up_key=session.step_up_key,
                                    step_up_attested=session.step_up_attested,
                                    account=session.account, client=session.client,
                                    security_version=session.security_version,
                                    about=session.about, refresh_key=session.refresh_key))
    return tuple(fresh if d.name == device.name else d for d in devices), issued


def signed_in(devices: tuple[Device, ...], presented: str) -> tuple[Device, Session]:
    """The device whose sign-in the refresh token `presented` names, and that sign-in; whether the
    token is its current one is not checked. Raises RefreshRefused, naming no device, for a
    malformed token or one of no sign-in here."""
    family, sep, secret = presented.partition(SEPARATOR)
    if not sep or not FAMILY.match(family) or not secret:
        raise RefreshRefused("not a refresh token")
    for device in devices:
        if device.session is not None and device.session.family == family:
            return device, device.session
    raise RefreshRefused("this refresh token belongs to no signed-in device; sign in again")


def is_current(session: Session, presented: str) -> bool:
    """Whether `presented` is the sign-in's current refresh token."""
    return hmac.compare_digest(digest(presented), session.refresh_sha256)


def access_expired(device: Device, now: datetime) -> bool:
    """Whether a signed-in device's access token has run out (a paired device's never does)."""
    return device.session is not None and now >= device.session.access_expires_at


def _pair(family: str, now: datetime, expires_at: datetime, lifetimes: Lifetimes,
          token_bytes: int) -> tuple[Issued, Session]:
    access = secrets.token_urlsafe(token_bytes)
    refresh_token = f"{family}{SEPARATOR}{secrets.token_urlsafe(token_bytes)}"
    access_at = min(now + timedelta(seconds=lifetimes.access_seconds), expires_at)
    refresh_at = min(now + timedelta(seconds=lifetimes.refresh_seconds), expires_at)
    issued = Issued(access, refresh_token, access_at, refresh_at)
    return issued, Session(family, digest(refresh_token), access_at, refresh_at, expires_at)
