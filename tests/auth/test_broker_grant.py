"""The broker grant: the owner confirms one broker key request on the site with a fresh
user-verified passkey, and the credentials worker's own check accepts exactly that request."""

from __future__ import annotations

import http.client
import json
import secrets
import threading
import tomllib
from dataclasses import replace
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from authenticator import BE, BS, OWNER, UP, Authenticator
from conftest import CONFIG

from tickr.api import brokergrant, signin
from tickr.api.brokergrant import Action, BrokerGrantRefused
from tickr.auth import config, grant, keygrant, server
from tickr.auth.store import Account

SITE = "https://tickr.bot"
CREATE = {"action": "create", "environment": "sandbox", "generation": 3, "envelope": "e" * 43}
SELECT = {"action": "select", "environment": "sandbox", "generation": None, "attempt": "att-1"}
REMOVE = {"action": "remove", "environment": "sandbox", "generation": 3, "mode": "when_flat"}
READ = {"action": "read", "environment": "sandbox"}


@pytest.fixture
def broker(cfg, setup, rsa_key):
    store, device = setup
    on = replace(cfg, grant=replace(cfg.grant, web_enabled=True),
                 broker=replace(cfg.broker, enabled=True))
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


def _call(port, path, body, origin=SITE):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Host": "api.tickr.bot", "Content-Type": "application/json"}
    if origin is not None:
        headers["Origin"] = origin
    conn.request("POST", f"/auth/v1{path}", json.dumps(body).encode(), headers)
    response = conn.getresponse()
    status, payload = response.status, json.loads(response.read())
    conn.close()
    return status, payload


def _challenge(port, request, origin=SITE, client="tickr-web"):
    return _call(port, "/passkey/challenge",
                 {"purpose": "broker-key", "client": client, "request": request}, origin)


def _granted(port, device, request):
    status, body = _challenge(port, request)
    assert status == 200, body
    return _call(port, "/broker/grant", {"credential": device.assertion(body["challenge"])})


def _worker(on, rsa_key):
    key = signin.load_key(grant.public_pem(grant.signer(rsa_key, on.grant)).decode())
    rules = brokergrant.Rules(
        issuer=on.grant.issuer, audience=on.broker.grant_audience, owners=frozenset({OWNER}),
        environments=frozenset({"sandbox"}),
        max_lifetime_seconds=on.broker.grant_lifetime_seconds,
        max_read_lifetime_seconds=on.broker.read_lifetime_seconds, clock_skew_seconds=5)
    return lambda token, action: brokergrant.check(token, key, rules, action, datetime.now(UTC))


@pytest.mark.parametrize("request_", [CREATE, SELECT, REMOVE])
def test_the_worker_accepts_exactly_the_confirmed_change(broker, rsa_key, request_):
    start, _, device, on = broker
    check = _worker(on, rsa_key)
    status, answer = _granted(start(), device, request_)
    assert status == 200, answer
    given = check(answer["grant"], Action(request_["action"]))
    assert {name: getattr(given, name) for name in request_} == request_
    assert (given.owner, answer["expires_in"]) == (OWNER, on.broker.grant_lifetime_seconds)
    for other in set(Action) - {given.action}:
        with pytest.raises(BrokerGrantRefused):
            check(answer["grant"], other)
    watch = check(answer["read_grant"], Action.READ)
    assert (watch.environment, answer["read_expires_in"]) == \
        ("sandbox", on.broker.read_lifetime_seconds)
    assert watch.jti != given.jti


def test_a_look_gets_only_a_read_grant(broker, rsa_key):
    start, _, device, on = broker
    status, answer = _granted(start(), device, READ)
    assert status == 200 and set(answer) == {"read_grant", "read_expires_in"}
    assert _worker(on, rsa_key)(answer["read_grant"], Action.READ).generation is None


@pytest.mark.parametrize("bad", [
    None, "read", [], {}, {"action": "read"}, {**READ, "action": "trade"}, {**READ, "action": []},
    {**READ, "generation": 3}, {**READ, "sub": "2"}, {**READ, "environment": "../x"},
    {**CREATE, "generation": 0}, {**CREATE, "generation": True}, {**CREATE, "generation": "3"},
    {**CREATE, "envelope": "e" * 42}, {**CREATE, "envelope": "e" * 43 + "\n"},
    {**CREATE, "mode": "now"}, {k: v for k, v in CREATE.items() if k != "generation"},
    {**SELECT, "attempt": ""}, {**SELECT, "attempt": 1}, {**REMOVE, "mode": "later"},
    {**REMOVE, "mode": []},
])
def test_a_malformed_request_gets_no_challenge(broker, bad):
    start, *_ = broker
    assert _challenge(start(), bad)[0] == 400


def test_only_the_site_asks(broker):
    start, _, device, _ = broker
    port = start()
    assert _challenge(port, CREATE, origin=None)[0] == 400
    assert _challenge(port, CREATE, client="tickr-ios")[0] == 400
    _, body = _challenge(port, CREATE)
    assert _call(port, "/broker/grant", {"credential": device.assertion(body["challenge"])},
                 origin=None)[0] == 400


def test_no_other_challenge_gives_a_grant_and_this_one_gives_nothing_else(broker):
    start, _, device, on = broker
    port = start(replace(on, live=replace(on.live, enabled=True)))
    for asked in ({"client": "tickr-web"}, {"purpose": "password-set"},
                  {"purpose": "live-on", "client": "tickr-web",
                   "binding": grant.b64(bytes(32))}):
        _, other = _call(port, "/passkey/challenge", asked)
        assert _call(port, "/broker/grant",
                     {"credential": device.assertion(other["challenge"])})[0] == 401
    for path in ("/passkey/sign-in", "/live/proof"):
        _, body = _challenge(port, CREATE)
        assert _call(port, path, {"credential": device.assertion(body["challenge"])})[0] == 401


def test_a_confirmation_gives_one_answer(broker):
    start, _, device, _ = broker
    port = start()
    _, body = _challenge(port, CREATE)
    credential = device.assertion(body["challenge"])
    assert [_call(port, "/broker/grant", {"credential": credential})[0] for _ in range(2)] == \
        [200, 401]


def test_user_verification_is_required(broker):
    start, _, device, _ = broker
    port = start()
    _, body = _challenge(port, CREATE)
    weak = device.assertion(body["challenge"], flags=UP | BE | BS)  # user present, not verified
    assert _call(port, "/broker/grant", {"credential": weak})[0] == 401


def test_an_admin_gets_no_broker_grant(broker):
    start, store, _, _ = broker
    admin = Authenticator(credential_id=b"admin-credential", handle=b"admin-handle")
    with store.ceremony() as work:
        work.add_account(Account("2", "admin@example.invalid", "admin", True),
                         datetime.now(UTC))
        work.add_passkey(admin.passkey(account="2"), datetime.now(UTC))
    assert _granted(start(), admin, CREATE)[0] == 401


def test_a_waiting_revoke_blocks_the_grant(broker):
    start, store, device, _ = broker
    with store.ceremony() as work:
        work.advance(OWNER, "password_set", datetime.now(UTC))
    assert _granted(start(), device, CREATE) == (503, {"error": server.REVOCATION_PENDING})


def test_with_the_switch_off_both_routes_are_absent(broker):
    start, _, _, on = broker
    port = start(replace(on, broker=replace(on.broker, enabled=False)))
    assert _challenge(port, CREATE)[0] == 404
    assert _call(port, "/broker/grant", {"credential": {}})[0] == 404


@pytest.mark.parametrize(("change", "match"), [
    ({"grant_audience": "https://api.tickr.bot"}, "audience"),
    ({"grant_audience": "https://api.tickr.bot/web"}, "audience"),
    ({"grant_audience": "https://api.tickr.bot/live"}, "audience"),
    ({"enabled": True}, "web_enabled"),
    ({"grant_lifetime_seconds": 61}, "grant_lifetime_seconds"),
])
def test_the_broker_profile_stays_apart_from_the_others(tmp_path, change, match):
    raw = tomllib.loads(CONFIG.read_text("utf-8"))
    raw["grant"]["web_enabled"] = False  # the broker profile needs it, whatever is shipped
    raw["broker"].update(change)
    with pytest.raises(config.ConfigError, match=match):
        config.parse(raw, tmp_path)


def test_no_other_check_of_the_bot_accepts_a_broker_grant(cfg, rsa_key):
    signer = grant.signer(rsa_key, cfg.grant)
    key = signin.load_key(grant.public_pem(signer).decode())
    now = datetime.now(UTC)
    token, _ = signer.broker_grant(cfg.broker, OWNER, CREATE, now)
    audience, clients = cfg.broker.grant_audience, frozenset({"tickr-web"})
    with pytest.raises(signin.SignInRefused):
        signin.check(token, key, signin.Rules(
            issuer=cfg.grant.issuer, audience=audience, scope=keygrant.SCOPE, clients=clients,
            accounts=frozenset({OWNER}), max_lifetime_seconds=60, clock_skew_seconds=5), now)
    with pytest.raises(signin.SignInRefused):
        signin.check_live_proof(token, key, signin.LiveRules(
            issuer=cfg.grant.issuer, audience=audience, clients=clients,
            accounts=frozenset({OWNER}), max_lifetime_seconds=60, clock_skew_seconds=5), now)


def test_both_sides_name_the_grant_alike(cfg):
    assert (keygrant.TYPE, keygrant.SCOPE, set(keygrant.SHAPES)) == \
        (brokergrant.TYPE, brokergrant.SCOPE, {action.value for action in Action})
    assert set(keygrant.MODES) == {mode.value for mode in brokergrant.RemoveMode}
    keys = tomllib.loads(Path(CONFIG).with_name("bot.toml").read_text("utf-8"))["broker_keys"]
    assert (cfg.broker.grant_audience, cfg.broker.grant_lifetime_seconds,
            cfg.broker.read_lifetime_seconds) == (
        keys["grant_audience"], keys["grant_max_lifetime_seconds"],
        keys["read_grant_max_lifetime_seconds"])
    assert (keys["approve_seconds"] + keys["choose_seconds"]
            + cfg.broker.grant_lifetime_seconds) <= cfg.broker.read_lifetime_seconds
    # The worker's attempt id (broker/enrollment.py) is one this side takes.
    assert keygrant.ATTEMPT.fullmatch(secrets.token_urlsafe(keys["handle_bytes"]))
