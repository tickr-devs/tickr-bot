"""Signing a device in at the remote port with an account grant (POST /session), renewing its
tokens (POST /session/refresh) and signing it out (DELETE /session), against grants signed
offline with a test key (tests/fixtures/signin/)."""

from __future__ import annotations

import base64
import json
import shutil
import stat
from dataclasses import replace
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

import tickr.version as running_code
from tickr import config
from tickr.api import contract, devices, stepup
from tickr.api.server import make_remote_server, make_server, settings_from_config
from tickr.config import ConfigError
from tickr.runtime.alerts import Alerter, FeedNotifier
from tickr.runtime.push_tokens import StoreError, parse_registration

from .live_call import over_live
from .test_remote import REMOTE, _serve, remote, with_remote_hosts
from .test_risk_alert import Recorder
from .test_server import ROOT, Clock, doc
from .test_signin import FIXTURES, GRANTS, ISSUED, RULES, _key

NAME = "Dana iPhone"


@pytest.fixture
def settings(tmp_path):
    cfg = with_remote_hosts(config.load(ROOT / "config" / "bot.toml", root=tmp_path), REMOTE)
    # The site and revoke switches as these tests need them, apart from the shipped values.
    cfg = replace(cfg, api=replace(cfg.api, web_session_enabled=False, revoke_port=0))
    return replace(settings_from_config(cfg), port=0, remote_port=0, signin_rules=RULES,
                   signin_key=_key())


@pytest.fixture
def alerts():
    return Recorder()


@pytest.fixture
def serve(alerts):
    started = []

    def start(settings, now=ISSUED + timedelta(seconds=1), clock=None):
        local = _serve(make_server(settings, clock or Clock(now)))
        started.append(local)
        server = _serve(make_remote_server(local))
        started.append(server)
        cfg = config.load(ROOT / "config" / "bot.toml")
        local.alerter = server.alerter = Alerter(cfg.alerts, "Tickr", alerts)
        return server

    yield start
    for server in reversed(started):
        server.shutdown()
        server.server_close()


def sign_in(server, case="valid", name=NAME):
    return remote(server, "POST", "/session", body={"grant": GRANTS["tokens"][case], "name": name})


def refresh(server, token):
    return remote(server, "POST", "/session/refresh", body={"refresh_token": token})


def kinds(alerts):
    return [title.rsplit(" ", 1)[-1] for title, _ in alerts.shown]


def test_a_grant_buys_a_token_pair_that_reads_the_bot(settings, serve, alerts):
    server = serve(settings)
    resp, payload = sign_in(server)
    assert resp.status == 200, payload
    answer = doc(payload)
    lifetimes = settings.session_lifetimes
    assert answer["access_expires_in"] == lifetimes.access_seconds
    assert answer["refresh_expires_in"] == lifetimes.refresh_seconds
    token = answer["access_token"]
    assert remote(server, "GET", "/status", token=token)[0].status != 401
    assert remote(server, "GET", "/status", token=answer["refresh_token"])[0].status == 401
    listed = devices.parse(settings.devices_path.read_text("utf-8"))
    assert [d.name for d in listed] == [NAME] and listed[0].session is not None
    stored = settings.devices_path.read_text("utf-8")
    assert token not in stored and answer["refresh_token"] not in stored
    assert stat.S_IMODE(settings.devices_path.stat().st_mode) == 0o600
    ((title, text),) = alerts.shown
    assert title.endswith("device-session") and f"'{NAME}' signed in with an account grant" in text
    assert token not in text and GRANTS["tokens"]["valid"] not in text


def test_the_sign_in_alert_names_its_sign_in_so_its_own_app_gets_no_push(
        settings, serve, tmp_path):
    """The feed line of a sign-in carries that sign-in's family (never only the name, which can
    change hands); the watchdog relays it to every app but that sign-in's."""
    server = serve(settings)
    path = tmp_path / "feed.jsonl"
    cfg = config.load(ROOT / "config" / "bot.toml")
    server.alerter = Alerter(cfg.alerts, "Tickr", FeedNotifier(path))
    assert sign_in(server)[0].status == 200
    server.alerter.flush()
    (line,) = [json.loads(raw) for raw in path.read_text("utf-8").splitlines()]
    family = stored_family(settings)
    assert line["device"] == family and f"'{NAME}' signed in" in line["text"]


def stored_family(settings):
    (device,) = devices.parse(settings.devices_path.read_text("utf-8"))
    return device.session.family


def test_a_grant_buys_one_token_only_across_a_restart(settings, serve):
    assert sign_in(serve(settings))[0].status == 200
    resp, payload = sign_in(serve(settings))  # a new server process reads the used-grant file
    assert resp.status == 401 and "used already" in doc(payload)["cause"]
    used = settings.signin_used_path.read_text("ascii")
    assert "grant-1" not in used and stat.S_IMODE(settings.signin_used_path.stat().st_mode) == 0o600


def test_signing_in_again_replaces_that_devices_token(settings, serve):
    server = serve(settings)
    first = doc(sign_in(server)[1])["access_token"]
    second = doc(sign_in(server, "valid_mac_list_audience")[1])["access_token"]
    assert remote(server, "GET", "/status", token=first)[0].status == 401
    assert remote(server, "GET", "/status", token=second)[0].status != 401


@pytest.mark.parametrize("case", ["other_key", "tampered", "other_account", "long_life"])
def test_a_refused_grant_adds_nothing_and_never_echoes_the_grant(settings, serve, case):
    resp, payload = sign_in(serve(settings), case)
    assert resp.status == 401
    assert GRANTS["tokens"][case] not in payload.decode("utf-8")
    assert not settings.devices_path.exists() and not settings.signin_used_path.exists()


def test_an_expired_grant_is_refused(settings, serve):
    resp, payload = sign_in(serve(settings, now=ISSUED + timedelta(seconds=60)))
    assert resp.status == 401 and "expired" in doc(payload)["cause"]


@pytest.mark.parametrize("body", [
    {"grant": "x"}, {"grant": "x", "name": "a/b"}, {"grant": "", "name": NAME},
    {"grant": "x", "name": NAME, "y": 1},
])
def test_a_malformed_body_is_a_bad_request(settings, serve, body):
    assert remote(serve(settings), "POST", "/session", body=body)[0].status == 400


@pytest.mark.parametrize("name", ["local", "simulator"])
def test_the_bots_own_device_names_are_refused(settings, serve, name):
    resp, payload = sign_in(serve(settings), name=name)
    assert resp.status == 400 and "reserved" in doc(payload)["cause"]
    assert not settings.devices_path.exists() and not settings.signin_used_path.exists()


def test_sign_in_is_off_without_accounts(settings, serve):
    resp, payload = sign_in(serve(replace(settings, signin_rules=None, signin_key=None)))
    assert resp.status == 401 and "off" in doc(payload)["cause"]


def test_failed_sign_ins_count_against_the_pair_budget(settings, serve):
    server = serve(replace(settings, pair_failures=2))
    assert sign_in(server, "other_key")[0].status == 401
    assert sign_in(server, "other_key")[0].status == 401
    assert sign_in(server)[0].status == 429


def test_signing_out_revokes_only_that_device(settings, serve, alerts):
    server = serve(settings)
    token = doc(sign_in(server)[1])["access_token"]
    other = doc(sign_in(server, "valid_mac_list_audience", name="Mac")[1])["access_token"]
    resp, _ = remote(server, "DELETE", "/session", token=token)
    assert resp.status == 204
    assert remote(server, "GET", "/status", token=token)[0].status == 401
    assert remote(server, "GET", "/status", token=other)[0].status != 401
    assert kinds(alerts) == ["device-session"] * 3
    assert f"'{NAME}' signed out" in alerts.shown[-1][1]


def test_signing_out_ends_the_refresh_token_too(settings, serve):
    server = serve(settings)
    answer = doc(sign_in(server)[1])
    assert remote(server, "DELETE", "/session", token=answer["access_token"])[0].status == 204
    assert refresh(server, answer["refresh_token"])[0].status == 401


def test_a_refresh_rotates_both_tokens(settings, serve):
    clock = Clock(ISSUED + timedelta(seconds=1))
    server = serve(settings, clock=clock)
    first = doc(sign_in(server)[1])
    clock.now += timedelta(seconds=settings.session_lifetimes.access_seconds)
    resp, payload = remote(server, "GET", "/status", token=first["access_token"])
    assert resp.status == 401 and "POST /session/refresh" in doc(payload)["cause"]
    resp, payload = refresh(server, first["refresh_token"])
    assert resp.status == 200, payload
    second = doc(payload)
    assert second["access_token"] != first["access_token"]
    assert second["refresh_token"] != first["refresh_token"]
    assert second["refresh_token"].split(".")[0] == first["refresh_token"].split(".")[0]
    assert remote(server, "GET", "/status", token=second["access_token"])[0].status != 401
    stored = settings.devices_path.read_text("utf-8")
    assert second["refresh_token"] not in stored and second["access_token"] not in stored


def test_a_retired_refresh_token_signs_the_device_out(settings, serve, alerts):
    server = serve(settings)
    other = doc(sign_in(server, "valid_mac_list_audience", name="Mac")[1])
    first = doc(sign_in(server)[1])
    second = doc(refresh(server, first["refresh_token"])[1])
    resp, payload = refresh(server, first["refresh_token"])
    assert resp.status == 401 and "used already" in doc(payload)["cause"]
    assert first["refresh_token"] not in payload.decode("utf-8")
    assert remote(server, "GET", "/status", token=second["access_token"])[0].status == 401
    assert refresh(server, second["refresh_token"])[0].status == 401
    assert remote(server, "GET", "/status", token=other["access_token"])[0].status != 401
    names = [d.name for d in devices.parse(settings.devices_path.read_text("utf-8"))]
    assert names == ["Mac"]
    title, text = alerts.shown[-1]
    assert title.endswith("device-session") and f"'{NAME}' signed out" in text
    assert "already used" in text and first["refresh_token"] not in text


def test_a_refresh_after_the_refresh_lifetime_is_refused(settings, serve, alerts):
    clock = Clock(ISSUED + timedelta(seconds=1))
    server = serve(settings, clock=clock)
    first = doc(sign_in(server)[1])
    clock.now += timedelta(seconds=settings.session_lifetimes.refresh_seconds)
    resp, payload = refresh(server, first["refresh_token"])
    assert resp.status == 401 and "expired" in doc(payload)["cause"]
    assert not devices.parse(settings.devices_path.read_text("utf-8"))
    text = alerts.shown[-1][1]
    assert "signed out: its sign-in expired" in text and "copy" not in text


def test_no_refresh_outlives_the_sign_in(settings, serve):
    lifetimes = settings.session_lifetimes
    clock = Clock(ISSUED + timedelta(seconds=1))
    server = serve(settings, clock=clock)
    token = doc(sign_in(server)[1])["refresh_token"]
    end = clock.now + timedelta(seconds=lifetimes.session_seconds)
    step = timedelta(seconds=lifetimes.refresh_seconds - 1)
    while clock.now + step < end:
        clock.now += step
        resp, payload = refresh(server, token)
        assert resp.status == 200, payload
        answer = doc(payload)
        left = (end - clock.now).total_seconds()
        assert answer["refresh_expires_in"] <= left and answer["access_expires_in"] <= left
        token = answer["refresh_token"]
    clock.now = end
    assert refresh(server, token)[0].status == 401


@pytest.mark.parametrize("token", [
    "nodot", "short.secret", "0123456789abcdef" * 2 + ".", "0123456789abcdef" * 2 + ".x",
])
def test_an_unknown_refresh_token_is_refused_and_changes_nothing(settings, serve, alerts, token):
    server = serve(settings)
    sign_in(server)
    before = settings.devices_path.read_text("utf-8")
    resp, payload = refresh(server, token)
    assert resp.status == 401 and token not in payload.decode("utf-8")
    assert settings.devices_path.read_text("utf-8") == before
    assert kinds(alerts) == ["device-session"]


@pytest.mark.parametrize("body", [{}, {"refresh_token": ""}, {"refresh_token": 1},
                                  {"refresh_token": "x", "y": 1}])
def test_a_malformed_refresh_body_is_a_bad_request(settings, serve, body):
    assert remote(serve(settings), "POST", "/session/refresh", body=body)[0].status == 400


def test_failed_refreshes_count_against_the_pair_budget(settings, serve):
    server = serve(replace(settings, pair_failures=2))
    token = doc(sign_in(server)[1])["refresh_token"]
    assert refresh(server, "nodot")[0].status == 401
    assert refresh(server, "nodot")[0].status == 401
    assert refresh(server, "nodot")[0].status == 429
    resp, payload = refresh(server, token)  # the signed-in device behind it still renews
    assert resp.status == 200, payload
    assert remote(server, "GET", "/status",
                  token=doc(payload)["access_token"])[0].status == 404  # authorized; no status file


def test_a_used_refresh_token_from_a_blocked_address_signs_the_device_out(settings, serve, alerts):
    server = serve(replace(settings, pair_failures=1))
    used = doc(sign_in(server)[1])["refresh_token"]
    assert refresh(server, used)[0].status == 200
    assert refresh(server, "nodot")[0].status == 401  # starts the block
    assert refresh(server, "nodot")[0].status == 429
    resp, payload = refresh(server, used)
    assert resp.status == 401 and "used already" in doc(payload)["cause"]
    assert devices.parse(settings.devices_path.read_text("utf-8")) == ()
    assert [text for _, text in alerts.shown if "already used came back" in text]
    assert refresh(server, used)[0].status == 429  # it names no sign-in now: a guess again


def test_a_blocked_address_with_the_token_of_an_expired_sign_in_signs_it_out(settings, serve,
                                                                           alerts):
    server = serve(replace(settings, pair_failures=1))
    token = doc(sign_in(server)[1])["refresh_token"]
    server.clock.now += timedelta(seconds=settings.session_lifetimes.refresh_seconds)
    assert refresh(server, "nodot")[0].status == 401
    resp, payload = refresh(server, token)
    assert resp.status == 401 and "expired" in doc(payload)["cause"]
    assert devices.parse(settings.devices_path.read_text("utf-8")) == ()
    assert "its sign-in expired" in alerts.shown[-1][1]


@pytest.mark.parametrize("tail", ["", "."])
def test_a_blocked_address_with_only_a_sign_ins_family_is_a_guess(settings, serve, tail):
    server = serve(replace(settings, pair_failures=1))
    sign_in(server)
    before = settings.devices_path.read_text("utf-8")
    assert refresh(server, "nodot")[0].status == 401
    assert refresh(server, stored_family(settings) + tail)[0].status == 429
    assert settings.devices_path.read_text("utf-8") == before


def test_a_blocked_address_still_refuses_an_unreadable_device_list(settings, serve):
    server = serve(replace(settings, pair_failures=1))
    token = doc(sign_in(server)[1])["refresh_token"]
    assert refresh(server, "nodot")[0].status == 401
    settings.devices_path.write_text("{", "utf-8")
    assert refresh(server, token)[0].status == 429


def test_signing_out_needs_a_token(settings, serve):
    assert remote(serve(settings), "DELETE", "/session")[0].status == 401


def test_the_local_port_has_no_session_route(settings, serve):
    local = _serve(make_server(settings, Clock(ISSUED)))
    try:
        from .test_server import request
        assert request(local, "DELETE", "/session")[0].status == 405
    finally:
        local.shutdown()
        local.server_close()


def test_config_with_accounts_pins_the_key_file(tmp_path, monkeypatch):
    # The key is read from the code's checkout (CODE_ROOT); here a checkout without it, then with.
    monkeypatch.setattr(running_code, "CODE_ROOT", tmp_path)
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    cfg = replace(cfg, api=replace(cfg.api, remote_signin_accounts=("1",),
                                   web_session_enabled=False))
    with pytest.raises(ConfigError, match="remote_signin_key_file"):
        settings_from_config(cfg)
    target = tmp_path / cfg.api.remote_signin_key_file
    target.parent.mkdir(parents=True)
    shutil.copy(FIXTURES / "provider.pem", target)
    built = settings_from_config(cfg)
    assert built.signin_key == _key() and built.signin_rules.accounts == frozenset({"1"})
    json.dumps(built.signin_rules.issuer)  # a plain string from bot.toml


PUSH = "/push-token"
APNS_TOKEN = "a1" * 32  # a device token in hex, as APNs hands it to the app


def push_body(token=APNS_TOKEN, kind="alert"):
    return {"token": token, "environment": "development", "bundle_id": "bot.tickr.ios",
            "platform": "ios", "kind": kind}


def push_tokens(settings):
    """The stored push tokens: {device name: {kind: token}}."""
    path = settings.alerts.push_tokens.path
    if not path.exists():
        return {}
    devices_ = json.loads(path.read_text("utf-8"))["devices"]
    return {name: {kind: entry["token"] for kind, entry in kinds_.items()}
            for name, kinds_ in devices_.items()}


def test_a_push_registration_survives_a_refresh_and_delete_still_finds_it(settings, serve):
    clock = Clock(ISSUED + timedelta(seconds=1))
    server = serve(settings, clock=clock)
    first = doc(sign_in(server)[1])
    resp, payload = remote(server, "POST", PUSH, token=first["access_token"], body=push_body())
    assert resp.status == 200, payload
    clock.now += timedelta(seconds=settings.session_lifetimes.access_seconds)
    second = doc(refresh(server, first["refresh_token"])[1])
    # Still this device's registration: the key is its name, not its rotated token.
    assert push_tokens(settings) == {NAME: {"alert": APNS_TOKEN}}
    resp, payload = remote(server, "POST", PUSH, token=second["access_token"],
                           body=push_body("b2" * 32))
    assert resp.status == 200, payload
    assert push_tokens(settings) == {NAME: {"alert": "b2" * 32}}
    resp, payload = remote(server, "DELETE", PUSH, token=second["access_token"])
    assert resp.status == 200 and doc(payload)["registered"] is False
    assert push_tokens(settings) == {}


def test_an_account_id_may_not_take_the_sites_floor_prefix():
    """The site's floors are kept under `web-<account>`: an account named so would share them."""
    cfg = config.load(ROOT / "config" / "bot.toml")
    cfg = replace(cfg, api=replace(cfg.api, remote_signin_accounts=("1", "web-1")))
    with pytest.raises(ConfigError, match="may not begin with 'web-'"):
        settings_from_config(cfg)


def test_signing_out_drops_that_devices_push_tokens_only(settings, serve, alerts):
    server = serve(settings)
    token = doc(sign_in(server)[1])["access_token"]
    other = doc(sign_in(server, "valid_mac_list_audience", name="Mac")[1])["access_token"]
    for kind in ("alert", "activity_start"):
        remote(server, "POST", PUSH, token=token, body=push_body(kind=kind))
    remote(server, "POST", PUSH, token=other, body=push_body("c3" * 32))
    assert remote(server, "DELETE", "/session", token=token)[0].status == 204
    assert push_tokens(settings) == {"Mac": {"alert": "c3" * 32}}
    assert "push tokens" not in alerts.shown[-1][1]


def test_a_reused_refresh_token_drops_the_devices_push_tokens(settings, serve):
    server = serve(settings)
    first = doc(sign_in(server)[1])
    remote(server, "POST", PUSH, token=first["access_token"], body=push_body())
    doc(refresh(server, first["refresh_token"])[1])
    assert refresh(server, first["refresh_token"])[0].status == 401
    assert push_tokens(settings) == {}


def test_an_expired_sign_in_drops_the_devices_push_tokens(settings, serve):
    clock = Clock(ISSUED + timedelta(seconds=1))
    server = serve(settings, clock=clock)
    first = doc(sign_in(server)[1])
    remote(server, "POST", PUSH, token=first["access_token"], body=push_body())
    clock.now += timedelta(seconds=settings.session_lifetimes.refresh_seconds)
    assert refresh(server, first["refresh_token"])[0].status == 401
    assert push_tokens(settings) == {}


def test_signing_out_with_an_unreadable_push_store_still_signs_out(settings, serve, alerts):
    server = serve(settings)
    token = doc(sign_in(server)[1])["access_token"]
    path = settings.alerts.push_tokens.path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{", "utf-8")
    assert remote(server, "DELETE", "/session", token=token)[0].status == 204
    assert remote(server, "GET", "/status", token=token)[0].status == 401
    assert path.read_text("utf-8") == "{"
    text = alerts.shown[-1][1]
    assert f"'{NAME}' signed out" in text and "push tokens could not be dropped" in text


def _push_expiry(settings):
    return settings.alerts.push_tokens.read()[(NAME, contract.PushTokenKind.ALERT)].expires_at


def _session(settings):
    (device,) = devices.parse(settings.devices_path.read_text("utf-8"))
    return device.session


def _session_name(settings):
    (device,) = devices.parse(settings.devices_path.read_text("utf-8"))
    return device.name


def test_a_push_registration_expires_when_the_device_could_no_longer_refresh(settings, serve):
    """The push token's expiry is the moment `sessions.refresh` would refuse: the live refresh
    token's end (never past the sign-in's own end). A refresh moves it forward."""
    clock = Clock(ISSUED + timedelta(seconds=1))
    server = serve(settings, clock=clock)
    first = doc(sign_in(server)[1])
    remote(server, "POST", PUSH, token=first["access_token"], body=push_body())
    session = _session(settings)
    assert _push_expiry(settings) == session.refresh_expires_at < session.expires_at
    clock.now += timedelta(seconds=settings.session_lifetimes.access_seconds)
    second = doc(refresh(server, first["refresh_token"])[1])
    renewed = _session(settings).refresh_expires_at
    assert renewed > session.refresh_expires_at and _push_expiry(settings) == renewed
    # Never refreshed again: one instant before the refresh would be refused, both are alive;
    # at that instant the refresh is refused and the push token is dropped, with no API call.
    store = settings.alerts.push_tokens
    assert store.drop_expired(renewed - timedelta(microseconds=1)) == ()
    assert store.drop_expired(renewed) == (_session_name(settings),)
    assert push_tokens(settings) == {}
    clock.now = renewed
    resp, payload = refresh(server, second["refresh_token"])
    assert resp.status == 401 and "expired" in doc(payload)["cause"]


def test_the_push_expiry_never_passes_the_sign_ins_end(settings, serve):
    """Refreshing on time until the sign-in's end: the push token follows each refresh and the
    last one is capped at the end, as the refresh token is."""
    lifetimes = settings.session_lifetimes
    clock = Clock(ISSUED + timedelta(seconds=1))
    server = serve(settings, clock=clock)
    answer = doc(sign_in(server)[1])
    remote(server, "POST", PUSH, token=answer["access_token"], body=push_body())
    end = _session(settings).expires_at
    step = timedelta(seconds=lifetimes.refresh_seconds - 1)
    while clock.now + step < end:
        clock.now += step
        answer = doc(refresh(server, answer["refresh_token"])[1])
        assert _push_expiry(settings) == _session(settings).refresh_expires_at
    assert _push_expiry(settings) == end


def test_a_refresh_stands_when_the_push_expiry_cannot_be_moved(settings, serve, monkeypatch):
    clock = Clock(ISSUED + timedelta(seconds=1))
    server = serve(settings, clock=clock)
    first = doc(sign_in(server)[1])
    remote(server, "POST", PUSH, token=first["access_token"], body=push_body())
    before = _push_expiry(settings)

    def unreadable(_name, _at, _family):
        raise StoreError("push-tokens.json out of shape: ValueError")

    monkeypatch.setattr(settings.alerts.push_tokens, "renew", unreadable)
    resp, payload = refresh(server, first["refresh_token"])
    assert resp.status == 200, payload
    assert remote(server, "GET", "/status",
                  token=doc(payload)["access_token"])[0].status != 401
    assert _push_expiry(settings) == before  # expires early at worst; the app registers again


def test_signing_in_under_a_taken_name_drops_that_names_push_tokens(settings, serve, alerts):
    """The name changes hands: the new device never inherits the earlier one's push tokens."""
    server = serve(settings)
    token = doc(sign_in(server)[1])["access_token"]
    for kind in ("alert", "activity_start"):
        remote(server, "POST", PUSH, token=token, body=push_body(kind=kind))
    mac = parse_registration(push_body("c3" * 32), ("bot.tickr.ios",), {"development"},
                             ISSUED, expires_at=None)
    settings.alerts.push_tokens.register("Mac", mac)  # another device's: kept
    resp, payload = sign_in(server, "valid_mac_list_audience", name=NAME)
    assert resp.status == 200, payload
    assert push_tokens(settings) == {"Mac": {"alert": "c3" * 32}}
    text = alerts.shown[-1][1]
    assert f"'{NAME}' signed in" in text and "push tokens" not in text


def test_signing_in_with_an_unreadable_push_store_still_signs_in(settings, serve, alerts):
    server = serve(settings)
    path = settings.alerts.push_tokens.path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{", "utf-8")
    resp, payload = sign_in(server)
    assert resp.status == 200, payload
    assert remote(server, "GET", "/status", token=doc(payload)["access_token"])[0].status != 401
    assert path.read_text("utf-8") == "{"
    text = alerts.shown[-1][1]
    assert f"'{NAME}' signed in" in text and "push tokens could not be dropped" in text


def _step_up_key() -> str:
    point = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return base64.b64encode(point).decode("ascii")


def test_a_sign_in_registers_its_step_up_key_and_a_refresh_keeps_it(settings, serve, alerts):
    clock = Clock(ISSUED + timedelta(seconds=1))
    server = serve(settings, clock=clock)
    key = _step_up_key()
    resp, payload = remote(server, "POST", "/session", body={
        "grant": GRANTS["tokens"]["valid"], "name": NAME, "step_up_key": key})
    assert resp.status == 200, payload
    first = doc(payload)
    assert first["step_up_key"] is True
    ((_, text),) = alerts.shown
    assert "step-up key registered" in text and key not in text
    (device,) = devices.parse(settings.devices_path.read_text("utf-8"))
    assert device.session is not None and device.session.step_up_key == key
    resp, payload = refresh(server, first["refresh_token"])
    assert resp.status == 200 and doc(payload)["step_up_key"] is True
    (device,) = devices.parse(settings.devices_path.read_text("utf-8"))
    assert device.session is not None and device.session.step_up_key == key


def test_a_sign_in_without_a_step_up_key_has_none_and_a_new_sign_in_replaces_it(settings, serve):
    server = serve(settings)
    resp, payload = remote(server, "POST", "/session", body={
        "grant": GRANTS["tokens"]["valid"], "name": NAME, "step_up_key": _step_up_key()})
    assert resp.status == 200
    answer = doc(sign_in(server, "valid_mac_list_audience")[1])
    assert answer["step_up_key"] is False
    (device,) = devices.parse(settings.devices_path.read_text("utf-8"))
    assert device.session is not None and device.session.step_up_key is None
    assert doc(refresh(server, answer["refresh_token"])[1])["step_up_key"] is False


@pytest.mark.parametrize("key", ["not base64!", "BAAA", 7, None])
def test_a_bad_step_up_key_is_a_bad_request_and_spends_no_grant(settings, serve, key):
    resp, _ = remote(serve(settings), "POST", "/session", body={
        "grant": GRANTS["tokens"]["valid"], "name": NAME, "step_up_key": key})
    assert resp.status == 400
    assert not settings.devices_path.exists() and not settings.signin_used_path.exists()


PROOF = {"key_id": "abcd", "object": "abcd"}


@pytest.mark.parametrize("proof", [
    None, "abcd", ["abcd"], {}, {"key_id": "abcd"}, {"object": "abcd"}, PROOF | {"more": "x"},
    PROOF | {"object": ""}, PROOF | {"key_id": ""}, PROOF | {"object": 7},
    PROOF | {"key_id": None}])
def test_a_malformed_step_up_proof_is_a_bad_request_and_spends_no_grant(settings, serve, proof):
    resp, _ = remote(serve(settings), "POST", "/session", body={
        "grant": GRANTS["tokens"]["valid"], "name": NAME, "step_up_key": _step_up_key(),
        "step_up_attestation": proof})
    assert resp.status == 400
    assert not settings.devices_path.exists() and not settings.signin_used_path.exists()


def test_a_step_up_proof_without_its_key_is_a_bad_request_and_spends_no_grant(settings, serve):
    resp, _ = remote(serve(settings), "POST", "/session", body={
        "grant": GRANTS["tokens"]["valid"], "name": NAME, "step_up_attestation": PROOF})
    assert resp.status == 400
    assert not settings.devices_path.exists() and not settings.signin_used_path.exists()


def test_only_the_sign_in_takes_the_larger_body(settings, serve):
    server, larger = serve(settings), settings.step_up.sign_in_bytes
    usual = settings.max_request_body_bytes
    assert usual < larger
    for path, size, status in (("/session", usual, 400), ("/session", larger, 413),
                               ("/session/refresh", usual, 413)):
        resp, _ = remote(server, "POST", path, body={"grant": "x" * size})
        assert resp.status == status, (path, size)


@pytest.mark.parametrize("key,value", [
    ("step_up_attest_environments", ("appattest", "other")),
    ("step_up_mac_app_ids", ("TEAM.app",)), ("signin_max_request_bytes", 1)])
def test_a_bad_step_up_setting_is_refused(tmp_path, key, value):
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    api = replace(cfg.api, step_up_ios_app_ids=("TEAM.app",), step_up_mac_app_ids=())
    with pytest.raises(config.ConfigError, match=key):
        settings_from_config(replace(cfg, api=replace(api, **{key: value})))


@pytest.mark.parametrize("changed", [
    {"step_up_attested": False}, {"step_up_attested": 1}, {"step_up_attested": "true"},
    {"step_up_attested": True, "step_up_key": None}])
def test_a_device_file_with_a_bad_attested_mark_is_refused_never_guessed(settings, serve, changed):
    _signed_in_with_key(serve(settings))
    raw = json.loads(settings.devices_path.read_text("utf-8"))
    raw["devices"][0]["session"]["step_up_attested"] = True
    assert devices.parse(json.dumps(raw))[0].session.step_up_attested is True
    raw["devices"][0]["session"] |= changed
    with pytest.raises(devices.DeviceFileError):
        devices.parse(json.dumps(raw))


def test_a_device_file_with_a_bad_step_up_key_is_refused_never_guessed(settings, serve):
    server = serve(settings)
    assert sign_in(server)[0].status == 200
    raw = json.loads(settings.devices_path.read_text("utf-8"))
    raw["devices"][0]["session"]["step_up_key"] = "BAAA"
    with pytest.raises(devices.DeviceFileError):
        devices.parse(json.dumps(raw))


def _signed_in_with_key(server, name=NAME, case="valid"):
    resp, payload = remote(server, "POST", "/session", body={
        "grant": GRANTS["tokens"][case], "name": name, "step_up_key": _step_up_key()})
    assert resp.status == 200, payload
    return doc(payload)


def challenge(server, token, body=None):
    return over_live(server, "POST", "/commands/challenge", token,
                     body={"kind": "live-on"} if body is None else body)


def test_a_device_with_a_step_up_key_gets_a_one_use_challenge(settings, serve):
    server = serve(settings)
    answer = _signed_in_with_key(server)
    resp, payload = challenge(server, answer["access_token"])
    assert resp.status == 200, payload
    issued = doc(payload)
    assert len(base64.urlsafe_b64decode(issued["challenge"])) == settings.step_up.challenge_bytes
    assert contract.parse_time(issued["expires_at"]) == (
        ISSUED + timedelta(seconds=1 + settings.step_up.challenge_seconds))
    server.challenges.redeem(issued["challenge"], NAME, ISSUED + timedelta(seconds=2))


def test_a_device_without_a_step_up_key_gets_no_challenge(settings, serve):
    server = serve(settings)
    answer = doc(sign_in(server)[1])
    resp, payload = challenge(server, answer["access_token"])
    assert resp.status == 403 and doc(payload)["error"] == "biometric_required"
    assert [c["code"] for c in doc(payload)["cause_codes"]] == ["step_up_key_missing"]


@pytest.mark.parametrize("body", [{}, {"kind": "flatten"}, {"kind": "live-on", "x": 1}])
def test_a_malformed_challenge_body_is_a_bad_request(settings, serve, body):
    server = serve(settings)
    answer = _signed_in_with_key(server)
    assert challenge(server, answer["access_token"], body)[0].status == 400


def test_a_new_sign_in_or_a_sign_out_voids_the_devices_open_challenge(settings, serve):
    server = serve(settings)
    first = _signed_in_with_key(server)
    old = doc(challenge(server, first["access_token"])[1])["challenge"]
    second = _signed_in_with_key(server, case="valid_mac_list_audience")
    with pytest.raises(stepup.StepUpRefused):
        server.challenges.redeem(old, NAME, ISSUED + timedelta(seconds=2))
    pending = doc(challenge(server, second["access_token"])[1])["challenge"]
    assert remote(server, "DELETE", "/session", token=second["access_token"])[0].status == 204
    with pytest.raises(stepup.StepUpRefused):
        server.challenges.redeem(pending, NAME, ISSUED + timedelta(seconds=2))
