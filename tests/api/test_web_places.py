"""The site's page asks for one showing of the device list's places on its live socket, with a
places proof tickr-auth signed after the owner's fresh passkey (POST /devices/places)."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

from tickr.api import authlimit, signin, stepup

from .test_live import ask
from .test_places import BROOKLYN, city_file
from .test_revocation import ACCOUNT, ISSUED, _b64
from .test_revocation import provider as provider  # noqa: F401 - fixtures used below
from .test_revocation import settings as revocation_settings  # noqa: F401
from .test_session import alerts as alerts  # noqa: F401
from .test_session import serve as serve  # noqa: F401
from .test_session import settings as base_settings  # noqa: F401
from .test_signin import RULES
from .test_websession import opened, page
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
                    replace(settings, web=replace(settings.web, read_routes=frozenset()))):
        server = serve(changed)
        cookie = signed_in(server, provider)
        with page(server, cookie) as ws:
            answer = ask(ws, "c1", "POST", "/devices/places/challenge", body={})
            assert answer["status"] in (403, 404), answer
