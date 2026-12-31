"""The places proof: the owner confirms, on the site with a fresh user-verified passkey, one
showing of the device list's addresses the bot bound to a binding; a token of its own type that
no grant or Live check accepts."""

from __future__ import annotations

import tomllib
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from authenticator import BE, BS, OWNER, UP
from conftest import CONFIG
from test_live_proof import BINDING, _bot_rules, _call, _parts

from tickr.auth import config, grant, server


@pytest.fixture
def places(cfg, setup, rsa_key):
    import threading
    from http.server import ThreadingHTTPServer
    store, device = setup
    on = replace(cfg, grant=replace(cfg.grant, web_enabled=True),
                 places=replace(cfg.places, enabled=True))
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


def _challenge(port, binding=BINDING, client="tickr-web"):
    return _call(port, "/passkey/challenge",
                 {"purpose": "device-places", "client": client, "binding": binding})


def test_the_owner_gets_a_places_proof_of_the_binding(places):
    start, device, on = places
    port = start()
    status, body = _challenge(port)
    assert status == 200 and body["user_verification"] == "required"
    status, answer = _call(port, "/places/proof",
                           {"credential": device.assertion(body["challenge"])})
    assert status == 200, answer
    header, claims = _parts(answer["proof"])
    assert header["typ"] == grant.PLACES_TYPE
    assert (claims["aud"], claims["sub"], claims["client_id"], claims[grant.BINDING_CLAIM]) == \
        (on.places.proof_audience, OWNER, "tickr-web", BINDING)
    assert (claims["token_use"], claims["purpose"]) == (grant.PLACES_USE, grant.PLACES_PURPOSE)
    assert claims["exp"] - claims["iat"] == on.places.proof_lifetime_seconds
    assert "scope" not in claims


def test_only_a_places_challenge_serves_and_it_serves_nothing_else(places):
    start, device, _ = places
    port = start()
    assert _challenge(port, client="tickr-ios")[0] == 400
    assert _challenge(port, binding=BINDING + "=")[0] == 400
    _, signin = _call(port, "/passkey/challenge", {"client": "tickr-web"})
    assert _call(port, "/places/proof",
                 {"credential": device.assertion(signin["challenge"])})[0] == 401
    _, body = _challenge(port)
    assert _call(port, "/passkey/sign-in",
                 {"credential": device.assertion(body["challenge"])})[0] == 401
    _, body = _challenge(port)
    weak = device.assertion(body["challenge"], flags=UP | BE | BS)
    assert _call(port, "/places/proof", {"credential": weak})[0] == 401
    _, body = _challenge(port)
    assert _call(port, "/places/proof", {"credential": device.assertion(body["challenge"])},
                 origin=None)[0] == 400


def test_with_places_off_both_routes_are_absent(places):
    start, _, on = places
    port = start(replace(on, places=replace(on.places, enabled=False)))
    assert _challenge(port)[0] == 404
    assert _call(port, "/places/proof", {"credential": {}})[0] == 404


@pytest.mark.parametrize(("change", "match"), [
    ({"places": {"proof_audience": "https://api.tickr.bot/live"}}, "audience"),
    ({"places": {"proof_audience": "https://api.tickr.bot/broker"}}, "audience"),
    ({"places": {"enabled": True}}, "web_enabled"),
    ({"places": {"proof_lifetime_seconds": 61}}, "proof_lifetime_seconds"),
])
def test_the_places_profile_stays_apart(tmp_path, change, match):
    raw = tomllib.loads(CONFIG.read_text("utf-8"))
    raw["grant"]["web_enabled"] = False
    raw["places"]["enabled"] = False  # needs web_enabled: off so only `change` is under test
    for section, values in change.items():
        raw[section].update(values)
    with pytest.raises(config.ConfigError, match=match):
        config.parse(raw, tmp_path)


def test_places_proofs_pass_only_their_own_check(cfg, rsa_key):
    from tickr.api import signin
    on = replace(cfg, grant=replace(cfg.grant, web_enabled=True))
    signer = grant.signer(rsa_key, on.grant)
    key = signin.load_key(grant.public_pem(signer).decode())
    live, app, web = _bot_rules(on)
    rules = replace(live, audience=on.places.proof_audience)
    now = datetime.now(UTC)
    proof, _ = signer.places_proof(on.places, OWNER, "tickr-web", BINDING, now, 3)
    checked = signin.check_places_proof(proof, key, rules, now)
    assert (checked.account, checked.binding, checked.security_version) == (OWNER, BINDING, 3)
    with pytest.raises(signin.SignInRefused):
        signin.check_live_proof(proof, key, replace(live, audience=on.places.proof_audience), now)
    for grant_rules in (app, web):
        with pytest.raises(signin.SignInRefused):
            signin.check(proof, key, grant_rules, now)
    live_proof, _ = signer.live_proof(on.live, OWNER, "tickr-web", BINDING, now, 3)
    with pytest.raises(signin.SignInRefused):
        signin.check_places_proof(live_proof, key, replace(rules, audience=on.live.proof_audience),
                                  now)


def test_both_sides_name_the_places_profile_alike():
    from tickr.api import signin
    assert (grant.PLACES_TYPE, grant.PLACES_USE, grant.PLACES_PURPOSE) == \
        (signin.PLACES_TYPE, signin.PLACES_USE, signin.PLACES_PURPOSE)
