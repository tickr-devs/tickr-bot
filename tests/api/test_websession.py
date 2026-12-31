"""The tickr.bot site's browser session on the remote port (api/websession.py)."""

from __future__ import annotations

import json
import socket
from dataclasses import replace
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from tickr import config
from tickr.api import authpoll, authsocket, authsync, contract, live, revocation, signin, websession
from tickr.api.revoke import apply
from tickr.api.server import apps_follow, settings_from_config

from .samples import status
from .test_authgate import snapshot
from .test_authsync import FRESH
from .test_authsync import Clock as MonoClock
from .test_live import FAST, WAIT, ask, closed_with, frames, open_live, reply, send
from .test_remote import REMOTE, remote
from .test_revocation import ACCOUNT, grant, sign_in, stored
from .test_revocation import provider as provider  # noqa: F401 - fixtures used below
from .test_revocation import settings as revocation_settings  # noqa: F401
from .test_server import ROOT, doc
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
        read_routes=frozenset({"/status"}), key=revocation_settings.signin_key)
    return replace(revocation_settings, web=rules,
                   live=replace(revocation_settings.live, **FAST))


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


def page(server, cookie=None, origin=SITE, headers=None):
    """The site's Bot page opening its live socket, as a browser does: its Origin and cookie, no
    header of its own."""
    sock = socket.create_connection(("127.0.0.1", server.server_port), timeout=WAIT)
    sent = {**({} if cookie is None else {"Cookie": cookie}), **(headers or {})}
    return connect(f"ws://{REMOTE}/live", sock=sock, origin=origin, additional_headers=sent,
                   open_timeout=WAIT, close_timeout=1)


def turned_away(server, cookie=None):
    """The close code of a page whose session does not open the socket."""
    with page(server, cookie) as ws:
        with pytest.raises(ConnectionClosed) as caught:
            ws.recv(timeout=WAIT)
    return caught.value.rcvd.code


def reads(server, cookie):
    with page(server, cookie) as ws:
        return ask(ws, "r1", "GET", "/status")["status"] == 200


def test_a_web_grant_opens_a_cookie_session_whose_page_watches_the_open_routes(settings, serve,
                                                                                provider):  # noqa: F811
    server = serve(settings)
    cookie, name, raw = opened(server, provider)
    for part in ("__Host-tickr_session=", "Secure", "HttpOnly", "SameSite=Strict", "Path=/"):
        assert part in raw
    assert "Domain" not in raw
    contract.write_status(settings.status_path, status())
    with page(server, cookie) as ws:
        (hello,) = frames(ws, "hello")
        send(ws, type="watch", id="w1", watches=[{"watch": "s", "path": "/status",
                                                  "have": None}])
        (pushed,) = frames(ws, "doc")
    assert hello["access_expires_at"] is None  # its end moves: the recheck finds it
    assert pushed["status"] == 200 and pushed["body"]["status"]["bot_state"] == "running"
    session = stored(settings)[name].session
    assert (session.account, session.client) == (ACCOUNT, "tickr-web")


def test_the_page_watches_the_days_signals_not_taken(settings, serve, provider):  # noqa: F811
    """The site's Bot page lists the signals the bot did not take (GET /skipped) on its socket."""
    on = replace(settings, web=replace(settings.web, read_routes=frozenset({"/skipped"})))
    server = serve(on)
    cookie, _name, _raw = opened(server, provider)
    with page(server, cookie) as ws:
        frames(ws, "hello")
        send(ws, type="watch", id="w1", watches=[{"watch": "k", "path": "/skipped",
                                                  "have": None}])
        (pushed,) = frames(ws, "doc")
    assert pushed["status"] == 200 and pushed["body"]["signals"] == []


def test_the_page_watches_the_days_hours_and_a_symbols_bars(settings, serve, provider):  # noqa: F811
    """The site's pages draw the trading day from the bot's hours (GET /jobs) and each open
    position's day from its minute bars (GET /bars), on the socket."""
    on = replace(settings, web=replace(settings.web, read_routes=frozenset({"/jobs", "/bars"})))
    server = serve(on)
    cookie, _name, _raw = opened(server, provider)
    with page(server, cookie) as ws:
        frames(ws, "hello")
        send(ws, type="watch", id="w1", watches=[
            {"watch": "hours", "path": "/jobs", "have": None},
            {"watch": "day", "path": "/bars?symbol=ABCD&date=2026-11-16", "have": None}])
        pushed = {f["watch"]: f for f in frames(ws, "doc", 2)}
    assert pushed["hours"]["status"] == 200 and "session" in pushed["hours"]["body"]
    assert pushed["day"]["status"] == 200 and pushed["day"]["body"]["symbol"] == "ABCD"


def test_the_page_reaches_nothing_else_and_its_cookie_is_no_bearer_token(settings, serve,
                                                                         provider):  # noqa: F811
    server = serve(settings)
    cookie, _, _ = opened(server, provider)
    with page(server, cookie) as ws:
        assert ask(ws, "r1", "GET", "/account")["status"] == 404  # not in read_routes
        for n, path in enumerate(("/commands/stop", "/commands/flatten", "/settings/apply",
                                  "/session", websession.SESSION_ROUTE)):
            assert ask(ws, f"c{n}", "POST", path, key=f"k{n}", body={})["status"] == 404
        send(ws, type="watch", id="w1", watches=[{"watch": "a", "path": "/account",
                                                  "have": None}])
        assert reply(ws, "w1")["status"] == 400
    assert not settings.inbox.exists() or list(settings.inbox.glob("*.json")) == []
    secret = cookie.split("=", 1)[1]
    assert remote(server, "GET", "/status", token=secret)[0].status == 401


@pytest.mark.parametrize("path", ["/status", "/account", websession.ACTIVE_ROUTE])
def test_the_cookie_reads_nothing_over_http(settings, serve, provider, path):  # noqa: F811
    server = serve(settings)
    cookie, _, _ = opened(server, provider)
    assert web(server, "GET", path, cookie)[0].status == 403
    assert web(server, "POST", path, cookie, body={})[0].status == 403


def test_every_web_request_needs_the_site_origin_and_the_csrf_header(settings, serve,
                                                                      provider):  # noqa: F811
    server = serve(settings)
    cookie, name, _ = opened(server, provider)
    no_header = {websession.CSRF_HEADER: None}
    assert web(server, "POST", websession.END_ROUTE, cookie, body={},
               headers=no_header)[0].status == 403
    other = remote(server, "POST", websession.END_ROUTE, body={}, headers={
        "Origin": "https://evil.example", websession.CSRF_HEADER: "1", "Cookie": cookie})
    assert other[0].status == 403 and name in stored(settings)
    assert web(server, "POST", websession.SESSION_ROUTE, headers=no_header,
               body={"grant": web_grant(provider)})[0].status == 403


UPGRADE = {"Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Version": "13",
           "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="}


@pytest.mark.parametrize("origin", ["https://evil.example", "https://www.tickr.bot",
                                    "http://tickr.bot", "null", f"https://{REMOTE}", None])
def test_no_other_origin_opens_the_socket_with_the_cookie(settings, serve, provider, origin):  # noqa: F811
    server = serve(settings)
    cookie, _, _ = opened(server, provider)
    sent = {**UPGRADE, "Cookie": cookie, **({} if origin is None else {"Origin": origin})}
    assert remote(server, "GET", "/live", headers=sent)[0].status == (401 if origin is None
                                                                      else 403)


def test_the_site_opens_no_socket_while_web_sessions_are_off(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    cookie, _, _ = opened(server, provider)
    off = serve(replace(settings, web=None))
    assert remote(off, "GET", "/live",
                  headers={**UPGRADE, "Cookie": cookie, "Origin": SITE})[0].status == 403


def test_an_apps_token_opens_no_socket_from_the_site(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    token = doc(sign_in(server, grant(provider, sv=0))[1])["access_token"]
    sent = {**UPGRADE, "Origin": SITE}
    assert remote(server, "GET", "/live", token=token, headers=sent)[0].status == 400
    assert turned_away(server, f"__Host-tickr_session={token}") == live.ACCESS_EXPIRED


def test_a_grant_of_an_account_the_bot_does_not_list_opens_nothing(settings, serve, provider):  # noqa: F811
    """A member of tickr-auth signs in at the site with a right grant of its own account."""
    server = serve(settings)
    assert web(server, "POST", websession.SESSION_ROUTE,
               body={"grant": web_grant(provider, sub="member-1")})[0].status == 401
    assert sign_in(server, grant(provider, sv=0, sub="member-1"))[0].status == 401
    assert not settings.devices_path.exists()


def test_app_and_web_grants_are_each_refused_at_the_other_route(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    assert web(server, "POST", websession.SESSION_ROUTE,
               body={"grant": grant(provider, sv=0)})[0].status == 401
    assert sign_in(server, web_grant(provider))[0].status == 401


AUTH_ISSUER = "https://api.tickr.bot/auth"


def test_the_site_signs_in_with_its_own_issuer_while_the_apps_keep_theirs(settings, serve,  # noqa: F811
                                                                         provider):
    """The site may move to tickr-auth before the apps: its own issuer and pinned key."""
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = other.public_key().public_bytes(serialization.Encoding.PEM,
                                          serialization.PublicFormat.SubjectPublicKeyInfo)
    web_rules = replace(settings.web, key=signin.load_key(pem.decode("ascii")),
                        signin=replace(settings.web.signin, issuer=AUTH_ISSUER))
    server = serve(replace(settings, web=web_rules))
    resp, _ = web(server, "POST", websession.SESSION_ROUTE,
                  body={"grant": web_grant(other, iss=AUTH_ISSUER)})
    assert resp.status == 200
    assert sign_in(server, grant(provider, sv=0))[0].status == 200  # the apps keep theirs
    # (Two refusals only: a third failure from one address turns into the address limit.)
    assert web(server, "POST", websession.SESSION_ROUTE,
               body={"grant": web_grant(provider)})[0].status == 401
    assert sign_in(server, grant(other, sv=0, iss=AUTH_ISSUER))[0].status == 401


def test_sign_out_ends_the_session_and_clears_the_cookie(settings, serve, provider, alerts):  # noqa: F811
    server = serve(settings)
    cookie, name, _ = opened(server, provider)
    with page(server, cookie) as ws:
        frames(ws, "hello")
        resp, _ = web(server, "POST", websession.END_ROUTE, cookie, body={})
        assert closed_with(ws)[0] == live.REVOKED
    assert resp.status == 204 and "Max-Age=0" in resp.getheader("Set-Cookie")
    assert resp.getheader("Access-Control-Allow-Origin") == SITE
    assert resp.getheader("Access-Control-Allow-Credentials") == "true"
    assert name not in stored(settings)
    assert turned_away(server, cookie) == live.ACCESS_EXPIRED
    assert any("signed out on the site" in text for _, text in alerts.shown)


def test_a_revoke_ends_the_browser_session(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    cookie, name, _ = opened(server, provider)
    with page(server, cookie) as ws:
        frames(ws, "hello")
        assert name in apply(server, ACCOUNT, 1)
        assert closed_with(ws)[0] == live.REVOKED
    assert turned_away(server, cookie) == live.ACCESS_EXPIRED
    # One issuer for both here, so the revoke raises the apps' floor and the site's.
    assert revocation.load(settings.revocation_path).accounts == {
        ACCOUNT: 1, revocation.floor_key(ACCOUNT, True): 1}


def test_the_sites_versions_never_lock_out_an_app_of_another_issuer(settings, serve,  # noqa: F811
                                                                    provider):
    """The site signs in through its own issuer (versioned) and the apps through theirs (no
    version): a site sign-in or a revoke at a higher version ends the site's sessions only, and
    an app still signs in."""
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = other.public_key().public_bytes(serialization.Encoding.PEM,
                                          serialization.PublicFormat.SubjectPublicKeyInfo)
    web_rules = replace(settings.web, key=signin.load_key(pem.decode("ascii")),
                        signin=replace(settings.web.signin, issuer=AUTH_ISSUER,
                                       require_version=True))
    apps = replace(settings.signin_rules, require_version=False)
    server = serve(replace(settings, web=web_rules, signin_rules=apps))
    resp, payload = sign_in(server, grant(provider))  # an app, no version
    assert resp.status == 200
    app_token = doc(payload)["access_token"]
    resp, _ = web(server, "POST", websession.SESSION_ROUTE,
                  body={"grant": grant(other, sv=3, aud=WEB_AUDIENCE, client_id="tickr-web",
                                     iss=AUTH_ISSUER)})
    assert resp.status == 200
    assert remote(server, "GET", "/status", token=app_token)[0].status != 401
    ended = apply(server, ACCOUNT, 5)
    assert all(websession.NAME_PREFIX in n for n in ended) and ended
    assert remote(server, "GET", "/status", token=app_token)[0].status != 401
    assert sign_in(server, grant(provider), "Dana iPad")[0].status == 200
    assert revocation.load(settings.revocation_path).accounts == {
        ACCOUNT: 0, revocation.floor_key(ACCOUNT, True): 5}


def test_through_one_issuer_a_newer_version_on_either_side_ends_both(settings, serve,  # noqa: F811
                                                                     provider):
    """While the site and the apps sign in through one issuer, their versions are one sequence:
    a site sign-in at a higher version ends the apps' older sign-ins and refuses their older
    grants, and both floors rise together."""
    server = serve(settings)
    resp, payload = sign_in(server, grant(provider, sv=1))
    assert resp.status == 200, payload
    app_token = doc(payload)["access_token"]
    resp, _ = web(server, "POST", websession.SESSION_ROUTE,
                  body={"grant": grant(provider, sv=2, aud=WEB_AUDIENCE, client_id="tickr-web")})
    assert resp.status == 200
    assert remote(server, "GET", "/status", token=app_token)[0].status == 401
    assert sign_in(server, grant(provider, sv=1), "Dana iPad")[0].status == 401
    assert revocation.load(settings.revocation_path).accounts == {
        ACCOUNT: 2, revocation.floor_key(ACCOUNT, True): 2}


def _as_shipped(settings, tmp_path):  # noqa: F811
    """`settings` with the shipped sign-in rules of the apps and the site (config/bot.toml), only
    the account, the key and the site's origin swapped for the test's."""
    shipped = settings_from_config(config.load(ROOT / "config" / "bot.toml", root=tmp_path))
    assert apps_follow(shipped)  # one issuer: the apps' and the site's versions are one count
    apps = replace(shipped.signin_rules, accounts=frozenset({ACCOUNT}))
    site = replace(shipped.web.signin, accounts=frozenset({ACCOUNT}))
    return replace(settings, signin_rules=apps, web=replace(settings.web, signin=site)), apps, site


def _shipped_grant(provider, rules, sv, client):  # noqa: F811
    return grant(provider, sv=sv, iss=rules.issuer, aud=rules.audience, client_id=client)


@pytest.mark.parametrize("ending", ["site sign-in", "revoke"])
def test_as_shipped_a_version_0_app_sign_in_ends_at_the_first_higher_version(
        settings, serve, provider, tmp_path, ending):  # noqa: F811
    """With the shipped config an app signed in at version 0 (as every device signed in through
    tickr.bot is) is ended by the first site sign-in at a higher version, or by a revoke, and a
    version-0 grant is refused from then on."""
    shipped, apps, site = _as_shipped(settings, tmp_path)
    server = serve(shipped)
    resp, payload = sign_in(server, _shipped_grant(provider, apps, 0, "tickr-ios"))
    assert resp.status == 200, payload
    app_token = doc(payload)["access_token"]
    if ending == "site sign-in":
        resp, _ = web(server, "POST", websession.SESSION_ROUTE,
                      body={"grant": _shipped_grant(provider, site, 1, "tickr-web")})
        assert resp.status == 200
    else:
        apply(server, ACCOUNT, 1)
    assert remote(server, "GET", "/status", token=app_token)[0].status == 401
    mac = _shipped_grant(provider, apps, 0, "tickr-mac")
    assert sign_in(server, mac, "Dana Mac")[0].status == 401
    mac = _shipped_grant(provider, apps, 1, "tickr-mac")
    assert sign_in(server, mac, "Dana Mac")[0].status == 200


def test_a_revoke_while_web_sessions_are_off_still_ends_a_listed_one(settings, serve,  # noqa: F811
                                                                     provider):
    """A browser session stays on the list while web sessions are switched off; a revoke then
    raises its recorded floor too, so its cookie never works again when the switch is back."""
    on = serve(settings)
    cookie, _, _ = opened(on, provider)
    floors = revocation.load(settings.revocation_path).accounts
    assert floors.get(revocation.floor_key(ACCOUNT, True)) == 0
    off = serve(replace(settings, web=None))
    apply(off, ACCOUNT, 3)
    assert revocation.load(settings.revocation_path).accounts == {
        ACCOUNT: 3, revocation.floor_key(ACCOUNT, True): 3}
    again = serve(settings)
    assert turned_away(again, cookie) == live.ACCESS_EXPIRED


def test_idle_moves_only_with_owner_activity_and_never_past_the_end(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    cookie, name, _ = opened(server, provider)
    first = stored(settings)[name].session.access_expires_at
    with page(server, cookie) as ws:
        frames(ws, "hello")
        server.clock.now += timedelta(seconds=120)
        assert ask(ws, "r1", "GET", "/status")["status"] == 200  # a read moves nothing
        assert stored(settings)[name].session.access_expires_at == first
        assert ask(ws, "a1", "POST", websession.ACTIVE_ROUTE)["status"] == 204
        moved = stored(settings)[name].session.access_expires_at
        assert moved > first and moved <= stored(settings)[name].session.expires_at
        server.clock.now = first + timedelta(seconds=1)  # past the end the socket opened with
        assert ask(ws, "a2", "GET", "/status")["status"] == 200
        server.clock.now = moved + timedelta(seconds=1)
        assert closed_with(ws) == (live.ACCESS_EXPIRED,
                                   "the browser session has ended; sign in on the site")
    assert turned_away(server, cookie) == live.ACCESS_EXPIRED


def test_a_page_gives_its_place_to_an_app_and_takes_none_from_one(settings, serve, provider):  # noqa: F811
    server = serve(replace(settings, live=replace(settings.live, max_sockets=1)))
    cookie, _, _ = opened(server, provider)
    token = doc(sign_in(server, grant(provider, sv=0))[1])["access_token"]
    with page(server, cookie) as ws:
        frames(ws, "hello")
        with open_live(server, token) as app:
            frames(app, "hello")
            assert closed_with(ws)[0] == live.REPLACED
            sent = {**UPGRADE, "Cookie": cookie, "Origin": SITE}
            assert remote(server, "GET", "/live", headers=sent)[0].status == 503
            assert ask(app, "r1", "GET", "/settings")["status"] == 200


def test_one_window_too_many_closes_the_browsers_oldest(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    cookie, _, _ = opened(server, provider)
    with page(server, cookie) as first, page(server, cookie) as second:
        frames(first, "hello")
        frames(second, "hello")
        with page(server, cookie) as third:
            frames(third, "hello")
            assert closed_with(first)[0] == live.REPLACED
            assert ask(second, "r1", "GET", "/status")["status"] == 200


def test_a_page_turned_away_is_logged_as_refused(settings, serve, provider, capsys):  # noqa: F811
    server = serve(settings)
    cookie, _, _ = opened(server, provider)
    capsys.readouterr()
    assert turned_away(server, "__Host-tickr_session=forged") == live.ACCESS_EXPIRED
    refused = capsys.readouterr().err
    assert '"GET /live HTTP/1.1" 401 ' in refused and f"host={REMOTE!r}" in refused
    assert " 101 " not in refused and "forged" not in refused
    assert reads(server, cookie)
    assert '"GET /live HTTP/1.1" 101 ' in capsys.readouterr().err


def test_a_preflight_answers_the_site_only_and_reads_no_credential(settings, serve):  # noqa: F811
    server = serve(settings)
    asked = {"Origin": SITE, "Access-Control-Request-Method": "POST"}
    resp, _ = remote(server, "OPTIONS", websession.SESSION_ROUTE, headers=asked)
    assert resp.status == 204
    assert websession.CSRF_HEADER in resp.getheader("Access-Control-Allow-Headers")
    assert remote(server, "OPTIONS", "/status", headers=asked)[0].status != 204
    assert remote(server, "OPTIONS", websession.SESSION_ROUTE,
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
    on = cfg  # on as shipped, with tickr-auth's issuer and pinned key
    assert _web(on, RULES).read_routes == frozenset(cfg.api.web_read_routes)
    web = _web(on, RULES)
    assert web.signin.issuer == cfg.api.web_signin_issuer == cfg.api.remote_signin_issuer
    assert web.signin.audience != cfg.api.remote_signin_audience  # kept apart by audience
    assert _web(on, RULES).signin.require_version
    assert _web(replace(cfg, api=replace(cfg.api, web_session_enabled=False)), RULES) is None
    with pytest.raises(ConfigError, match="remote_signin_accounts"):
        _web(on, None)
    for change in ({"web_read_routes": ("/status", "/commands/stop")},
                   {"web_signin_clients": ("tickr-ios",)},
                   {"web_signin_audience": cfg.api.remote_signin_audience},
                   {"web_cookie_name": "tickr_session"},
                   {"web_origin": "http://tickr.bot"},
                   {"web_signin_issuer": ""},
                   {"web_signin_key_file": "config/signin/missing.pem"}):
        with pytest.raises(ConfigError):
            _web(replace(on, api=replace(on.api, **change)), RULES)


def test_the_sites_rules_come_from_its_own_keys_and_leave_the_apps_alone(tmp_path, monkeypatch):
    import tickr.version as running_code
    from tickr import config
    from tickr.api.server import _web
    from tickr.config import ConfigError

    from .test_server import ROOT
    monkeypatch.setattr(running_code, "CODE_ROOT", tmp_path)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    (tmp_path / "site.pem").write_bytes(other.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    (tmp_path / "broken.pem").write_text("-----BEGIN PUBLIC KEY-----\nnot a key\n", "ascii")
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    app = replace(RULES, require_version=False)
    on = replace(cfg, api=replace(cfg.api, web_session_enabled=True, web_signin_issuer=AUTH_ISSUER,
                                  web_signin_key_file="site.pem", web_signin_require_version=True))
    web = _web(on, app)
    assert (web.signin.issuer, web.signin.require_version) == (AUTH_ISSUER, True)
    assert web.key == signin.load_key((tmp_path / "site.pem").read_text("ascii"))
    assert (app.issuer, app.require_version) == (RULES.issuer, False)  # the apps' rules untouched
    with pytest.raises(ConfigError, match="web_signin_key_file"):
        _web(replace(on, api=replace(on.api, web_signin_key_file="broken.pem")), app)


def test_the_site_may_require_the_security_version_while_the_apps_do_not(settings, serve,  # noqa: F811
                                                                         provider):
    web_rules = replace(settings.web, signin=replace(settings.web.signin, require_version=True))
    apps = replace(settings.signin_rules, require_version=False)
    server = serve(replace(settings, web=web_rules, signin_rules=apps))
    unversioned = grant(provider, aud=WEB_AUDIENCE, client_id="tickr-web")
    assert web(server, "POST", websession.SESSION_ROUTE,
               body={"grant": unversioned})[0].status == 401
    assert web(server, "POST", websession.SESSION_ROUTE,
               body={"grant": web_grant(provider)})[0].status == 200
    assert sign_in(server, grant(provider))[0].status == 200  # an app's grant needs no version


def test_a_signed_out_tab_never_spends_the_shared_address_budget(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    for _ in range(settings.auth_failures + 2):  # opening with no cookie
        assert turned_away(server) == live.ACCESS_EXPIRED
    cookie = opened(server, provider)[0]  # the budget is untouched: a sign-in still works
    for _ in range(settings.auth_failures + 1):  # a cookie that matches nothing does count
        code = turned_away(server, "__Host-tickr_session=forged")
    assert code == live.TOO_MANY
    assert reads(server, cookie)  # the signed-in browser behind that address still opens it


def test_a_blocked_address_takes_each_credential_only_where_it_belongs(settings, serve, provider):  # noqa: F811
    server = serve(replace(settings, auth_failures=1))
    cookie, _, _ = opened(server, provider)
    token = doc(sign_in(server, grant(provider, sv=0))[1])["access_token"]
    assert remote(server, "GET", "/status", token="wrong")[0].status == 401
    assert remote(server, "GET", "/status", token="wrong")[0].status == 429  # blocked
    # A browser's secret is known but is no bearer token; an app's token is never a cookie.
    resp, payload = remote(server, "GET", "/status", token=cookie.split("=", 1)[1])
    assert resp.status == 401 and "not a bearer token" in doc(payload)["cause"]
    assert turned_away(server, f"__Host-tickr_session={token}") == live.TOO_MANY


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
    conn.request("OPTIONS", websession.SESSION_ROUTE, headers={
        "Host": REMOTE, "Origin": SITE, "Access-Control-Request-Method": "POST"})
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


def test_the_page_follows_the_checkpoint(settings, serve, provider,
                                                                   tmp_path):  # noqa: F811
    server, clock, snapshot = _gated(settings, serve, tmp_path)
    cookie, name, _ = opened(server, provider)
    contract.write_status(settings.status_path, status())
    assert reads(server, cookie)
    with page(server, cookie) as ws:
        frames(ws, "hello")
        clock.now += 121  # nothing fresh from tickr-auth: try later, still signed in
        assert closed_with(ws)[0] == live.UNAVAILABLE
    assert turned_away(server, cookie) == live.UNAVAILABLE and name in stored(settings)
    resp, _ = web(server, "POST", websession.SESSION_ROUTE, body={"grant": web_grant(provider)})
    assert resp.status == 503  # the sign-in is gated too
    assert server.reconciler.snapshot(snapshot(6, 0)) is None
    with page(server, cookie) as ws:
        frames(ws, "hello")
        assert server.reconciler.snapshot(snapshot(7, 0, eligible=False)) is None
        code, cause = closed_with(ws)
        assert code == live.REVOKED and authsync.NOT_ELIGIBLE in cause
    assert turned_away(server, cookie) == live.ACCESS_EXPIRED


def test_the_owners_action_is_gated_by_the_checkpoint(settings, serve, provider,
                                                      tmp_path):  # noqa: F811
    slow = replace(settings, live=replace(settings.live, auth_recheck_seconds=60))
    server, clock, _ = _gated(slow, serve, tmp_path)
    cookie, name, _ = opened(server, provider)
    before = stored(settings)[name].session.access_expires_at
    with page(server, cookie) as ws:
        frames(ws, "hello")
        server.clock.now += timedelta(seconds=120)
        clock.now += 121
        send(ws, type="request", id="a1", method="POST", path=websession.ACTIVE_ROUTE, key=None,
             body=None)
        assert closed_with(ws)[0] == live.UNAVAILABLE
    assert stored(settings)[name].session.access_expires_at == before


def test_a_browser_may_always_sign_out(settings, serve, provider, tmp_path):  # noqa: F811
    server, _, snapshot = _gated(settings, serve, tmp_path)
    cookie, name, _ = opened(server, provider)
    assert server.reconciler.snapshot(snapshot(6, 0, eligible=False)) is None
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
    with page(server, cookie) as ws:
        answer = ask(ws, "r1", "GET", "/devices")
    assert answer["status"] == 200, answer
    (row,) = answer["body"]["devices"]
    assert (row["kind"], row["this_device"]) == ("web", True)
    server = serve(replace(on, devices_enabled=False))
    cookie, _, _ = opened(server, provider)
    with page(server, cookie) as ws:
        assert ask(ws, "r1", "GET", "/devices")["status"] == 404


def test_a_browser_page_signs_the_accounts_other_devices_out(settings, serve, provider,
                                                             alerts):  # noqa: F811
    on = replace(settings, devices_enabled=True,
                 web=replace(settings.web, read_routes=frozenset({"/devices"})))
    server = serve(on)
    assert sign_in(server, grant(provider, sv=0), "Dana iPhone")[0].status == 200
    cookie, name, _ = opened(server, provider)
    with page(server, cookie) as ws:
        rows = ask(ws, "r1", "GET", "/devices")["body"]["devices"]
        assert [r["this_device"] for r in rows] == [True, False]
        assert ask(ws, "d1", "DELETE", f"/devices?id={rows[0]['id']}")["status"] == 409
        assert ask(ws, "d2", "DELETE", f"/devices?id={rows[1]['id']}")["status"] == 204
    assert set(stored(on)) == {name}
    assert any("signed out from another device" in text for _, text in alerts.shown)
    # Over HTTP the cookie signs nothing out, and a page that does not read the list sends no
    # DELETE at all.
    assert web(server, "DELETE", "/devices?others=1", cookie)[0].status == 403
    server = serve(replace(on, web=replace(settings.web, read_routes=frozenset({"/status"}))))
    cookie, _, _ = opened(server, provider)
    with page(server, cookie) as ws:
        assert ask(ws, "d1", "DELETE", "/devices?others=1")["status"] == 404


def test_a_browser_page_reads_and_sets_the_accounts_mark(settings, serve, provider):  # noqa: F811
    routes = frozenset({"/account/onboarding"})
    on = replace(settings, web=replace(settings.web, read_routes=routes))
    server = serve(on)
    assert sign_in(server, grant(provider, sv=0), "Dana iPhone")[0].status == 200
    cookie, _, _ = opened(server, provider)
    with page(server, cookie) as ws:
        assert ask(ws, "r1", "GET", "/account/onboarding")["body"]["tour_seen_at"] is None
        answer = ask(ws, "w1", "POST", "/account/onboarding/tour-seen", body={})
        assert answer["status"] == 200, answer
        assert answer["body"]["tour_seen_at"] is not None
    # Over HTTP the cookie sets nothing, and a page that does not read the marks cannot set them.
    assert web(server, "POST", "/account/onboarding/tour-seen", cookie, body={})[0].status == 403
    server = serve(replace(on, web=replace(settings.web, read_routes=frozenset({"/status"}))))
    cookie, _, _ = opened(server, provider)
    with page(server, cookie) as ws:
        assert ask(ws, "w1", "POST", "/account/onboarding/tour-seen", body={})["status"] == 404
