"""The tickr.bot site's browser session on the remote port: an HttpOnly cookie, never a token
the page's JavaScript can read.

The site runs the sign-in ceremony at tickr-auth with a web client and gets a 60-second grant
whose audience only this route accepts (`[api] web_signin_audience`). POST /web/session redeems
it once, like POST /session, and the bot keeps the browser as a signed-in device of the device
list (name `web-<8 hex>`, bound to the grant's account, client and security version), so
revocation floors, sweeps, sign-out-everywhere and the devices list treat it like an app. The
device's bearer digest is the cookie secret's; the device has no refresh token anyone holds.

The cookie: `__Host-` name, Secure, HttpOnly, SameSite=Strict, Path=/, no Domain. Its value is
not rotated during a session (one value from sign-in to sign-out), so parallel tabs and a lost
answer never strand or revive a session; it ends at the absolute limit (`[api]
web_absolute_seconds`) whatever happens, or after `[api] web_idle_seconds` without owner
activity. Only a POST ACTIVE_ROUTE request on the page's live socket (the page sends it on what
the owner does, never on its own) moves the idle end, and at most once per `[api]
web_activity_write_seconds`.

Over HTTP a cookie authorizes only POST /web/session/end. Every such request must come from
`[api] web_origin` exactly and carry CSRF_HEADER, which no form or simple request can send, so
the browser preflights it; CORS answers only that origin. The page reads over the live socket
(GET /live, api/live.py): the browser sends the cookie with the upgrade, and because a WebSocket
takes no header of the page's own, the exact Origin, which no page can choose, is what keeps
other sites out. That socket reads and watches only the GET routes in `[api] web_read_routes`
and runs nothing but ACTIVE_ROUTE; while it reads /devices, DELETE /devices (signing the
account's other devices out); while it reads /account/onboarding, POST
/account/onboarding/tour-seen (marking the account's first-run tour seen); and, while `[api]
web_broker_keys_enabled`, POST /broker/key, which the credentials worker carries out only with a
grant of a fresh passkey (api/keyrelay.py). Live trading and commands are never reachable from a
web session. A web session's secret is never accepted as a bearer token, and an app's bearer token
never opens a web route.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from http.cookies import CookieError, SimpleCookie

from tickr.api import keyrelay, signin
from tickr.api.devices import WEB_PREFIX, Device, Session, digest
from tickr.api.sessions import FAMILY_BYTES

SESSION_ROUTE = "/web/session"  # POST {grant}: sign the browser in
END_ROUTE = "/web/session/end"  # POST {}: sign it out
ACTIVE_ROUTE = "/web/session/active"  # POST on the live socket only: the owner did something
CSRF_HEADER = "X-Tickr-Web"  # must be "1" on every web request; forces a CORS preflight
CSRF_VALUE = "1"
NAME_PREFIX = WEB_PREFIX  # web session device names: web-<NAME_BYTES * 2 hex>
NAME_BYTES = 4
ALLOWED_HEADERS = ("Content-Type", CSRF_HEADER)


@dataclass(frozen=True)
class WebRules:
    """`[api] web_*` from config/bot.toml; None in ApiSettings while web sessions are off."""

    origin: str  # the site's exact origin, https://tickr.bot
    signin: signin.Rules  # the grant checks, with the web audience and web clients
    key: signin.PublicKey  # the site issuer's pinned key ([api] web_signin_key_file)
    cookie_name: str
    idle_seconds: int
    absolute_seconds: int
    activity_write_seconds: int
    cors_max_age_seconds: int
    read_routes: frozenset[str]  # GET paths the page's live socket may read and watch
    # where POST /broker/key on that socket goes; None while [api] web_broker_keys_enabled is false
    keys: keyrelay.RelaySettings | None = None
    # what a places proof must say (POST /devices/places on that socket); None while the page may
    # not ask ([api] web_places_proof_audience "", or device addresses off)
    places: signin.LiveRules | None = None


def new_device(now: datetime, rules: WebRules, token_bytes: int) -> tuple[Device, str]:
    """A new web session device and its cookie secret (returned once, never stored)."""
    secret = secrets.token_urlsafe(token_bytes)
    ends = now + timedelta(seconds=rules.absolute_seconds)
    idle_end = min(now + timedelta(seconds=rules.idle_seconds), ends)
    # No refresh token is ever handed out: the digest is of random bytes nobody holds.
    unheld = digest(secrets.token_urlsafe(token_bytes))
    session = Session(secrets.token_hex(FAMILY_BYTES), unheld, idle_end, ends, ends)
    name = f"{NAME_PREFIX}{secrets.token_hex(NAME_BYTES)}"
    return Device(name, digest(secret), now, None, session), secret


def is_web(device: Device) -> bool:
    """Whether `device` is a browser session. Only POST /web/session makes a name with
    NAME_PREFIX (an app sign-in or pairing may not take one), so this holds also while web
    sessions are switched off: such a device's secret never works as a bearer token."""
    return device.name.startswith(NAME_PREFIX)


def touched(device: Device, now: datetime, rules: WebRules) -> Device | None:
    """The device with its idle end moved for owner activity, or None when it need not be
    written yet (moved less than `activity_write_seconds` ago). Never past the absolute end."""
    session = device.session
    if session is None:
        return None
    idle_end = min(now + timedelta(seconds=rules.idle_seconds), session.expires_at)
    if (idle_end - session.access_expires_at).total_seconds() < rules.activity_write_seconds:
        return None
    return replace(device, session=replace(session, access_expires_at=idle_end))


def cookie_secret(header: str | None, rules: WebRules) -> str | None:
    """The session cookie's value from a Cookie header, or None (absent, unreadable, empty)."""
    if not header:
        return None
    jar: SimpleCookie = SimpleCookie()
    try:
        jar.load(header)
    except CookieError:
        return None
    morsel = jar.get(rules.cookie_name)
    return morsel.value if morsel is not None and morsel.value else None


def set_cookie(rules: WebRules, secret: str) -> str:
    return (f"{rules.cookie_name}={secret}; Max-Age={rules.absolute_seconds}; Path=/; Secure; "
            "HttpOnly; SameSite=Strict")


def clear_cookie(rules: WebRules) -> str:
    return f"{rules.cookie_name}=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Strict"


def cors_headers(rules: WebRules) -> dict[str, str]:
    """On every answer to a request from the site's origin, refusals included."""
    return {"Access-Control-Allow-Origin": rules.origin,
            "Access-Control-Allow-Credentials": "true", "Vary": "Origin"}


def preflight_headers(rules: WebRules) -> dict[str, str]:
    return {**cors_headers(rules), "Access-Control-Allow-Methods": "POST",
            "Access-Control-Allow-Headers": ", ".join(ALLOWED_HEADERS),
            "Access-Control-Max-Age": str(rules.cors_max_age_seconds)}


def allowed(method: str, path: str) -> bool:
    """Whether a web request over HTTP may go to `path` at all (before its cookie is checked)."""
    return method == "POST" and path in (SESSION_ROUTE, END_ROUTE)
