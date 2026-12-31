"""The site's page asks for one showing of the device list's places on its live socket, with a
places proof tickr-auth signed after the owner's fresh passkey (POST /devices/places)."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

from tickr import config
from tickr.api import authlimit, signin, stepup, websession
from tickr.api import server as server_module

from .test_devicelist import PHONE
from .test_live import ask, open_live
from .test_places import BROOKLYN, Key, city_file
from .test_places import shown as shown_by_app
from .test_remote import remote
from .test_revocation import ACCOUNT, ISSUED, _b64, grant, sign_in
from .test_revocation import provider as provider  # noqa: F401 - fixtures used below
from .test_revocation import settings as revocation_settings  # noqa: F401
from .test_server import ROOT, doc
from .test_session import alerts as alerts  # noqa: F401
from .test_session import serve as serve  # noqa: F401
from .test_session import settings as base_settings  # noqa: F401
from .test_signin import RULES
from .test_websession import WEB_AUDIENCE, opened, page, web
from .test_websession import settings as web_settings  # noqa: F401

AUDIENCE = "https://api.tickr.bot/places"


@pytest.fixture
def settings(web_settings, tmp_path):  # noqa: F811
    places = signin.LiveRules(issuer=RULES.issuer, audience=AUDIENCE,
                              clients=frozenset({"tickr-web"}), accounts=frozenset({ACCOUNT}),
                              max_lifetime_seconds=60, clock_skew_seconds=5)
    web = replace(web_settings.web, read_routes=frozenset({"/devices"}), places=places)
    return replace(web_settings, web=web, devices_enabled=True, device_addresses=True,
                   places_file=city_file(tmp_path / "city.mmdb", [("203.0.113.0/24", BROOKLYN)]))


def proof(provider, binding, **claims):  # noqa: F811
    issued = int(ISSUED.timestamp())
    payload = {"iss": RULES.issuer, "aud": AUDIENCE, "sub": ACCOUNT, "client_id": "tickr-web",
               "token_use": signin.PLACES_USE, "purpose": signin.PLACES_PURPOSE,
               signin.BINDING_CLAIM: binding, "iat": issued, "exp": issued + 30,
               "jti": "places-1", signin.VERSION_CLAIM: 0, **claims}
    head = _b64(json.dumps({"alg": "RS256", "typ": claims.pop("typ", signin.PLACES_TYPE)
                            }).encode())
    body = _b64(json.dumps(payload).encode())
    signature = provider.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{_b64(signature)}"


def signed_in(server, provider):  # noqa: F811
    cookie, _, _ = opened(server, provider)
    return cookie


def binding(ws, frame_id="c1"):
    answer = ask(ws, frame_id, "POST", "/devices/places/challenge", body={})
    assert answer["status"] == 200, answer
    return answer["body"]["challenge"]


def test_a_fresh_passkey_proof_shows_the_places_once(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    cookie = signed_in(server, provider)
    with page(server, cookie, headers={authlimit.FORWARDED_FOR: "203.0.113.7"}) as ws:
        bound = binding(ws)
        assert "=" not in bound and len(bound) == 43  # what tickr-auth takes: 32 bytes
        shown = ask(ws, "p1", "POST", "/devices/places", body={"proof": proof(provider, bound)})
        assert shown["status"] == 200, shown
        (row,) = shown["body"]["places"]
        assert row["last_from"] == {"address": "203.0.113.7", "city": "Brooklyn",
                                    "region": "New York", "country": "US"}
        again = ask(ws, "p2", "POST", "/devices/places", body={"proof": proof(provider, bound)})
        assert again["status"] == 409
        assert again["body"]["cause"] == stepup.CAUSE_TEXT[stepup.StepUpCause.EXPIRED]


@pytest.mark.parametrize("claims", [
    {"typ": signin.LIVE_TYPE}, {"purpose": signin.LIVE_PURPOSE}, {"aud": "https://api.tickr.bot/live"},
    {"sub": "another"}, {"client_id": "tickr-ios"}, {"token_use": signin.LIVE_USE}])
def test_a_proof_for_anything_else_shows_nothing(settings, serve, provider, claims):  # noqa: F811
    server = serve(settings)
    cookie = signed_in(server, provider)
    with page(server, cookie) as ws:
        bound = binding(ws)
        shown = ask(ws, "p1", "POST", "/devices/places",
                    body={"proof": proof(provider, bound, **claims)})
        assert shown["status"] == 409, shown
        assert "places" not in shown["body"]


def test_a_binding_never_given_is_refused(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    cookie = signed_in(server, provider)
    with page(server, cookie) as ws:
        binding(ws)
        other = _b64(bytes(32))
        shown = ask(ws, "p1", "POST", "/devices/places", body={"proof": proof(provider, other)})
        assert shown["status"] == 409


def test_the_page_may_not_ask_without_the_device_list_or_the_switch(settings, serve, provider):  # noqa: F811
    for changed in (replace(settings, web=replace(settings.web, places=None)),
                    replace(settings, web=replace(settings.web, read_routes=frozenset())),
                    replace(settings, devices_enabled=False)):
        server = serve(changed)
        cookie = signed_in(server, provider)
        with page(server, cookie) as ws:
            for path, body in (("/devices/places/challenge", {}),
                               ("/devices/places", {"proof": "x"})):
                answer = ask(ws, "c1", "POST", path, body=body)
                assert answer["status"] == 404, answer


def opened_at(server, provider, sv):  # noqa: F811
    """A browser session signed in at security version `sv`."""
    resp, payload = web(server, "POST", websession.SESSION_ROUTE,
                        body={"grant": grant(provider, sv=sv, aud=WEB_AUDIENCE,
                                             client_id="tickr-web")})
    assert resp.status == 200, payload
    return resp.getheader("Set-Cookie").split(";")[0]


def still_open(ws, provider, bound):  # noqa: F811
    """The binding a refused proof named still serves a proof that holds."""
    shown = ask(ws, "ok", "POST", "/devices/places",
                body={"proof": proof(provider, bound, **{signin.VERSION_CLAIM: 1})})
    return shown["status"] == 200


def test_a_proof_older_than_the_sessions_security_version_is_refused(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    cookie = opened_at(server, provider, 1)
    with page(server, cookie) as ws:
        bound = binding(ws)
        shown = ask(ws, "p1", "POST", "/devices/places", body={"proof": proof(provider, bound)})
        assert shown["status"] == 409 and "places" not in shown["body"]
        assert still_open(ws, provider, bound)


@pytest.mark.parametrize("times", [
    {"iat": int(ISSUED.timestamp()) - 120, "exp": int(ISSUED.timestamp()) - 60},  # expired
    {"exp": int(ISSUED.timestamp()) + 600}])  # lives longer than web_places_proof_max_seconds
def test_an_expired_or_over_long_proof_is_refused(settings, serve, provider, times):  # noqa: F811
    server = serve(settings)
    cookie = opened_at(server, provider, 1)
    with page(server, cookie) as ws:
        bound = binding(ws)
        late = proof(provider, bound, **{signin.VERSION_CLAIM: 1, **times})
        shown = ask(ws, "p1", "POST", "/devices/places", body={"proof": late})
        assert shown["status"] == 409 and "places" not in shown["body"]
        assert still_open(ws, provider, bound)


def test_a_refused_claim_leaves_the_binding_open(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    cookie = opened_at(server, provider, 1)
    with page(server, cookie) as ws:
        bound = binding(ws)
        wrong = proof(provider, bound, purpose=signin.LIVE_PURPOSE, **{signin.VERSION_CLAIM: 1})
        assert ask(ws, "p1", "POST", "/devices/places", body={"proof": wrong})["status"] == 409
        assert still_open(ws, provider, bound)


def test_another_sessions_binding_is_refused(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    first, second = signed_in(server, provider), signed_in(server, provider)
    with page(server, first) as ws:
        theirs = binding(ws)
    with page(server, second) as ws:
        binding(ws)
        shown = ask(ws, "p1", "POST", "/devices/places", body={"proof": proof(provider, theirs)})
        assert shown["status"] == 409 and "places" not in shown["body"]


def test_an_apps_live_socket_and_a_cookie_over_http_get_no_places(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    token = doc(sign_in(server, grant(provider, sv=0))[1])["access_token"]
    with open_live(server, token) as ws:
        for path, body in (("/devices/places/challenge", {}), ("/devices/places", {"proof": "x"})):
            assert ask(ws, "a1", "POST", path, body=body)["status"] == 404
    cookie = signed_in(server, provider)
    for path, body in (("/devices/places/challenge", {}), ("/devices/places", {"proof": "x"})):
        resp, payload = web(server, "POST", path, cookie=cookie, body=body)
        # The site's Origin is refused on plain HTTP before any handler is reached.
        assert resp.status == 403 and doc(payload)["error"] == "forbidden_origin", payload


def test_an_app_over_http_keeps_the_signature_flow_while_the_page_may_ask(settings, serve,  # noqa: F811
                                                                         provider):  # noqa: F811
    server = serve(replace(settings, step_up=replace(settings.step_up, attested_only=False)))
    key = Key()
    resp, payload = remote(server, "POST", "/session",
                           body={"grant": grant(provider, sv=0), "name": "Dana iPhone",
                                 "step_up_key": key.public},
                           headers={**PHONE, authlimit.FORWARDED_FOR: "203.0.113.7"})
    assert resp.status == 200, payload
    phone = doc(payload)["access_token"]
    resp, payload = shown_by_app(server, phone, key)
    assert resp.status == 200, payload
    assert doc(payload)["places"][0]["signed_in_from"]["city"] == "Brooklyn"


def config_with(**api):
    cfg = config.load(ROOT / "config" / "bot.toml")
    return replace(cfg, api=replace(cfg.api, **api))


def test_the_config_switch_decides_whether_the_page_may_ask():
    shipped = config.load(ROOT / "config" / "bot.toml")
    assert shipped.api.device_addresses_enabled
    assert server_module._web_places(shipped, RULES) is not None
    assert server_module._web_places(config_with(device_addresses_enabled=False), RULES) is None
    assert server_module._web_places(config_with(device_addresses_enabled=True,
                                                 web_places_proof_audience=""), RULES) is None
    assert server_module._web_places(config_with(device_addresses_enabled=True,
                                                 web_read_routes=[]), RULES) is None
    rules = server_module._web_places(config_with(
        device_addresses_enabled=True,
        web_read_routes=[*shipped.api.web_read_routes, "/devices"]), RULES)
    assert rules is not None
    assert rules.issuer == shipped.api.web_signin_issuer
    assert rules.audience == shipped.api.web_places_proof_audience
    assert rules.clients == frozenset(shipped.api.web_signin_clients)
    assert rules.accounts == RULES.accounts
    assert rules.max_lifetime_seconds == shipped.api.web_places_proof_max_seconds


@pytest.mark.parametrize("change", [
    "same_as_web", "same_as_app", {"web_places_proof_max_seconds": 0},
    {"web_places_proof_max_seconds": -1}, {"step_up_challenge_bytes": 16}])
def test_the_config_switch_refuses_values_that_do_not_hold(change):
    shipped = config.load(ROOT / "config" / "bot.toml")
    if change == "same_as_web":
        change = {"web_places_proof_audience": shipped.api.web_signin_audience}
    elif change == "same_as_app":
        change = {"web_places_proof_audience": shipped.api.remote_signin_audience}
    cfg = config_with(device_addresses_enabled=True,
                      web_read_routes=[*shipped.api.web_read_routes, "/devices"], **change)
    with pytest.raises(config.ConfigError):
        server_module._web_places(cfg, RULES)
