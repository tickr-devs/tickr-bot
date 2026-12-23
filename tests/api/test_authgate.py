"""The reconciliation gate (server._authority_refused): with `[api] auth_sync_enabled`, sign-in,
refresh and every request of a signed-in device follow tickr-auth's authority checkpoint."""

from __future__ import annotations

import json
import threading
from dataclasses import replace

import pytest

from tickr.api import authpoll, authsocket, authsync, devices
from tickr.api.server import LIVE_ACTIVITY, make_server

from .test_authsync import FRESH
from .test_authsync import Clock as MonoClock
from .test_dpop import Phone, bound_refresh, nonce_of, post
from .test_remote import NOW, paired, remote
from .test_revocation import ACCOUNT, grant, sign_in, stored
from .test_revocation import provider as provider  # noqa: F401 - fixtures used below
from .test_revocation import settings as settings  # noqa: F401
from .test_server import Clock, doc, request
from .test_session import NAME, refresh
from .test_session import alerts as alerts  # noqa: F401
from .test_session import serve as serve  # noqa: F401
from .test_session import settings as base_settings  # noqa: F401

GEN = "ab" * 16


def snapshot(revision, version=1, eligible=True):
    return json.dumps({"generation": GEN, "revision": revision, "accounts": {ACCOUNT: {
        "version": version, "eligible": eligible, "live": eligible,
        "changed_revision": revision, "oldest_undelivered_seconds": None}}})


@pytest.fixture
def gated(settings, serve, tmp_path):  # noqa: F811
    """A server with sync on, its checkpoint provisioned at revision 5 and fresh."""
    sync = authpoll.SyncSettings(tmp_path / "auth-sync.json", FRESH,
                                 authsocket.Source(tmp_path / "s.sock", 1501, 2, 1024), 20)
    server = serve(replace(settings, auth_sync=sync))
    authsync.save(sync.checkpoint, authsync.first(json.loads(snapshot(5))))
    clock = MonoClock()
    server.reconciler = authsync.Reconciler(sync.checkpoint, FRESH, clock)
    assert server.reconciler.snapshot(snapshot(5)) is None
    return server, clock


def test_off_gates_nothing(settings, serve, provider):  # noqa: F811
    server = serve(settings)
    assert server.reconciler is None
    assert sign_in(server, grant(provider, sv=1))[0].status == 200


def test_a_fresh_eligible_account_signs_in_refreshes_and_is_served(gated, provider):  # noqa: F811
    server, _ = gated
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    assert remote(server, "GET", LIVE_ACTIVITY, token=answer["access_token"])[0].status == 200
    assert refresh(server, answer["refresh_token"])[0].status == 200


def test_without_a_checkpoint_no_grant_is_spent(settings, serve, provider, tmp_path):  # noqa: F811
    sync = authpoll.SyncSettings(tmp_path / "auth-sync.json", FRESH,
                                 authsocket.Source(tmp_path / "s.sock", 1501, 2, 1024), 20)
    server = serve(replace(settings, auth_sync=sync))
    token = grant(provider, sv=1)
    resp, payload = sign_in(server, token)
    assert resp.status == 503 and authsync.UNINITIALIZED in doc(payload)["cause"]
    # Provisioned later, the same grant still works: the refusal spent nothing.
    authsync.save(sync.checkpoint, authsync.first(json.loads(snapshot(5))))
    server.reconciler = authsync.Reconciler(sync.checkpoint, FRESH, MonoClock())
    assert server.reconciler.snapshot(snapshot(5)) is None
    assert sign_in(server, token)[0].status == 200


def test_a_stale_checkpoint_refuses_requests_and_refresh_without_ending_the_sign_in(
        gated, provider):  # noqa: F811
    server, clock = gated
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    clock.now += FRESH.max_age_seconds + 1
    resp, payload = remote(server, "GET", LIVE_ACTIVITY, token=answer["access_token"])
    assert resp.status == 503 and authsync.STALE in doc(payload)["cause"]
    assert refresh(server, answer["refresh_token"])[0].status == 503
    assert sign_in(server, grant(provider, sv=1), name="Mac")[0].status == 503
    # A fresh snapshot again: the same refresh token still works (nothing was spent).
    assert server.reconciler.snapshot(snapshot(6)) is None
    assert refresh(server, answer["refresh_token"])[0].status == 200


def test_a_revoke_event_holds_the_account_until_a_snapshot_reaches_it(gated, provider):  # noqa: F811
    server, _ = gated
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    assert server.reconciler.event(GEN, ACCOUNT, 1, 7, None) is None
    resp, payload = remote(server, "GET", LIVE_ACTIVITY, token=answer["access_token"])
    assert resp.status == 503 and authsync.PENDING in doc(payload)["cause"]
    assert server.reconciler.snapshot(snapshot(6)) is None  # older than the event: still held
    assert remote(server, "GET", LIVE_ACTIVITY, token=answer["access_token"])[0].status == 503
    assert server.reconciler.snapshot(snapshot(7)) is None
    assert remote(server, "GET", LIVE_ACTIVITY, token=answer["access_token"])[0].status == 200


def test_an_account_tickr_auth_does_not_let_sign_in_is_401(gated, provider):  # noqa: F811
    server, _ = gated
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    assert server.reconciler.snapshot(snapshot(6, eligible=False)) is None
    resp, payload = remote(server, "GET", LIVE_ACTIVITY, token=answer["access_token"])
    assert resp.status == 401 and authsync.NOT_ELIGIBLE in doc(payload)["cause"]
    assert refresh(server, answer["refresh_token"])[0].status == 401
    assert sign_in(server, grant(provider, sv=1), name="Mac")[0].status == 401


def test_a_distrusted_checkpoint_refuses_everyone(gated, provider):  # noqa: F811
    server, _ = gated
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    other = json.loads(snapshot(9))
    other["generation"] = "cd" * 16
    assert server.reconciler.snapshot(json.dumps(other)) == authsync.GENERATION_CHANGED
    resp, payload = remote(server, "GET", LIVE_ACTIVITY, token=answer["access_token"])
    assert resp.status == 503 and authsync.GENERATION_CHANGED in doc(payload)["cause"]


def test_an_unbound_sign_in_is_401_while_sync_is_on(gated, provider, settings):  # noqa: F811
    server, _ = gated
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    device = stored(settings)[NAME]
    unbound = replace(device, session=replace(device.session, account=None, client=None,
                                              security_version=None))
    settings.devices_path.write_text(devices.render((unbound,)), "ascii")
    resp, payload = remote(server, "GET", LIVE_ACTIVITY, token=answer["access_token"])
    assert resp.status == 401 and "unbound_session" in doc(payload)["cause"]


def test_a_snapshot_that_raises_the_version_ends_older_sign_ins_without_an_event(
        gated, provider):  # noqa: F811
    server, _ = gated
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    # tickr-auth moved the account to version 2; its revoke event never arrived.
    assert server.reconciler.snapshot(snapshot(6, version=2)) is None
    resp, payload = remote(server, "GET", LIVE_ACTIVITY, token=answer["access_token"])
    assert resp.status == 401 and authsync.VERSION_BEHIND in doc(payload)["cause"]
    assert resp.getheader("WWW-Authenticate") == "Bearer"
    resp, _ = refresh(server, answer["refresh_token"])
    assert resp.status == 401 and resp.getheader("WWW-Authenticate") is None
    resp, _ = sign_in(server, grant(provider, sv=1), name="Mac")
    assert resp.status == 401 and resp.getheader("WWW-Authenticate") is None
    assert sign_in(server, grant(provider, sv=2), name="Mac")[0].status == 200


def test_a_device_may_always_sign_out_and_drop_its_push_token(gated, provider):  # noqa: F811
    server, clock = gated
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    clock.now += FRESH.max_age_seconds + 1
    assert remote(server, "GET", LIVE_ACTIVITY, token=answer["access_token"])[0].status == 503
    resp, payload = remote(server, "DELETE", "/push-token", token=answer["access_token"])
    assert resp.status == 200 and doc(payload)["registered"] is False
    assert remote(server, "DELETE", "/session", token=answer["access_token"])[0].status == 204
    assert NAME not in stored_names(server)


def test_an_unbound_sign_in_cannot_refresh_while_sync_is_on(gated, provider, settings):  # noqa: F811
    server, _ = gated
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    device = stored(settings)[NAME]
    unbound = replace(device, session=replace(device.session, account=None, client=None,
                                              security_version=None))
    settings.devices_path.write_text(devices.render((unbound,)), "ascii")
    resp, payload = refresh(server, answer["refresh_token"])
    assert resp.status == 401 and "unbound_session" in doc(payload)["cause"]
    assert stored(settings)[NAME] == unbound  # nothing written: the refresh token still stands


def stored_names(server):
    return {d.name for d in devices.parse(server.settings.devices_path.read_text("ascii"))}


def test_a_paired_device_and_the_local_port_are_not_gated(settings, serve, tmp_path):  # noqa: F811
    sync = authpoll.SyncSettings(tmp_path / "auth-sync.json", FRESH,
                                 authsocket.Source(tmp_path / "s.sock", 1501, 2, 1024), 20)
    synced = replace(settings, auth_sync=sync)
    server = serve(synced, now=NOW)
    assert server.reconciler is not None  # no checkpoint: every account would be refused
    token = paired(server, synced)
    assert remote(server, "GET", LIVE_ACTIVITY, token=token)[0].status == 200
    local = make_server(synced, Clock(NOW))
    try:
        threading.Thread(target=local.serve_forever, args=(0.01,), daemon=True).start()
        assert request(local, "GET", "/status")[0].status == 200
    finally:
        local.shutdown()
        local.server_close()


def test_a_refused_bound_refresh_leaves_its_token_live(gated, provider):  # noqa: F811
    server, clock = gated
    server.settings = replace(server.settings, bound_sessions=replace(
        server.settings.bound_sessions, enabled=True))
    phone = Phone()
    body = {"grant": grant(provider, sv=1), "name": NAME}
    nonce = nonce_of(server, phone, "/session", body)
    token = doc(post(server, "/session", body, phone.proof(nonce, "/session"))[1])["refresh_token"]
    clock.now += FRESH.max_age_seconds + 1
    assert bound_refresh(server, phone, token)[0].status == 503
    assert server.reconciler.snapshot(snapshot(6)) is None
    assert bound_refresh(server, phone, token)[0].status == 200
    # The account's version moved on: the bound sign-in ends like any other.
    assert server.reconciler.snapshot(snapshot(7, version=2)) is None
    assert bound_refresh(server, phone, token)[0].status == 401
