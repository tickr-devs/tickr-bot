"""The site grant: a sign-in started for the site also answers a grant the tickr.bot web app
opens its own session with; a token of its own type and audience that no bot check accepts."""

from __future__ import annotations

import tomllib
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from authenticator import OWNER
from conftest import CONFIG
from test_factors import GOOD, _acknowledged, _code, _enrolled
from test_factors import factors as factors  # noqa: F401  (the fixture, used by name)
from test_live_proof import _bot_rules, _call, _parts

from tickr.auth import config, grant, server


@pytest.fixture
def site(cfg, setup, rsa_key):
    import threading
    from http.server import ThreadingHTTPServer
    store, device = setup
    on = replace(cfg, grant=replace(cfg.grant, web_enabled=True),
                 site=replace(cfg.site, enabled=True))
    started = []

    def start(rules=on):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(server.Service.build(
            rules, store, grant.signer(rsa_key, rules.grant))))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        started.append(httpd)
        return httpd.server_address[1]

    yield start, device, on
    for httpd in started:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("client", ["tickr-web", "tickr-mac"])
def test_password_then_totp_answers_a_site_grant_only_to_the_site(factors, cfg, rsa_key, client):
    import threading
    from http.server import ThreadingHTTPServer
    f, store, device = factors
    on = replace(cfg, grant=replace(cfg.grant, web_enabled=True),
                 site=replace(cfg.site, enabled=True))
    secret = _enrolled(factors, cfg, device, datetime.now(UTC) - timedelta(
        seconds=cfg.totp.step_seconds))
    _acknowledged(store)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(server.Service.build(
        on, store, grant.signer(rsa_key, on.grant), f)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    origin = {} if client == "tickr-web" else {"origin": None}  # an app sends no Origin
    try:
        port = httpd.server_address[1]
        status, body = _call(port, "/password/sign-in", {"email": "owner@example.invalid",
                                                         "password": GOOD, "client": client},
                             **origin)
        assert status == 200 and body["second_step"] == "totp", body
        status, answer = _call(port, "/totp/sign-in", {
            "pending": body["pending"], "code": _code(secret, cfg, datetime.now(UTC))}, **origin)
        assert status == 200, answer
        if client == "tickr-web":
            header, claims = _parts(answer["site_grant"])
            assert header["typ"] == grant.SITE_TYPE and claims["client_id"] == client
            assert answer["site_expires_in"] == on.site.grant_lifetime_seconds
        else:
            assert "site_grant" not in answer and "site_expires_in" not in answer
    finally:
        httpd.shutdown()
        httpd.server_close()


def _signed_in(port, device, client="tickr-web"):
    origin = {} if client == "tickr-web" else {"origin": None}  # an app sends no Origin
    _, body = _call(port, "/passkey/challenge", {"client": client}, **origin)
    return _call(port, "/passkey/sign-in", {"credential": device.assertion(body["challenge"])},
                 **origin)


def test_a_site_sign_in_answers_a_site_grant_beside_the_web_grant(site):
    start, device, on = site
    status, answer = _signed_in(start(), device)
    assert status == 200, answer
    header, claims = _parts(answer["site_grant"])
    assert header["typ"] == grant.SITE_TYPE
    assert (claims["aud"], claims["sub"], claims["client_id"], claims["token_use"]) == \
        (on.site.grant_audience, OWNER, "tickr-web", grant.SITE_USE)
    assert claims["email"] == answer["email"]
    assert claims["exp"] - claims["iat"] == on.site.grant_lifetime_seconds == \
        answer["site_expires_in"]
    assert claims["jti"] != _parts(answer["grant"])[1]["jti"]
    assert "scope" not in claims
    assert _parts(answer["grant"])[1]["aud"] == on.grant.web_audience  # the web grant as before


def test_no_site_grant_while_off_or_for_an_app(site):
    start, device, on = site
    status, answer = _signed_in(start(replace(on, site=replace(on.site, enabled=False))), device)
    assert status == 200 and "site_grant" not in answer and "site_expires_in" not in answer
    status, answer = _signed_in(start(), device, client="tickr-ios")
    assert status == 200 and "site_grant" not in answer


@pytest.mark.parametrize(("change", "match"), [
    ({"site": {"grant_audience": "https://api.tickr.bot/web"}}, "audience"),
    ({"site": {"grant_audience": "https://api.tickr.bot"}}, "audience"),
    ({"site": {"grant_audience": "https://api.tickr.bot/places"}}, "audience"),
    ({"site": {"grant_audience": "https://api.tickr.bot/live"}}, "audience"),
    ({"site": {"grant_audience": "https://api.tickr.bot/broker"}}, "audience"),
    ({"site": {"enabled": True}}, "web_enabled"),
    ({"site": {"grant_lifetime_seconds": 61}}, "grant_lifetime_seconds"),
])
def test_the_site_profile_stays_apart(tmp_path, change, match):
    raw = tomllib.loads(CONFIG.read_text("utf-8"))
    raw["grant"]["web_enabled"] = False
    # These need web_enabled: off, so only `change` is under test.
    for section in ("places", "site", "invite", "reset", "self_recovery"):
        raw[section]["enabled"] = False
    for section, values in change.items():
        raw[section].update(values)
    with pytest.raises(config.ConfigError, match=match):
        config.parse(raw, tmp_path)


@pytest.mark.parametrize("kind", ["site grant", "member receipt"])
def test_the_bot_accepts_a_token_for_the_site_at_no_route(cfg, rsa_key, kind):
    """POST /session and POST /web/session run signin.check with the app and web rules; the Live
    and places checks and the credentials worker's broker-grant check have their own. None takes
    a site grant or a member receipt, even with its own audience."""
    from tickr.api import brokergrant, signin
    on = replace(cfg, grant=replace(cfg.grant, web_enabled=True))
    signer = grant.signer(rsa_key, on.grant)
    key = signin.load_key(grant.public_pem(signer).decode())
    live, app, web = _bot_rules(on)
    now = datetime.now(UTC)
    if kind == "site grant":
        token, _ = signer.site_grant(on.site, OWNER, "owner@example.com", "tickr-web", now, 3,
                                     None)
    else:
        token = signer.member_receipt(on.site, "remove", OWNER, "owner@example.com",
                                      "owner@example.com", None, now)
    for rules in (app, web, replace(web, audience=on.site.grant_audience)):
        with pytest.raises(signin.SignInRefused):
            signin.check(token, key, rules, now)
    for check, audience in ((signin.check_live_proof, on.live.proof_audience),
                            (signin.check_places_proof, on.places.proof_audience),
                            (signin.check_live_proof, on.site.grant_audience)):
        with pytest.raises(signin.SignInRefused):
            check(token, key, replace(live, audience=audience), now)
    for audience in (on.broker.grant_audience, on.site.grant_audience):
        rules = brokergrant.Rules(on.grant.issuer, audience, frozenset({OWNER}),
                                  frozenset({"sandbox"}), 60, 60, 0)
        for action in brokergrant.Action:
            with pytest.raises(brokergrant.BrokerGrantRefused):
                brokergrant.check(token, key, rules, action, now)
