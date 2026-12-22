"""The tickr.bot site's browser session on the remote port (api/websession.py)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from tickr.api import authpoll, authsocket, authsync, revocation, websession
from tickr.api.revoke import apply

from .test_authgate import snapshot
from .test_authsync import FRESH
from .test_authsync import Clock as MonoClock
from .test_remote import remote
from .test_revocation import ACCOUNT, grant, sign_in, stored
from .test_revocation import provider as provider  # noqa: F401 - fixtures used below
from .test_revocation import settings as revocation_settings  # noqa: F401
from .test_server import doc
from .test_session import alerts as alerts  # noqa: F401
from .test_session import serve as serve  # noqa: F401
from .test_session import settings as base_settings  # noqa: F401
from .test_signin import RULES

SITE = "https://tickr.bot"
WEB_AUDIENCE = "https://api.tickr.bot/web"
WEB = {"Origin": SITE, websession.CSRF_HEADER: websession.CSRF_VALUE}


@pytest.fixture
def settings(revocation_settings):  # noqa: F811
    rules = websession.WebRules(
        origin=SITE, signin=replace(RULES, audience=WEB_AUDIENCE, clients=frozenset({"tickr-web"})),
        cookie_name="__Host-tickr_session", idle_seconds=3600, absolute_seconds=7200,
        activity_write_seconds=60, cors_max_age_seconds=600,
        read_routes=frozenset({"/status"}))
    return replace(revocation_settings, web=rules)


def web_grant(provider, **claims):  # noqa: F811
    return grant(provider, sv=0, aud=WEB_AUDIENCE, client_id="tickr-web", **claims)


def web(server, method, path, cookie=None, body=None, headers=None):
    sent = {**WEB, **(headers or {})}
    if cookie is not None:
        sent["Cookie"] = cookie
    return remote(server, method, path, body=body, headers=sent)


def opened(server, provider):  # noqa: F811
    resp, payload = web(server, "POST", websession.SESSION_ROUTE,
                        body={"grant": web_grant(provider)})
    assert resp.status == 200, payload
    cookie = resp.getheader("Set-Cookie")
    return cookie.split(";")[0], doc(payload)["device"], cookie


def test_a_web_grant_opens_a_cookie_session_that_reads_the_open_routes(settings, serve,
                                                                         provider):  # noqa: F811
    server = serve(settings)
    cookie, name, raw = opened(server, provider)
    for part in ("__Host-tickr_session=", "Secure", "HttpOnly", "SameSite=Strict", "Path=/"):
        assert part in raw
    assert "Domain" not in raw
    resp, _ = web(server, "GET", "/status", cookie)
    assert resp.status == 200
    assert resp.getheader("Access-Control-Allow-Origin") == SITE
    assert resp.getheader("Access-Control-Allow-Credentials") == "true"
    session = stored(settings)[name].session
    assert (session.account, session.client) == (ACCOUNT, "tickr-web")


def test_the_cookie_opens_nothing_else_and_is_no_bearer_token(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    cookie, _, _ = opened(server, provider)
    assert web(server, "GET", "/account", cookie)[0].status == 403  # not in read_routes
    assert web(server, "POST", "/commands/stop", cookie, body={})[0].status == 403
    secret = cookie.split("=", 1)[1]
    assert remote(server, "GET", "/status", token=secret)[0].status == 401


def test_every_web_request_needs_the_site_origin_and_the_csrf_header(settings, serve,
                                                                      provider):  # noqa: F811
    server = serve(settings)
    cookie, _, _ = opened(server, provider)
    no_header = {websession.CSRF_HEADER: None}
    assert web(server, "GET", "/status", cookie, headers=no_header)[0].status == 403
    other = remote(server, "GET", "/status", headers={"Origin": "https://evil.example",
                                                       "Cookie": cookie})
    assert other[0].status == 403
    assert web(server, "POST", websession.SESSION_ROUTE, headers=no_header,
               body={"grant": web_grant(provider)})[0].status == 403


def test_app_and_web_grants_are_each_refused_at_the_other_route(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    assert web(server, "POST", websession.SESSION_ROUTE,
               body={"grant": grant(provider, sv=0)})[0].status == 401
    assert sign_in(server, web_grant(provider))[0].status == 401


def test_sign_out_ends_the_session_and_clears_the_cookie(settings, serve, provider, alerts):  # noqa: F811
    server = serve(settings)
    cookie, name, _ = opened(server, provider)
    resp, _ = web(server, "POST", websession.END_ROUTE, cookie, body={})
    assert resp.status == 204 and "Max-Age=0" in resp.getheader("Set-Cookie")
    assert name not in stored(settings)
    assert web(server, "GET", "/status", cookie)[0].status == 401
    assert any("signed out on the site" in text for _, text in alerts.shown)


def test_a_revoke_ends_the_browser_session(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    cookie, name, _ = opened(server, provider)
    assert name in apply(server, ACCOUNT, 1)
    assert web(server, "GET", "/status", cookie)[0].status == 401
    assert revocation.load(settings.revocation_path).accounts == {ACCOUNT: 1}


def test_idle_moves_only_with_owner_activity_and_never_past_the_end(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    cookie, name, _ = opened(server, provider)
    first = stored(settings)[name].session.access_expires_at
    server.clock.now += timedelta(seconds=120)
    assert web(server, "GET", "/status", cookie)[0].status == 200  # polling
    assert stored(settings)[name].session.access_expires_at == first
    assert web(server, "GET", "/status", cookie,
               headers={websession.ACTIVITY_HEADER: "1"})[0].status == 200
    moved = stored(settings)[name].session.access_expires_at
    assert moved > first and moved <= stored(settings)[name].session.expires_at
    server.clock.now += timedelta(seconds=settings.web.idle_seconds + 1)
    assert web(server, "GET", "/status", cookie)[0].status == 401


def test_a_preflight_answers_the_site_only_and_reads_no_credential(settings, serve):  # noqa: F811
    server = serve(settings)
    asked = {"Origin": SITE, "Access-Control-Request-Method": "GET"}
    resp, _ = remote(server, "OPTIONS", "/status", headers=asked)
    assert resp.status == 204
    assert websession.CSRF_HEADER in resp.getheader("Access-Control-Allow-Headers")
    assert remote(server, "OPTIONS", "/account", headers=asked)[0].status != 204
    assert remote(server, "OPTIONS", "/status",
                  headers={**asked, "Origin": "https://evil.example"})[0].status != 204


def test_an_app_may_not_take_a_web_session_name(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    assert sign_in(server, grant(provider, sv=0), name="web-00000000")[0].status == 400


def test_the_config_keeps_the_cookie_to_read_routes_and_apart_from_the_apps(tmp_path):
    from tickr import config
    from tickr.api.server import _web
    from tickr.config import ConfigError

    from .test_server import ROOT
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    assert _web(cfg, RULES) is None  # off as shipped
    on = replace(cfg, api=replace(cfg.api, web_session_enabled=True))
    assert _web(on, RULES).read_routes == frozenset(cfg.api.web_read_routes)
    with pytest.raises(ConfigError, match="remote_signin_accounts"):
        _web(on, None)
    for change in ({"web_read_routes": ("/status", "/commands/stop")},
                   {"web_signin_clients": ("tickr-ios",)},
                   {"web_signin_audience": cfg.api.remote_signin_audience},
                   {"web_cookie_name": "tickr_session"},
                   {"web_origin": "http://tickr.bot"}):
        with pytest.raises(ConfigError):
            _web(replace(on, api=replace(on.api, **change)), RULES)


def test_a_signed_out_tab_never_spends_the_shared_address_budget(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    for _ in range(settings.auth_failures + 2):  # polling with no cookie
        assert web(server, "GET", "/status")[0].status == 401
    assert opened(server, provider)[0]  # the budget is untouched: a sign-in still works
    for _ in range(settings.auth_failures + 1):  # a cookie that matches nothing does count
        resp, _ = web(server, "GET", "/status", "__Host-tickr_session=forged")
    assert resp.status == 429


def test_a_lapsed_browser_session_is_removed_at_the_next_sign_in(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    _, old, _ = opened(server, provider)
    later = int(server.clock.now.timestamp()) + settings.web.idle_seconds + 1
    server.clock.now += timedelta(seconds=settings.web.idle_seconds + 1)
    resp, payload = web(server, "POST", websession.SESSION_ROUTE,
                        body={"grant": web_grant(provider, iat=later, exp=later + 30)})
    assert resp.status == 200, payload
    assert old not in stored(settings) and doc(payload)["device"] in stored(settings)


def test_cors_headers_never_outlive_their_answer(settings, serve):  # noqa: F811
    server = serve(settings)
    import http.client
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    from .test_remote import REMOTE
    conn.request("OPTIONS", "/status", headers={
        "Host": REMOTE, "Origin": SITE, "Access-Control-Request-Method": "GET"})
    first = conn.getresponse()
    first.read()
    assert first.status == 204
    conn.request("OPTIONS", "/status", headers={"Host": REMOTE})  # same connection, not the site
    second = conn.getresponse()
    second.read()
    assert second.getheader("Access-Control-Allow-Origin") is None
    conn.close()


def _gated(settings, serve, tmp_path):  # noqa: F811
    sync = authpoll.SyncSettings(tmp_path / "auth-sync.json", FRESH,
                                 authsocket.Source(tmp_path / "s.sock", 1501, 2, 1024), 20)
    server = serve(replace(settings, auth_sync=sync))
    authsync.save(sync.checkpoint, authsync.first(json.loads(snapshot(5, 0))))
    clock = MonoClock()
    server.reconciler = authsync.Reconciler(sync.checkpoint, FRESH, clock)
    assert server.reconciler.snapshot(snapshot(5, 0)) is None
    return server, clock, snapshot


def test_the_browser_follows_the_checkpoint_and_may_always_sign_out(settings, serve, provider,
                                                                   tmp_path):  # noqa: F811
    server, clock, snapshot = _gated(settings, serve, tmp_path)
    cookie, name, _ = opened(server, provider)
    assert web(server, "GET", "/status", cookie)[0].status == 200
    clock.now += 121
    assert web(server, "GET", "/status", cookie)[0].status == 503
    resp, _ = web(server, "POST", websession.SESSION_ROUTE, body={"grant": web_grant(provider)})
    assert resp.status == 503  # the sign-in is gated too
    assert server.reconciler.snapshot(snapshot(6, 0, eligible=False)) is None
    resp, payload = web(server, "GET", "/status", cookie)
    assert resp.status == 401 and authsync.NOT_ELIGIBLE in doc(payload)["cause"]
    assert resp.getheader("WWW-Authenticate") is None  # a cookie is no bearer token
    resp, _ = web(server, "POST", websession.END_ROUTE, cookie, body={})
    assert resp.status == 204 and name not in stored(settings)


def test_a_browser_session_records_its_browser_and_system(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    ua = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like "
          "Gecko) Version/26.1 Safari/605.1.15")
    resp, payload = web(server, "POST", websession.SESSION_ROUTE, headers={"User-Agent": ua},
                        body={"grant": web_grant(provider)})
    assert resp.status == 200, payload
    about = stored(settings)[doc(payload)["device"]].session.about
    assert (about.kind, about.model, about.os, about.app) == ("web", "Safari", "macOS", None)


def test_a_browser_session_reads_its_own_device_list(settings, serve, provider):  # noqa: F811
    on = replace(settings, devices_enabled=True,
                 web=replace(settings.web, read_routes=frozenset({"/devices"})))
    server = serve(on)
    cookie, _, _ = opened(server, provider)
    resp, payload = web(server, "GET", "/devices", cookie)
    assert resp.status == 200, payload
    (row,) = doc(payload)["devices"]
    assert (row["kind"], row["this_device"]) == ("web", True)
    server = serve(replace(on, devices_enabled=False))
    cookie, _, _ = opened(server, provider)
    assert web(server, "GET", "/devices", cookie)[0].status == 404
