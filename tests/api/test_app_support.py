"""GET /app-support and the oldest app build the remote port serves ([api] app_min_build_*)."""

from __future__ import annotations

import threading
from dataclasses import replace

import pytest

from tickr import config
from tickr.api import contract
from tickr.api.contract import PushPlatform
from tickr.api.server import (
    LIVE_ACTIVITY,
    make_remote_server,
    make_server,
    settings_from_config,
)

from .schema_check import errors
from .test_remote import NOW, REMOTE, ROOT, paired, remote, with_remote_hosts
from .test_server import Clock, doc, request, schema

IOS_FLOOR = 5  # the iOS minimum these tests set; the Mac's stays 0
OLD, CURRENT, MAC = "ios 1.0 (4)", "ios 1.1 (5)", "macos 0.1 (1)"
HEADER = "Tickr-App"


def _servers(tmp_path, floors):
    cfg = with_remote_hosts(config.load(ROOT / "config" / "bot.toml", root=tmp_path), REMOTE)
    settings = replace(settings_from_config(cfg), port=0, remote_port=0, app_min_builds=floors)
    local = make_server(settings, Clock(NOW))
    remote_server = make_remote_server(local)
    for server in (local, remote_server):
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    return settings, local, remote_server


@pytest.fixture
def floored(tmp_path):
    """A bot whose iOS minimum is IOS_FLOOR: its settings, both listeners and a device token."""
    settings, local, remote_server = _servers(
        tmp_path, {PushPlatform.IOS: IOS_FLOOR, PushPlatform.MACOS: 0})
    yield settings, local, remote_server, paired(remote_server, settings)
    for server in (remote_server, local):
        server.shutdown()
        server.server_close()


def test_shipped_config_has_no_minimum(tmp_path):
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    assert set(settings_from_config(cfg).app_min_builds.values()) == {0}


def test_negative_minimum_refused_at_startup(tmp_path):
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    cfg = replace(cfg, api=replace(cfg.api, app_min_build_macos=-1))
    with pytest.raises(config.ConfigError, match="app_min_build"):
        settings_from_config(cfg)


def test_app_support_answers_without_a_token_on_both_ports(floored):
    _, local, remote_server, _ = floored
    for resp, payload in (request(local, "GET", "/app-support"),
                          remote(remote_server, "GET", "/app-support")):
        assert resp.status == 200, payload
        answer = doc(payload)
        assert errors(schema("app-support-v1"), answer) == []
        assert (answer["min_build_ios"], answer["min_build_macos"]) == (IOS_FLOOR, 0)


def test_app_support_takes_no_post(floored):
    _, _, remote_server, token = floored
    resp, _ = remote(remote_server, "POST", "/app-support", token=token, body={},
                     headers={HEADER: CURRENT})
    assert resp.status == 405


@pytest.mark.parametrize(("header", "status", "code"), [
    (None, 409, "app_update_required"),  # a build from before the header
    (OLD, 409, "app_update_required"),
    (CURRENT, 200, None),
    ("ios 2 (60)", 200, None),
    (MAC, 200, None),  # the Mac has no minimum
    ("ios 1.0", 400, "bad_request"),
    ("ios 1.0 (x)", 400, "bad_request"),
    ("android 1.0 (90)", 400, "bad_request"),
])
def test_status_by_app_build(floored, header, status, code):
    _, _, remote_server, token = floored
    resp, payload = remote(remote_server, "GET", LIVE_ACTIVITY, token=token,
                           headers={HEADER: header})
    assert resp.status == status, payload
    if code is not None:
        answer = doc(payload)
        assert answer["error"] == code
        assert errors(schema("error-v1"), answer) == []


def test_old_build_queues_no_command(floored):
    settings, _, remote_server, token = floored
    resp, payload = remote(remote_server, "POST", "/commands/flatten", token=token, body={},
                           headers={HEADER: OLD})
    assert resp.status == 409 and doc(payload)["error"] == "app_update_required"
    assert contract.count_inbox(settings.inbox) == 0


def test_authentication_comes_before_the_build_check(floored):
    _, _, remote_server, _ = floored
    resp, payload = remote(remote_server, "GET", LIVE_ACTIVITY, token="not-the-token",
                           headers={HEADER: OLD})
    assert resp.status == 401 and doc(payload)["error"] == "unauthorized"


def test_old_build_may_drop_its_push_token_and_sign_out(floored):
    _, _, remote_server, token = floored
    resp, payload = remote(remote_server, "DELETE", "/push-token", token=token,
                           headers={HEADER: OLD})
    assert resp.status == 200, payload
    resp, payload = remote(remote_server, "DELETE", "/session", token=token,
                           headers={HEADER: OLD})
    assert resp.status != 409, payload


def test_local_port_is_not_checked(floored):
    _, local, _, _ = floored
    resp, payload = request(local, "GET", "/status")
    assert resp.status == 200, payload


def test_no_minimum_needs_no_header(tmp_path):
    settings, local, remote_server = _servers(
        tmp_path, {PushPlatform.IOS: 0, PushPlatform.MACOS: 0})
    try:
        token = paired(remote_server, settings)
        resp, payload = remote(remote_server, "GET", LIVE_ACTIVITY, token=token)
        assert resp.status == 200, payload
    finally:
        for server in (remote_server, local):
            server.shutdown()
            server.server_close()
