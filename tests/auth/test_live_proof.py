"""The Live proof: the owner confirms the bot's one Live-on binding on the site with a fresh
user-verified passkey, and gets a token of its own type that no grant check accepts."""

from __future__ import annotations

import base64
import http.client
import json
import threading
import tomllib
from dataclasses import replace
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer

import pytest
from authenticator import BE, BS, OWNER, UP, Authenticator
from conftest import CONFIG

from tickr.auth import config, grant, server
from tickr.auth.store import Account

SITE = "https://tickr.bot"
BINDING = grant.b64(bytes(range(32)))


def _parts(token):
    def part(text):
        return json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
    head, body, _ = token.split(".")
    return part(head), part(body)


@pytest.fixture
def live(cfg, setup, rsa_key):
    store, device = setup
    on = replace(cfg, grant=replace(cfg.grant, web_enabled=True),
                 live=replace(cfg.live, enabled=True))
    started = []

    def start(rules=on):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(server.Service.build(
            rules, store, grant.signer(rsa_key, rules.grant))))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        started.append(httpd)
        return httpd.server_address[1]

    yield start, store, device, on
    for httpd in started:
        httpd.shutdown()
        httpd.server_close()


def _call(port, path, body, origin=SITE, agent=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Host": "api.tickr.bot", "Content-Type": "application/json"}
    if origin is not None:
        headers["Origin"] = origin
    if agent is not None:
        headers["User-Agent"] = agent
    conn.request("POST", f"/auth/v1{path}", json.dumps(body).encode(), headers)
    response = conn.getresponse()
    status, payload = response.status, json.loads(response.read())
    conn.close()
    return status, payload


def _challenge(port, binding=BINDING, origin=SITE, client="tickr-web"):
    return _call(port, "/passkey/challenge",
                 {"purpose": "live-on", "client": client, "binding": binding}, origin)


def test_the_owner_gets_a_live_proof_of_the_binding(live):
    start, _, device, on = live
    port = start()
    status, body = _challenge(port)
    assert status == 200 and body["user_verification"] == "required"
    status, answer = _call(port, "/live/proof", {"credential": device.assertion(body["challenge"])})
    assert status == 200, answer
    header, claims = _parts(answer["proof"])
    assert header["typ"] == grant.LIVE_TYPE
    assert (claims["aud"], claims["sub"], claims["client_id"]) == \
        (on.live.proof_audience, OWNER, "tickr-web")
    assert (claims["token_use"], claims["purpose"], claims[grant.BINDING_CLAIM]) == \
        (grant.LIVE_USE, grant.LIVE_PURPOSE, BINDING)
    assert claims["exp"] - claims["iat"] == on.live.proof_lifetime_seconds == answer["expires_in"]
    assert claims[grant.VERSION_CLAIM] == 0 and claims["jti"]
    assert "scope" not in claims  # no grant check can mistake it for a grant


def test_only_the_site_asks_and_only_with_a_well_formed_binding(live):
    start, _, device, _ = live
    port = start()
    assert _challenge(port, origin=None)[0] == 400
    assert _challenge(port, client="tickr-ios")[0] == 400
    for bad in ("", BINDING + "=", BINDING[:-2], grant.b64(bytes(31)), 7):
        assert _challenge(port, binding=bad)[0] == 400, bad
    _, body = _challenge(port)
    assert _call(port, "/live/proof", {"credential": device.assertion(body["challenge"])},
                 origin=None)[0] == 400


def test_no_other_challenge_confirms_live_and_live_confirms_nothing_else(live):
    start, _, device, _ = live
    port = start()
    _, signin = _call(port, "/passkey/challenge", {"client": "tickr-web"})
    assert _call(port, "/live/proof",
                 {"credential": device.assertion(signin["challenge"])})[0] == 401
    _, proof = _call(port, "/passkey/challenge", {"purpose": "password-set"})
    assert _call(port, "/live/proof",
                 {"credential": device.assertion(proof["challenge"])})[0] == 401
    _, body = _challenge(port)
    assert _call(port, "/passkey/sign-in",
                 {"credential": device.assertion(body["challenge"])})[0] == 401


def test_user_verification_is_required(live):
    start, _, device, _ = live
    port = start()
    _, body = _challenge(port)
    weak = device.assertion(body["challenge"], flags=UP | BE | BS)  # user present, not verified
    assert _call(port, "/live/proof", {"credential": weak})[0] == 401


def test_an_admin_may_not_confirm_live(live):
    start, store, _, _ = live
    admin = Authenticator(credential_id=b"admin-credential", handle=b"admin-handle")
    with store.ceremony() as work:
        work.add_account(Account("2", "admin@example.invalid", "admin", True),
                         datetime.now(UTC))
        work.add_passkey(admin.passkey(account="2"), datetime.now(UTC))
    port = start()
    _, body = _challenge(port)
    assert _call(port, "/live/proof", {"credential": admin.assertion(body["challenge"])})[0] \
        == 401


def test_a_waiting_revoke_blocks_the_proof(live):
    start, store, device, _ = live
    with store.ceremony() as work:
        work.advance(OWNER, "password_set", datetime.now(UTC))
    port = start()
    _, body = _challenge(port)
    status, answer = _call(port, "/live/proof",
                           {"credential": device.assertion(body["challenge"])})
    assert (status, answer) == (503, {"error": server.REVOCATION_PENDING})


def test_with_live_off_both_routes_are_absent(live, cfg):
    start, _, _, on = live
    port = start(replace(on, live=replace(on.live, enabled=False)))
    assert _challenge(port)[0] == 404
    assert _call(port, "/live/proof", {"credential": {}})[0] == 404


@pytest.mark.parametrize(("change", "match"), [
    ({"live": {"proof_audience": "https://api.tickr.bot"}}, "audience"),
    ({"live": {"proof_audience": "https://api.tickr.bot/web"}}, "audience"),
    ({"live": {"enabled": True}}, "web_enabled"),
    ({"live": {"proof_lifetime_seconds": 61}}, "proof_lifetime_seconds"),
])
def test_the_live_profile_stays_apart_from_the_grants(tmp_path, change, match):
    raw = tomllib.loads(CONFIG.read_text("utf-8"))
    raw["grant"]["web_enabled"] = False  # the Live profile needs it, whatever is shipped
    for section, values in change.items():
        raw[section].update(values)
    with pytest.raises(config.ConfigError, match=match):
        config.parse(raw, tmp_path)


# The bot's side: each profile refuses the other's tokens.

def _bot_rules(on):
    from tickr.api import signin
    live = signin.LiveRules(issuer=on.grant.issuer, audience=on.live.proof_audience,
                            clients=frozenset(on.grant.web_clients), accounts=frozenset({OWNER}),
                            max_lifetime_seconds=on.live.proof_lifetime_seconds,
                            clock_skew_seconds=5)
    app = signin.Rules(issuer=on.grant.issuer, audience=on.grant.audience, scope=on.grant.scope,
                       clients=frozenset(on.grant.clients), accounts=frozenset({OWNER}),
                       max_lifetime_seconds=on.grant.lifetime_seconds, clock_skew_seconds=5)
    web = replace(app, audience=on.grant.web_audience, clients=frozenset(on.grant.web_clients))
    return live, app, web


def test_grants_and_live_proofs_are_mutually_exclusive_profiles(cfg, rsa_key):
    from tickr.api import signin
    on = replace(cfg, grant=replace(cfg.grant, web_enabled=True),
                 live=replace(cfg.live, enabled=True))
    signer = grant.signer(rsa_key, on.grant)
    key = signin.load_key(grant.public_pem(signer).decode())
    live, app, web = _bot_rules(on)
    now = datetime.now(UTC)
    proof, _ = signer.live_proof(on.live, OWNER, "tickr-web", BINDING, now, 2)
    checked = signin.check_live_proof(proof, key, live, now)
    assert (checked.account, checked.client, checked.binding, checked.security_version) == \
        (OWNER, "tickr-web", BINDING, 2)
    for rules in (app, web, replace(web, audience=on.live.proof_audience)):
        with pytest.raises(signin.SignInRefused):
            signin.check(proof, key, rules, now)
    app_grant, _ = signer.grant(OWNER, "tickr-ios", now, 2)
    web_grant, _ = signer.grant(OWNER, "tickr-web", now, 2)
    assert signin.check(app_grant, key, app, now).client == "tickr-ios"
    assert signin.check(web_grant, key, web, now).client == "tickr-web"
    for token in (app_grant, web_grant):
        for rules in (live, replace(live, audience=on.grant.web_audience)):
            with pytest.raises(signin.SignInRefused):
                signin.check_live_proof(token, key, rules, now)


def test_both_sides_name_the_live_profile_alike():
    from tickr.api import signin
    assert (grant.LIVE_TYPE, grant.LIVE_USE, grant.LIVE_PURPOSE, grant.BINDING_CLAIM) == \
        (signin.LIVE_TYPE, signin.LIVE_USE, signin.LIVE_PURPOSE, signin.BINDING_CLAIM)
