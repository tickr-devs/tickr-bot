"""The owner's grant for one broker key action, signed by tickr-auth for tickr.bot's Broker
page and checked here by the credentials worker before it acts.

tickr-auth signs it with RS256 like the sign-in grant (`api/signin.py` checks the signature and
times), but it is a different token: its header says `typ: tickr-broker+jwt` (explicit typing,
RFC 8725 section 3.11), its audience is the broker audience, and its `scope` is exactly
`broker`, so neither grant is ever accepted in place of the other. tickr-auth issues one only to
the owner after a fresh passkey check; this module trusts that promise from the
signature and checks every claim itself:

- `action`: read | create | select | remove, and a grant does that one action only;
- `environment`: one the bot has in config;
- `generation`: the active key generation the owner saw (null = no key yet); required for
  every action that changes something, so a grant for an old view of the key does nothing;
- `envelope`: the digest of the sealed key a `create` sends (only on create,
  `broker/keyentry.py`), so whoever relays the request cannot put another key in its place;
- `attempt`: the enrollment attempt a `select` chooses from (only on select);
- `mode`: now | when_flat (only on remove).

A grant that changes something is used once: the caller spends `jti_digest(grant.jti)` before it
acts. A read grant may be used again until it expires, so a read must have no effect; it may live
longer, to watch a change from the key to the chosen account. Each refusal is a
`BrokerGrantRefused` with one cause that names a claim, never the grant itself.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from tickr.api import signin

TYPE = "tickr-broker+jwt"  # the header `typ` only a broker grant carries
SCOPE = "broker"  # the whole `scope` claim of a broker grant
CLAIMS = frozenset({"iss", "aud", "sub", "scope", "action", "environment", "iat", "exp", "jti",
                    "generation", "envelope", "attempt", "mode"})
DIGEST = re.compile(r"[A-Za-z0-9_-]{43}")  # base64url of 32 bytes, no padding


class BrokerGrantRefused(Exception):
    """The grant is not one this bot accepts; `cause` says which check failed."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


class Action(StrEnum):
    """The steps of a key change, `action` of POST /broker/key (api/keyrelay.py)."""

    READ = "read"  # the latest attempt and the key state, masked
    CREATE = "create"  # a new candidate key
    SELECT = "select"  # its account; the key takes the active one's place
    REMOVE = "remove"  # the active key, now or when flat


class RemoveMode(StrEnum):
    NOW = "now"
    WHEN_FLAT = "when_flat"


CHANGES = frozenset({Action.CREATE, Action.SELECT, Action.REMOVE})  # carry `generation`


@dataclass(frozen=True)
class Rules:
    """What a broker grant must say; the caller builds it from config."""

    issuer: str
    audience: str
    owners: frozenset[str]
    environments: frozenset[str]
    max_lifetime_seconds: int  # exp - iat of a grant that changes something, at most
    max_read_lifetime_seconds: int  # the same for a read grant, which covers a whole change
    clock_skew_seconds: int  # how far the issuer's clock may run ahead of the bot's


@dataclass(frozen=True)
class BrokerGrant:
    owner: str  # `sub`
    action: Action
    environment: str
    generation: int | None  # None: no key was active when the owner looked (or a read)
    envelope: str | None  # create only: the digest of the sealed key
    attempt: str | None  # select only
    mode: RemoveMode | None  # remove only
    jti: str
    expires_at: datetime


def check(token: str, key: signin.PublicKey, rules: Rules, action: Action,
          now: datetime) -> BrokerGrant:
    """The grant `token` carries for `action`, or BrokerGrantRefused with the first check
    that failed."""
    try:
        header, claims = signin.signed_claims(token, key)
        if header.get("typ") != TYPE:
            raise BrokerGrantRefused("the grant is not a broker grant")
        longest = rules.max_read_lifetime_seconds if action is Action.READ \
            else rules.max_lifetime_seconds
        expires_at = signin.lifetime(claims, longest, rules.clock_skew_seconds, now)
    except signin.SignInRefused as exc:
        raise BrokerGrantRefused(exc.cause.replace("; sign in again", "; ask again")) from exc
    # Claims are read only once the signature holds: nothing unsigned decides anything.
    if not set(claims) <= CLAIMS:
        raise BrokerGrantRefused("the grant carries a claim this bot does not know")
    if claims.get("iss") != rules.issuer:
        raise BrokerGrantRefused("the grant is from another issuer")
    if claims.get("aud") != rules.audience:
        raise BrokerGrantRefused("the grant is for another audience")
    if claims.get("scope") != SCOPE:
        raise BrokerGrantRefused(f"the grant's scope is not {SCOPE!r}")
    owner, jti = claims.get("sub"), claims.get("jti")
    if not isinstance(owner, str) or owner not in rules.owners:
        raise BrokerGrantRefused("this tickr.bot account may not manage broker keys")
    if not isinstance(jti, str) or not jti:
        raise BrokerGrantRefused("the grant has no id")
    if claims.get("action") != action.value:
        raise BrokerGrantRefused(f"the grant is not for {action.value}")
    environment = claims.get("environment")
    if not isinstance(environment, str) or environment not in rules.environments:
        raise BrokerGrantRefused("the grant is for an environment this bot does not have")
    return BrokerGrant(owner, action, environment, _generation(claims, action),
                       _envelope(claims, action), _attempt(claims, action),
                       _mode(claims, action), jti, expires_at)


def jti_digest(jti: str) -> str:
    """What the server keeps of a used grant's id, so a grant acts once."""
    return signin.jti_digest(jti)


def _generation(claims: dict, action: Action) -> int | None:
    if action not in CHANGES:
        if "generation" in claims:
            raise BrokerGrantRefused("a read grant carries no generation")
        return None
    if "generation" not in claims:
        raise BrokerGrantRefused("the grant does not say which key generation it changes")
    value = claims["generation"]
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise BrokerGrantRefused("the grant's generation is not a positive whole number")
    return value


def _envelope(claims: dict, action: Action) -> str | None:
    if action is not Action.CREATE:
        if "envelope" in claims:
            raise BrokerGrantRefused(f"a {action.value} grant names no envelope")
        return None
    value = claims.get("envelope")
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise BrokerGrantRefused("the grant does not name the sealed key it is for")
    return value


def _attempt(claims: dict, action: Action) -> str | None:
    if action is not Action.SELECT:
        if "attempt" in claims:
            raise BrokerGrantRefused(f"a {action.value} grant names no attempt")
        return None
    value = claims.get("attempt")
    if not isinstance(value, str) or not value:
        raise BrokerGrantRefused("the grant does not name its attempt")
    return value


def _mode(claims: dict, action: Action) -> RemoveMode | None:
    if action is not Action.REMOVE:
        if "mode" in claims:
            raise BrokerGrantRefused(f"a {action.value} grant has no removal mode")
        return None
    try:
        return RemoveMode(claims.get("mode"))
    except ValueError as exc:
        raise BrokerGrantRefused("the grant's removal mode is not now or when_flat") from exc
