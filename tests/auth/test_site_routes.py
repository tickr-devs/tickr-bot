"""Default deny for the site's Origin (`[server] site_routes`, `site_purposes`), and proofs of
presence that each authorize exactly one kind of change."""

from __future__ import annotations

import http.client
import json
import threading
import tomllib
from dataclasses import replace
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer

import pytest
from authenticator import OWNER
from conftest import CONFIG
from test_factors import GOOD, _proof
from test_factors import factors as factors  # noqa: F401 - the fixture
from test_mail import OUTBOX_BOX
from test_recovery import _replace_key
from test_recovery_codes import CODE_KEYS

from tickr.auth import config, flows, grant, mail, passkey, recovery, recoverycodes, server
from tickr.auth.store import Refusal

SITE = "https://tickr.bot"
BINDING = grant.b64(bytes(range(32)))  # any one SHA-256-sized binding


def test_a_proof_authorizes_only_the_change_it_was_asked_for(factors, cfg):  # noqa: F811
    f, store, device = factors
    for wrong in (passkey.PROOF_TOTP, passkey.PROOF_REGISTER):
        with pytest.raises(Refusal, match="challenge unknown"):
            f.set_password(_proof(store, cfg, device, wrong), GOOD)
    for wrong in (passkey.PROOF_PASSWORD, passkey.PROOF_REGISTER):
        with pytest.raises(Refusal, match="challenge unknown"):
            f.totp_enroll_start(_proof(store, cfg, device, wrong))
    for wrong in (passkey.PROOF_PASSWORD, passkey.PROOF_TOTP):
        with pytest.raises(Refusal, match="challenge unknown"):
            flows.register_start(f, _proof(store, cfg, device, wrong))
    f.set_password(_proof(store, cfg, device, passkey.PROOF_PASSWORD), GOOD)


def test_the_challenge_purposes_are_the_configured_names():
    assert tuple(passkey.PURPOSES) == config.CHALLENGE_PURPOSES


@pytest.fixture
def serve(factors, rsa_key):  # noqa: F811
    f, store, _ = factors
    started = []

    def start(cfg):
        web = replace(cfg, grant=replace(cfg.grant, web_enabled=True),
                      live=replace(cfg.live, enabled=True),
                      site=replace(cfg.site, enabled=True),
                      broker=replace(cfg.broker, enabled=True),
                      places=replace(cfg.places, enabled=True),
                      recovery=replace(cfg.recovery, enabled=True),
                      invite=replace(cfg.invite, enabled=True),
                      email=replace(cfg.email, enabled=True),
                      reset=replace(cfg.reset, enabled=True),
                      self_recovery=replace(cfg.self_recovery, enabled=True))
        svc = server.Service.build(web, store, grant.signer(rsa_key, web.grant),
                                   replace(f, cfg=web))
        svc.mails = mail.Mails(web, store, OUTBOX_BOX)
        svc.codes = recoverycodes.RecoveryCodes(web, svc.factors, CODE_KEYS)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(svc))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        started.append(httpd)
        return httpd.server_address[1]

    yield start
    for httpd in started:
        httpd.shutdown()
        httpd.server_close()


def _call(port, method, path, body=None, origin=None, extra=None):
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
    return response.status, json.loads(payload) if payload else None


def _preflight(port, path):
    return _call(port, "OPTIONS", path, origin=SITE,
                 extra={"Access-Control-Request-Method": "POST"})[0]


def test_the_dispatch_table_is_exactly_the_configured_routes(factors, cfg, rsa_key):  # noqa: F811
    f, store, _ = factors
    handler = server.handler(server.Service.build(cfg, store, grant.signer(rsa_key, cfg.grant), f))
    assert tuple(handler.__new__(handler)._routes()) == config.ROUTES  # noqa: SLF001


def test_every_configured_route_is_served(serve, cfg):
    port = serve(cfg)
    for route in config.ROUTES:
        assert _call(port, "POST", route, {})[0] != 404, route
    assert _call(port, "POST", "/passkey/elsewhere", {})[0] == 404


def test_the_site_reaches_only_its_listed_routes_and_purposes(serve, cfg):
    narrow = replace(cfg, server=replace(cfg.server, site_routes=("/passkey/challenge",
                                                                  "/passkey/sign-in"),
                                         site_purposes=("sign-in",)))
    port = serve(narrow)
    assert _preflight(port, "/passkey/challenge") == 204
    assert _preflight(port, "/password/set") == 404
    assert _call(port, "POST", "/password/set", {"proof": {}, "password": GOOD}, SITE) == \
        (403, {"error": "forbidden_origin"})
    assert _call(port, "POST", "/passkey/challenge", {"purpose": "password-set"}, SITE) == \
        (403, {"error": "forbidden_origin"})
    assert _call(port, "POST", "/passkey/challenge", {"client": "tickr-web"}, SITE)[0] == 200
    # A request without an Origin is not limited by the site's list.
    assert _call(port, "POST", "/passkey/challenge", {"purpose": "password-set"})[0] == 200


def test_the_shipped_list_lets_the_site_run_every_ceremony(serve, cfg):
    roomy = len(config.CHALLENGE_PURPOSES)  # one waiting challenge each from this address
    port = serve(replace(cfg, passkey=replace(cfg.passkey, max_waiting_per_address=roomy)))
    assert _preflight(port, "/bot/events") == 404  # for another user's bot, never for a page
    for route in set(config.ROUTES) - {"/bot/events"}:
        assert _preflight(port, route) == 204, route
    for named in config.CHALLENGE_PURPOSES:
        body = {"client": "tickr-web"} if named == "sign-in" else {"purpose": named}
        if named in ("live-on", "device-places"):
            body = {"purpose": named, "client": "tickr-web", "binding": BINDING}
        if named == "broker-key":
            body = {"purpose": named, "client": "tickr-web",
                    "request": {"action": "read", "environment": "sandbox"}}
        assert _call(port, "POST", "/passkey/challenge", body, SITE)[0] == 200, named


@pytest.mark.parametrize(("key", "value"), [
    ("site_routes", ["/passkey/challenge", "/passkey/challenge"]),
    ("site_routes", ["/admin"]),
    ("site_purposes", ["proof"]),
    ("site_purposes", []),
])
def test_a_site_list_names_only_known_entries_once(tmp_path, key, value):
    raw = tomllib.loads(CONFIG.read_text("utf-8"))
    raw["server"][key] = value
    with pytest.raises(config.ConfigError, match=key):
        config.parse(raw, tmp_path)


def test_methods_names_what_is_served_now(serve, cfg):
    port = serve(cfg)
    assert _call(port, "POST", "/methods", {}) == (
        200, {"methods": ["passkey", "password", "password_reset",
                          "account_recovery"]})
    assert _call(port, "POST", "/methods", {"client": "tickr-ios"})[0] == 400
    passkey_only = replace(cfg, password=replace(cfg.password, enabled=False),
                           totp=replace(cfg.totp, enabled=False))
    assert _call(serve(passkey_only), "POST", "/methods", {}) == (
        200, {"methods": ["passkey", "account_recovery"]})


@pytest.mark.parametrize(("change", "expected"), [
    ({}, ["passkey", "password"]),
    ({"passkey": False}, ["password"]),
])
def test_each_method_follows_its_own_switch(factors, cfg, rsa_key, change, expected):  # noqa: F811
    f, store, _ = factors
    on = replace(cfg, passkey=replace(cfg.passkey, enabled=change.get("passkey", True)),
                 password=replace(cfg.password, enabled=True),
                 totp=replace(cfg.totp, enabled=True))
    svc = server.Service.build(on, store, grant.signer(rsa_key, on.grant), replace(f, cfg=on))
    handler = server.handler(svc)
    answer = handler.__new__(handler)._methods({}, "127.0.0.1")  # noqa: SLF001
    assert answer.body == {"methods": expected}


def test_an_approved_replacement_passkey_keeps_the_system_it_was_made_on(serve, factors, cfg):
    f, store, _ = factors
    port = serve(cfg)
    started, _, created = _replace_key(f, recovery.approve(cfg, store, OWNER, datetime.now(UTC)))
    assert _call(port, "POST", "/recovery/register/finish", {
        "registration": started["registration"], "credential": created}, SITE,
        {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}) == (
            200, {"status": "ok"})
    assert [row[1] for row in store.read().passkey_list(OWNER)] == ["macOS"]
