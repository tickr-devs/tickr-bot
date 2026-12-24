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
    assert cfg.grant.signing_clients() == ("tickr-ios", "tickr-mac")  # web off in this fixture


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


# The site's requests through the real service.

@pytest.fixture
def site_service(cfg, setup, rsa_key):
    import threading
    from http.server import ThreadingHTTPServer

    from tickr.auth import server
    store, device = setup
    web = _web(cfg)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                server.handler(server.Service.build(
                                    web, store, grant.signer(rsa_key, web.grant))))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1], device, web
    httpd.shutdown()
    httpd.server_close()


def _call(port, method, path, body=None, origin=None, extra=None):
    import http.client
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Host": "api.tickr.bot", **(extra or {})}
    if origin is not None:
        headers["Origin"] = origin
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    conn.request(method, f"/auth/v1{path}", data, headers)
    response = conn.getresponse()
    payload = response.read()
    conn.close()
    return response, json.loads(payload) if payload else None


def test_the_site_may_start_only_a_site_sign_in_and_gets_cors(site_service):
    port, device, web = site_service
    site = web.server.site_origin
    answer, _ = _call(port, "OPTIONS", "/passkey/challenge", origin=site,
                      extra={"Access-Control-Request-Method": "POST"})
    assert answer.status == 204
    assert answer.getheader("Access-Control-Allow-Origin") == site
    assert answer.getheader("Access-Control-Allow-Credentials") is None  # no cookie here
    answer, body = _call(port, "POST", "/passkey/challenge", {"client": "tickr-web"}, site)
    assert answer.status == 200 and answer.getheader("Access-Control-Allow-Origin") == site
    signed, granted = _call(port, "POST", "/passkey/sign-in",
                            {"credential": device.assertion(body["challenge"])}, site)
    assert signed.status == 200 and _claims(granted["grant"])["aud"] == web.grant.web_audience
    # Each side may name only its own clients.
    assert _call(port, "POST", "/passkey/challenge", {"client": "tickr-ios"}, site)[0].status \
        == 400
    assert _call(port, "POST", "/passkey/challenge", {"client": "tickr-web"})[0].status == 400
    assert _call(port, "POST", "/password/sign-in", {"email": "a@b.c", "password": "x",
                                                    "client": "tickr-ios"}, site)[0].status == 400


def test_any_other_origin_is_refused_without_cors(site_service):
    port, _, _ = site_service
    answer, body = _call(port, "POST", "/passkey/challenge", {"client": "tickr-ios"},
                         "https://evil.example")
    assert (answer.status, body) == (403, {"error": "forbidden_origin"})
    assert answer.getheader("Access-Control-Allow-Origin") is None
    assert _call(port, "OPTIONS", "/passkey/challenge", origin="https://evil.example",
                 extra={"Access-Control-Request-Method": "POST"})[0].status == 404


def test_with_web_off_the_site_origin_is_refused(cfg, setup, rsa_key):
    import threading
    from http.server import ThreadingHTTPServer

    from tickr.auth import server
    store, _ = setup
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(server.Service.build(
        cfg, store, grant.signer(rsa_key, cfg.grant))))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        port = httpd.server_address[1]
        assert _call(port, "POST", "/passkey/challenge", {"client": "tickr-ios"},
                     cfg.server.site_origin)[0].status == 403
        assert _call(port, "OPTIONS", "/passkey/challenge", origin=cfg.server.site_origin,
                     extra={"Access-Control-Request-Method": "POST"})[0].status == 404
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_the_site_values_match_the_bots_web_session():
    """One source per value across the two services: the bot's web session accepts exactly the
    origin, audience and clients this service uses for the site."""
    from conftest import ROOT
    api = tomllib.loads((ROOT / "config" / "bot.toml").read_text("utf-8"))["api"]
    cfg = config.load(CONFIG)
    assert cfg.server.site_origin == api["web_origin"]
    assert cfg.grant.web_audience == api["web_signin_audience"]
    assert set(cfg.grant.web_clients) == set(api["web_signin_clients"])
    assert cfg.grant.issuer == api["web_signin_issuer"]  # the site's grants are this service's
    assert cfg.grant.web_enabled == api["web_session_enabled"]  # switched together
