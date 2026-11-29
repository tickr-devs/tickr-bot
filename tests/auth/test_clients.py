"""The app or site a sign-in is for is bound when the ceremony starts, and decides the grant's
audience: the site's grants are refused by the bot's POST /session, the apps' by its web route."""

from __future__ import annotations

import base64
import json
import tomllib
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from authenticator import OWNER
from conftest import CONFIG
from test_factors import GOOD, _code, _enrolled
from test_factors import factors as factors  # noqa: F401 - the fixture

from tickr.api import signin
from tickr.auth import config, grant, passkey


def _claims(token):
    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def _web(cfg):
    return replace(cfg, grant=replace(cfg.grant, web_enabled=True))


def test_a_passkey_sign_in_carries_the_client_of_its_challenge(cfg, setup):
    store, device = setup
    challenge = passkey.challenge(store, cfg.passkey, client="tickr-mac")["challenge"]
    assert passkey.sign_in(store, cfg.passkey, device.assertion(challenge)).client == "tickr-mac"


def test_a_password_sign_in_carries_its_client_to_the_second_step(factors, cfg):  # noqa: F811
    f, store, device = factors
    now = datetime.now(UTC)
    secret = _enrolled(factors, cfg, device, now)
    later = now + timedelta(seconds=cfg.totp.step_seconds)  # the enrolment used now's step
    pending = f.password_sign_in("owner@example.invalid", GOOD, now=later, client="tickr-ios")
    signed = f.totp_sign_in(pending, _code(secret, cfg, later), now=later)
    assert (signed.account.id, signed.client) == (OWNER, "tickr-ios")


def test_web_and_app_grants_have_different_audiences(cfg, rsa_key):
    web = _web(cfg)
    signer = grant.signer(rsa_key, web.grant)
    now = datetime.now(UTC)
    app_grant, _ = signer.grant(OWNER, "tickr-ios", now, 0)
    web_grant, _ = signer.grant(OWNER, "tickr-web", now, 0)
    assert _claims(app_grant)["aud"] == web.grant.audience
    assert _claims(web_grant)["aud"] == web.grant.web_audience
    # The bot's POST /session (app audience, app clients) refuses the site's grant.
    key = signin.load_key(grant.public_pem(signer).decode())
    rules = signin.Rules(issuer=web.grant.issuer, audience=web.grant.audience,
                         scope=web.grant.scope, clients=frozenset(web.grant.clients),
                         accounts=frozenset({OWNER}), max_lifetime_seconds=60,
                         clock_skew_seconds=5)
    assert signin.check(app_grant, key, rules, now).client == "tickr-ios"
    with pytest.raises(signin.SignInRefused):
        signin.check(web_grant, key, rules, now)
    assert web.grant.signing_clients() == ("tickr-ios", "tickr-mac", "tickr-web")
    assert cfg.grant.signing_clients() == ("tickr-ios", "tickr-mac")  # web is off as shipped


def test_web_clients_and_audience_must_stay_apart(tmp_path):
    raw = tomllib.loads(CONFIG.read_text("utf-8"))
    raw["grant"]["web_clients"] = ["tickr-ios"]
    with pytest.raises(config.ConfigError, match="web_clients"):
        config.parse(raw, tmp_path)
    raw = tomllib.loads(CONFIG.read_text("utf-8"))
    raw["grant"]["web_audience"] = raw["grant"]["audience"]
    with pytest.raises(config.ConfigError, match="web_audience"):
        config.parse(raw, tmp_path)


def test_an_empty_web_audience_or_client_is_refused(tmp_path):
    for key, value in (("web_audience", ""), ("web_clients", [""]), ("web_clients", [])):
        raw = tomllib.loads(CONFIG.read_text("utf-8"))
        raw["grant"][key] = value
        with pytest.raises(config.ConfigError, match=key):
            config.parse(raw, tmp_path)
