"""The broker grant check (api/brokergrant.py) against grants signed here with a fresh RSA key."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from tickr.api import brokergrant, signin
from tickr.api.brokergrant import Action, BrokerGrantRefused, RemoveMode, Rules

NOW = datetime(2026, 11, 30, 15, 0, tzinfo=UTC)
IAT = int(NOW.timestamp())
RULES = Rules(issuer="https://tickr.bot", audience="https://api.tickr.bot/broker",
              owners=frozenset({"1"}), environments=frozenset({"sandbox", "production"}),
              max_lifetime_seconds=60, max_read_lifetime_seconds=600, clock_skew_seconds=5)
PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KEY = signin.load_key(PRIVATE.public_key().public_bytes(
    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode())
ENVELOPE = "e" * 43
OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _token(claims: dict, header: dict | None = None, private=PRIVATE) -> str:
    head = _b64(json.dumps(header or {"alg": "RS256", "typ": "tickr-broker+jwt"}).encode())
    body = _b64(json.dumps(claims).encode())
    signature = private.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{_b64(signature)}"


def _claims(action: str = "create", **extra) -> dict:
    claims = {"iss": "https://tickr.bot", "aud": "https://api.tickr.bot/broker", "sub": "1",
              "scope": "broker", "action": action, "environment": "sandbox", "iat": IAT,
              "exp": IAT + 60, "jti": "g-1"}
    if action in ("create", "select", "remove"):
        claims["generation"] = 3
    if action == "create":
        claims["envelope"] = ENVELOPE
    if action == "select":
        claims["attempt"] = "att-1"
    if action == "remove":
        claims["mode"] = "when_flat"
    claims.update(extra)
    return {k: v for k, v in claims.items() if v is not ...}


def _check(claims: dict, action: Action = Action.CREATE, **kw) -> brokergrant.BrokerGrant:
    return brokergrant.check(_token(claims, **kw), KEY, RULES, action, NOW)


def test_each_action_reads_its_own_claims():
    created = _check(_claims("create"))
    assert (created.owner, created.action, created.environment, created.generation,
            created.attempt, created.mode, created.jti) == (
        "1", Action.CREATE, "sandbox", 3, None, None, "g-1")
    assert created.envelope == ENVELOPE
    assert created.expires_at == NOW + timedelta(seconds=60)
    assert _check(_claims("create", generation=None)).generation is None  # first key
    assert _check(_claims("select"), Action.SELECT).attempt == "att-1"
    assert _check(_claims("remove"), Action.REMOVE).mode is RemoveMode.WHEN_FLAT
    assert _check(_claims("read"), Action.READ).generation is None


@pytest.mark.parametrize(("claims", "action", "cause"), [
    (_claims(iss="https://evil"), Action.CREATE, "issuer"),
    (_claims(aud=["https://api.tickr.bot/broker"]), Action.CREATE, "audience"),
    (_claims(aud="https://api.tickr.bot"), Action.CREATE, "audience"),
    (_claims(scope="broker bot"), Action.CREATE, "scope"),
    (_claims(scope="bot"), Action.CREATE, "scope"),
    (_claims(sub="2"), Action.CREATE, "account"),
    (_claims(jti=""), Action.CREATE, "no id"),
    (_claims("create"), Action.REMOVE, "not for remove"),
    (_claims("read"), Action.CREATE, "not for create"),
    (_claims(environment="paper"), Action.CREATE, "environment"),
    (_claims(envelope=...), Action.CREATE, "sealed key"),
    (_claims(envelope="e" * 44), Action.CREATE, "sealed key"),
    (_claims("remove", envelope=ENVELOPE), Action.REMOVE, "no envelope"),
    (_claims(generation=...), Action.CREATE, "generation"),
    (_claims(generation=0), Action.CREATE, "generation"),
    (_claims(generation=True), Action.CREATE, "generation"),
    (_claims(generation="3"), Action.CREATE, "generation"),
    (_claims("read", generation=3), Action.READ, "generation"),
    (_claims("select", attempt=...), Action.SELECT, "attempt"),
    (_claims("create", attempt="att-1"), Action.CREATE, "attempt"),
    (_claims("remove", mode="later"), Action.REMOVE, "removal mode"),
    (_claims("remove", mode=...), Action.REMOVE, "removal mode"),
    (_claims("select", mode="now"), Action.SELECT, "removal mode"),
    (_claims(client_id="tickr-ios"), Action.CREATE, "claim"),
    (_claims(exp=IAT + 61), Action.CREATE, "longer"),
    (_claims(iat=IAT - 120, exp=IAT - 60), Action.CREATE, "expired; ask again"),
])
def test_each_wrong_grant_is_refused_with_its_one_cause(claims, action, cause):
    token = _token(claims)
    with pytest.raises(BrokerGrantRefused) as refused:
        brokergrant.check(token, KEY, RULES, action, NOW)
    assert cause in refused.value.cause
    assert token not in refused.value.cause


@pytest.mark.parametrize("header", [{"alg": "RS256"}, {"alg": "RS256", "typ": "JWT"},
                                    {"alg": "RS256", "typ": "at+jwt"}])
def test_only_a_typed_broker_grant_is_accepted(header):
    with pytest.raises(BrokerGrantRefused, match="not a broker grant"):
        _check(_claims(), header=header)


def test_a_grant_signed_by_another_key_is_refused():
    with pytest.raises(BrokerGrantRefused, match="signature"):
        _check(_claims(), private=OTHER)


def test_a_sign_in_grant_is_never_a_broker_grant_and_back():
    sign_in = {"iss": "https://tickr.bot", "aud": "https://api.tickr.bot/broker", "sub": "1",
               "scope": "broker", "token_use": "access", "client_id": "tickr-ios",
               "iat": IAT, "exp": IAT + 60, "jti": "g-2"}
    with pytest.raises(BrokerGrantRefused):
        _check(sign_in, header={"alg": "RS256", "typ": "at+jwt"})
    sign_in_rules = signin.Rules(
        issuer="https://tickr.bot", audience="https://api.tickr.bot", scope="bot",
        clients=frozenset({"tickr-ios"}), accounts=frozenset({"1"}), max_lifetime_seconds=60,
        clock_skew_seconds=5)
    with pytest.raises(signin.SignInRefused):
        signin.check(_token(_claims()), KEY, sign_in_rules, NOW)


def test_the_used_grant_digest_is_the_sign_in_one():
    assert brokergrant.jti_digest("g-1") == signin.jti_digest("g-1")
    assert "g-1" not in brokergrant.jti_digest("g-1")


def test_only_a_read_may_live_as_long_as_a_change_takes():
    longest = RULES.max_read_lifetime_seconds
    assert _check(_claims("read", exp=IAT + longest), Action.READ).action is Action.READ
    with pytest.raises(BrokerGrantRefused):
        _check(_claims("read", exp=IAT + longest + 1), Action.READ)
    with pytest.raises(BrokerGrantRefused):
        _check(_claims("create", exp=IAT + longest))
