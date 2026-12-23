"""Signed-in devices bound to their account, revocation floors and the revoke listener
(api/revocation.py, api/revoke.py)."""

from __future__ import annotations

import base64
import hashlib
import itertools
import json
import stat
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from tickr.api import authpoll, authsocket, authsync, devices, revocation, signin
from tickr.api import server as api_server
from tickr.api.revoke import (
    CleanupPending,
    RevokeServer,
    apply,
    make_revoke_server,
    parse_event,
)
from tickr.api.server import LOCAL_DEVICE, SIMULATOR_DEVICE
from tickr.runtime.push_tokens import PushTokenStore, StoreError, parse_registration

from .test_remote import _serve, remote
from .test_server import Clock, doc, request
from .test_session import NAME, push_body, push_tokens, refresh
from .test_session import alerts as alerts  # noqa: F401 - fixtures used below
from .test_session import serve as serve  # noqa: F401
from .test_session import settings as base_settings  # noqa: F401
from .test_signin import ISSUED, RULES

ACCOUNT = "1"
SERVICE_TOKEN = "revoke-service-token-for-tests"
_ids = itertools.count()


@pytest.fixture(scope="module")
def provider():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def settings(base_settings, provider):  # noqa: F811
    pem = provider.public_key().public_bytes(serialization.Encoding.PEM,
                                             serialization.PublicFormat.SubjectPublicKeyInfo)
    return replace(base_settings, signin_key=signin.load_key(pem.decode("ascii")))


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def grant(provider, sv=None, **claims):
    issued = int(ISSUED.timestamp())
    payload = {"iss": RULES.issuer, "aud": RULES.audience, "token_use": "access", "scope": "bot",
               "iat": issued, "exp": issued + 30, "client_id": "tickr-ios", "sub": ACCOUNT,
               "jti": f"grant-{next(_ids)}"}
    if sv is not None:
        payload[signin.VERSION_CLAIM] = sv
    payload.update(claims)
    head = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    body = _b64(json.dumps(payload).encode())
    signature = provider.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{_b64(signature)}"


def sign_in(server, token, name=NAME):
    return remote(server, "POST", "/session", body={"grant": token, "name": name})


def floors(settings):
    return revocation.load(settings.revocation_path)


def stored(settings):
    return {d.name: d for d in devices.parse(settings.devices_path.read_text("ascii"))}


def test_a_sign_in_is_bound_to_its_account_and_writes_the_floor_first(settings, serve, provider):
    server = serve(settings)
    resp, payload = sign_in(server, grant(provider, sv=3))
    assert resp.status == 200, payload
    session = stored(settings)[NAME].session
    assert (session.account, session.client, session.security_version) == (ACCOUNT, "tickr-ios", 3)
    assert floors(settings).accounts == {ACCOUNT: 3}
    assert stat.S_IMODE(settings.revocation_path.stat().st_mode) == 0o600


def test_a_grant_from_before_a_security_change_is_refused(settings, serve, provider):
    server = serve(settings)
    assert sign_in(server, grant(provider, sv=2))[0].status == 200
    apply(server, ACCOUNT, 5)
    resp, payload = sign_in(server, grant(provider, sv=4), name="Mac")
    assert resp.status == 401 and "security change" in doc(payload)["cause"]
    assert sign_in(server, grant(provider, sv=5), name="Mac")[0].status == 200


def test_a_revoke_ends_access_refresh_and_push_tokens_at_once(settings, serve, provider, alerts):  # noqa: F811
    server = serve(settings)
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    assert remote(server, "POST", "/push-token", token=answer["access_token"],
                  body=push_body())[0].status == 200
    assert apply(server, ACCOUNT, 2) == (NAME,)
    resp, payload = remote(server, "GET", "/status", token=answer["access_token"])
    assert resp.status == 401
    assert refresh(server, answer["refresh_token"])[0].status == 401
    assert NAME not in stored(settings) and push_tokens(settings) == {}
    assert any("security change" in text for _, text in alerts.shown)


def test_repeated_and_older_events_never_end_a_later_sign_in(settings, serve, provider):
    server = serve(settings)
    assert sign_in(server, grant(provider, sv=1))[0].status == 200
    assert apply(server, ACCOUNT, 2) == (NAME,)
    later = doc(sign_in(server, grant(provider, sv=2))[1])
    assert apply(server, ACCOUNT, 2) == ()  # the same event again
    assert apply(server, ACCOUNT, 1) == ()  # an older one, late
    assert floors(settings).accounts == {ACCOUNT: 2}
    assert remote(server, "GET", "/status", token=later["access_token"])[0].status != 401


def test_a_crash_after_the_floor_write_is_refused_at_once_and_finished_later(
        settings, serve, provider):
    server = serve(settings)
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    assert remote(server, "POST", "/push-token", token=answer["access_token"],
                  body=push_body())[0].status == 200
    # Only the floor was written, then the process died: the device list still holds the device.
    settings.revocation_path.write_text(revocation.render(
        revocation.raised(floors(settings), ACCOUNT, 2, unbound=True)), "ascii")
    resp, payload = remote(server, "GET", "/status", token=answer["access_token"])
    assert resp.status == 401 and doc(payload)["cause"] == revocation.REVOKED
    assert NAME in stored(settings)
    assert apply(server, ACCOUNT, 2) == (NAME,)  # the retry finishes the cleanup
    assert NAME not in stored(settings) and push_tokens(settings) == {}


def test_a_refresh_sweeps_a_sign_in_a_floor_ended(settings, serve, provider, alerts):  # noqa: F811
    clock = Clock(ISSUED + timedelta(seconds=1))
    server = serve(settings, clock=clock)
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    settings.revocation_path.write_text(revocation.render(
        revocation.raised(floors(settings), ACCOUNT, 2)), "ascii")
    resp, payload = refresh(server, answer["refresh_token"])
    assert resp.status == 401 and NAME not in stored(settings)
    assert any("ended its sign-in" in text for _, text in alerts.shown)


def test_an_unbound_sign_in_lasts_until_the_first_revoke(settings, serve, provider):
    server = serve(settings)
    answer = doc(sign_in(server, grant(provider))[1])
    # As written before sessions were bound: no account, client or version.
    device = stored(settings)[NAME]
    unbound = replace(device, session=replace(device.session, account=None, client=None,
                                              security_version=None))
    settings.devices_path.write_text(devices.render((unbound,)), "ascii")
    assert remote(server, "GET", "/status", token=answer["access_token"])[0].status != 401
    assert apply(server, ACCOUNT, 1) == (NAME,)
    assert remote(server, "GET", "/status", token=answer["access_token"])[0].status == 401


def test_a_bound_sign_in_without_its_floor_is_refused(settings, serve, provider):
    server = serve(settings)
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    settings.revocation_path.unlink()
    resp, payload = remote(server, "GET", "/status", token=answer["access_token"])
    assert resp.status == 401 and doc(payload)["cause"] == revocation.NO_FLOOR


def test_an_unreadable_floor_file_refuses_every_sign_in(settings, serve, provider):
    server = serve(settings)
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    settings.revocation_path.write_text('{"accounts": {"1": -1}, "unbound_revoked": false}')
    assert remote(server, "GET", "/status", token=answer["access_token"])[0].status == 503
    assert sign_in(server, grant(provider, sv=1), name="Mac")[0].status == 503


def blocked(serve, settings, provider):  # noqa: F811
    """A server whose test client's address is blocked, and the tokens of a device signed in."""
    server = serve(replace(settings, auth_failures=1, pair_failures=1))
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    assert remote(server, "GET", "/status", token="wrong")[0].status == 401
    assert remote(server, "GET", "/status", token="wrong")[0].status == 429
    assert refresh(server, "nodot")[0].status == 401
    assert refresh(server, "nodot")[0].status == 429
    return server, answer


def test_a_blocked_address_with_an_expired_access_token_is_told_so(settings, serve, provider):
    server, answer = blocked(serve, settings, provider)
    server.clock.now += timedelta(seconds=settings.session_lifetimes.access_seconds)
    resp, payload = remote(server, "GET", "/status", token=answer["access_token"])
    assert resp.status == 401 and "has expired" in doc(payload)["cause"]


def test_a_blocked_address_with_a_token_a_floor_ended_is_told_so(settings, serve, provider):
    server, answer = blocked(serve, settings, provider)
    settings.revocation_path.write_text(revocation.render(
        revocation.raised(floors(settings), ACCOUNT, 2)), "ascii")
    resp, payload = remote(server, "GET", "/status", token=answer["access_token"])
    assert resp.status == 401 and doc(payload)["cause"] == revocation.REVOKED


def test_a_blocked_address_and_unreadable_files(settings, serve, provider):
    server, answer = blocked(serve, settings, provider)
    settings.revocation_path.write_text("{", "ascii")  # the token matches: not a guess
    assert remote(server, "GET", "/status", token=answer["access_token"])[0].status == 503
    assert refresh(server, answer["refresh_token"])[0].status == 503
    settings.devices_path.write_text("{", "ascii")  # nothing can match: refused as a guess
    assert remote(server, "GET", "/status", token=answer["access_token"])[0].status == 429


def test_a_paired_device_is_never_ended_by_a_revoke(settings, serve, provider):
    server = serve(settings)
    paired = devices.Device("Old phone", devices.digest("paired-token"), ISSUED, None)
    settings.devices_path.write_text(devices.render((paired,)), "ascii")
    assert apply(server, ACCOUNT, 3) == ()
    assert remote(server, "GET", "/status", token="paired-token")[0].status != 401


@pytest.mark.parametrize(("sv", "required", "cause"), [
    (None, True, "no security version"),
    ("2", False, "malformed"),
    (-1, False, "malformed"),
    (True, False, "malformed"),
])
def test_the_version_claim_is_checked(settings, serve, provider, sv, required, cause):
    rules = replace(RULES, require_version=required)
    server = serve(replace(settings, signin_rules=rules))
    resp, payload = sign_in(server, grant(provider, sv=sv))
    assert resp.status == 401 and cause in doc(payload)["cause"]


def test_a_partial_binding_in_the_device_file_is_refused(settings, serve, provider):
    serve(settings)
    sign_in(serve(settings), grant(provider, sv=1))
    raw = json.loads(settings.devices_path.read_text("ascii"))
    del raw["devices"][0]["session"]["client"]
    with pytest.raises(devices.DeviceFileError):
        devices.parse(json.dumps(raw))


# The listener.

@pytest.fixture
def revoker(settings, serve):
    server = serve(settings)
    settings.revoke_token_hash_path.write_text(
        hashlib.sha256(SERVICE_TOKEN.encode()).hexdigest() + "\n", "ascii")
    listener = _serve(RevokeServer(server))
    yield server, listener
    listener.shutdown()
    listener.server_close()


def post(listener, body, token=SERVICE_TOKEN, host=None):
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    return request(listener, "POST", "/internal/revoke", body, headers=headers, host=host)


BODY = {"event_id": "evt-1", "account": ACCOUNT, "security_version": 2, "cause": "password_set",
        "generation": "0" * 32, "revision": 5}
# What tickr-auth's sender posts (tests/auth/test_revoke.py renders the same bytes).
EVENT_FIXTURE = Path(__file__).parents[1] / "fixtures" / "revoke" / "event.json"


def test_the_listener_applies_a_revoke_and_answers_204(settings, revoker, provider):
    server, listener = revoker
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    resp, _ = post(listener, BODY)
    assert resp.status == 204
    assert remote(server, "GET", "/status", token=answer["access_token"])[0].status == 401
    assert post(listener, BODY)[0].status == 204  # a retry of the same event


@pytest.mark.parametrize(("change", "status"), [
    ({"token": "wrong"}, 401),
    ({"token": None}, 401),
    ({"host": "api.tickr.bot"}, 403),
    ({"body": {**BODY, "security_version": 0}}, 400),
    ({"body": {**BODY, "extra": 1}}, 400),
    ({"body": {**BODY, "event_id": "a b"}}, 400),
    ({"body": {**BODY, "account": "2"}}, 409),
    ({"body": {**BODY, "generation": "0" * 31}}, 400),
    ({"body": {**BODY, "generation": "G" * 32}}, 400),
    ({"body": {**BODY, "revision": 0}}, 400),
    ({"body": {**BODY, "revision": True}}, 400),
    ({"body": {**BODY, "revision": "5"}}, 400),
    ({"body": {k: v for k, v in BODY.items() if k != "revision"}}, 400),
])
def test_the_listener_refuses_anything_else(settings, revoker, provider, change, status):
    server, listener = revoker
    assert sign_in(server, grant(provider, sv=1))[0].status == 200
    resp, payload = post(listener, change.get("body", BODY), token=change.get("token",
                                                                              SERVICE_TOKEN),
                         host=change.get("host"))
    assert resp.status == status
    assert SERVICE_TOKEN.encode() not in payload
    assert floors(settings).accounts == {ACCOUNT: 1}


def test_the_senders_body_is_read():
    assert parse_event(json.loads(EVENT_FIXTURE.read_bytes()), sync=True)


def test_a_body_without_generation_and_revision_is_read_only_while_sync_is_off():
    legacy = {k: v for k, v in BODY.items() if k not in ("generation", "revision")}
    assert parse_event(legacy, sync=False)
    assert not parse_event(legacy, sync=True)
    assert parse_event(BODY, sync=False) and parse_event(BODY, sync=True)


LEGACY = {k: v for k, v in BODY.items() if k not in ("generation", "revision")}


def test_a_body_without_generation_and_revision_is_applied_while_sync_is_off(
        settings, revoker, provider):
    server, listener = revoker
    assert settings.auth_sync is None and server.reconciler is None
    assert sign_in(server, grant(provider, sv=1))[0].status == 200
    assert post(listener, LEGACY)[0].status == 204
    assert floors(settings).accounts == {ACCOUNT: 2}


@pytest.fixture
def synced_revoker(settings, serve, tmp_path):  # noqa: F811
    synced = replace(settings, auth_sync=authpoll.SyncSettings(
        tmp_path / "checkpoint.json", authsync.Freshness(120, 30),
        authsocket.Source(tmp_path / "snapshot.sock", 1501, 2, 1024), 20))
    server = serve(synced)
    synced.revoke_token_hash_path.write_text(
        hashlib.sha256(SERVICE_TOKEN.encode()).hexdigest() + "\n", "ascii")
    listener = _serve(RevokeServer(server))
    yield synced, server, listener
    listener.shutdown()
    listener.server_close()


def test_with_sync_on_only_the_full_body_is_applied(synced_revoker, provider):
    synced, server, listener = synced_revoker
    # One checkpoint holder, shared by the phone's listener.
    assert server.reconciler is not None
    remote_listener = api_server.make_remote_server(server)
    try:
        assert remote_listener.reconciler is server.reconciler
    finally:
        remote_listener.server_close()
    assert post(listener, LEGACY)[0].status == 400
    assert floors(synced).accounts == {}
    assert post(listener, BODY)[0].status == 204
    assert floors(synced).accounts == {ACCOUNT: 2}


def test_with_sync_on_an_event_holds_its_account_in_the_checkpoint(synced_revoker, provider):
    synced, server, listener = synced_revoker
    authsync.save(synced.auth_sync.checkpoint, authsync.first({
        "generation": BODY["generation"], "revision": 4, "accounts": {ACCOUNT: {
            "version": 1, "eligible": True, "live": True, "changed_revision": 4,
            "oldest_undelivered_seconds": None}}}))
    server.reconciler = authsync.Reconciler(synced.auth_sync.checkpoint,
                                            synced.auth_sync.freshness)
    assert post(listener, BODY)[0].status == 204
    kept = authsync.load(synced.auth_sync.checkpoint)
    assert kept.accounts[ACCOUNT].version == 2 and kept.pending == {ACCOUNT: 5}
    assert server.reconciler.refused(ACCOUNT) == authsync.PENDING


def test_with_sync_on_an_unwritable_checkpoint_withholds_204(synced_revoker, provider,
                                                            monkeypatch):
    synced, server, listener = synced_revoker
    authsync.save(synced.auth_sync.checkpoint, authsync.first({
        "generation": BODY["generation"], "revision": 4, "accounts": {}}))
    server.reconciler = authsync.Reconciler(synced.auth_sync.checkpoint,
                                            synced.auth_sync.freshness)

    def broken(path, checkpoint):
        raise OSError("disk full")

    monkeypatch.setattr(authsync, "save", broken)
    assert post(listener, BODY)[0].status == 503  # tickr-auth sends it again
    assert floors(synced).accounts == {ACCOUNT: 2}  # the floor is in force all the same


def test_the_listener_answers_no_other_route(revoker):
    _, listener = revoker
    assert request(listener, "GET", "/status")[0].status == 404
    assert request(listener, "POST", "/session", {})[0].status == 404


def test_without_a_token_file_every_revoke_is_refused(settings, revoker):
    _, listener = revoker
    settings.revoke_token_hash_path.unlink()
    assert post(listener, BODY)[0].status == 401


def test_the_listener_is_off_at_port_0(settings, serve):
    server = serve(settings)
    assert make_revoke_server(server) is None


def test_a_sign_in_that_sweeps_others_names_them_in_its_alert(settings, serve, provider,
                                                              alerts):  # noqa: F811
    server = serve(settings)
    assert sign_in(server, grant(provider, sv=1), name="Old iPad")[0].status == 200
    # The floor rose and the process died before the cleanup: the next sign-in sweeps it.
    settings.revocation_path.write_text(revocation.render(
        revocation.raised(floors(settings), ACCOUNT, 2)), "ascii")
    assert sign_in(server, grant(provider, sv=2))[0].status == 200
    assert "Old iPad" not in stored(settings)
    text = alerts.shown[-1][1]
    assert f"'{NAME}' signed in" in text and "ended the sign-in of 'Old iPad'" in text


def test_a_revoke_keeps_every_legitimate_push_token(settings, serve, provider):
    server = serve(settings)
    first = doc(sign_in(server, grant(provider, sv=1), name="Old iPad")[1])
    assert remote(server, "POST", "/push-token", token=first["access_token"],
                  body=push_body(token="b1" * 32))[0].status == 200
    assert apply(server, ACCOUNT, 2) == ("Old iPad",)
    later = doc(sign_in(server, grant(provider, sv=2))[1])
    assert remote(server, "POST", "/push-token", token=later["access_token"],
                  body=push_body(token="b2" * 32))[0].status == 200
    paired = devices.Device("Old phone", devices.digest("paired-token"), ISSUED, None)
    settings.devices_path.write_text(
        devices.render((*stored(settings).values(), paired)), "ascii")
    assert remote(server, "POST", "/push-token", token="paired-token",
                  body=push_body(token="b3" * 32))[0].status == 200
    store = settings.alerts.push_tokens
    for name, token in ((LOCAL_DEVICE, "b4"), (SIMULATOR_DEVICE, "b5"), ("Gone", "b6")):
        store.register(name, parse_registration(
            push_body(token=token * 32), settings.alerts.apns_topics,
            settings.alerts.apns_environments, ISSUED, expires_at=None))
    # A repeated event sweeps tokens without a device ("Gone"), and only those.
    assert apply(server, ACCOUNT, 2) == ()
    assert set(push_tokens(settings)) == {NAME, "Old phone", LOCAL_DEVICE, SIMULATOR_DEVICE}


def _failing_store(monkeypatch):
    def fail(*_args, **_kwargs):
        raise StoreError("disk full")
    monkeypatch.setattr(PushTokenStore, "remove_device", fail)
    monkeypatch.setattr(PushTokenStore, "keep_devices", fail)


def test_the_listener_withholds_204_until_the_push_tokens_are_swept(
        settings, revoker, provider, monkeypatch):
    server, listener = revoker
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    assert remote(server, "POST", "/push-token", token=answer["access_token"],
                  body=push_body())[0].status == 200
    with monkeypatch.context() as broken:
        _failing_store(broken)
        resp, payload = post(listener, BODY)
        assert resp.status == 503 and doc(payload) == {"error": "cleanup_pending"}
        # The revoke is in force all the same.
        assert floors(settings).accounts == {ACCOUNT: 2} and NAME not in stored(settings)
        assert remote(server, "GET", "/status", token=answer["access_token"])[0].status == 401
        assert set(push_tokens(settings)) == {NAME}
        assert post(listener, BODY)[0].status == 503  # still nothing swept
    assert post(listener, BODY)[0].status == 204  # the retry of the same event
    assert push_tokens(settings) == {}


def test_a_reused_name_never_keeps_the_earlier_holders_push_tokens(
        settings, serve, provider, monkeypatch):
    server = serve(settings)
    first = doc(sign_in(server, grant(provider, sv=1))[1])
    assert remote(server, "POST", "/push-token", token=first["access_token"],
                  body=push_body(token="b1" * 32))[0].status == 200
    with monkeypatch.context() as broken:
        _failing_store(broken)
        with pytest.raises(CleanupPending):
            apply(server, ACCOUNT, 2)
        # A new sign-in takes the name while the old token could not be dropped.
        assert sign_in(server, grant(provider, sv=2))[0].status == 200
    assert set(push_tokens(settings)) == {NAME}  # still the earlier holder's token
    assert apply(server, ACCOUNT, 2) == ()  # the retry sweeps it by its sign-in
    assert push_tokens(settings) == {}
    later = doc(sign_in(server, grant(provider, sv=2), name="Mac")[1])
    assert remote(server, "POST", "/push-token", token=later["access_token"],
                  body=push_body(token="b2" * 32))[0].status == 200
    assert apply(server, ACCOUNT, 2) == ()
    assert push_tokens(settings) == {"Mac": {"alert": "b2" * 32}}


def test_the_floor_is_in_the_directory_before_the_revoke_is_acknowledged(
        settings, serve, provider, monkeypatch):
    server = serve(settings)
    assert sign_in(server, grant(provider, sv=1))[0].status == 200
    synced = []
    real = api_server.contract.fsync_dir
    monkeypatch.setattr(api_server.contract, "fsync_dir",
                        lambda path: (synced.append(path), real(path)))
    apply(server, ACCOUNT, 2)
    assert settings.revocation_path.parent in synced
    # What a restart reads back: the raised floor, still owner-only.
    assert revocation.load(settings.revocation_path).accounts == {ACCOUNT: 2}
    assert stat.S_IMODE(settings.revocation_path.stat().st_mode) == 0o600


def test_a_repeat_that_finds_the_same_state_is_not_alerted_again(
        settings, serve, provider, monkeypatch, alerts):  # noqa: F811
    server = serve(settings)
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    assert remote(server, "POST", "/push-token", token=answer["access_token"],
                  body=push_body())[0].status == 200
    before = len(alerts.shown)
    with monkeypatch.context() as broken:
        _failing_store(broken)
        for _ in range(3):
            with pytest.raises(CleanupPending):
                apply(server, ACCOUNT, 2)
    # The first names the ended sign-in, the second says only the sweep is pending; the third
    # finds the same state and stays quiet.
    assert len(alerts.shown) - before == 2
    assert apply(server, ACCOUNT, 2) == ()  # swept: nothing left to say
    assert len(alerts.shown) - before == 2


def test_an_unbound_token_under_a_name_a_sign_in_holds_is_swept(settings, serve, provider):
    server = serve(settings)
    assert sign_in(server, grant(provider, sv=1))[0].status == 200
    # Registered before tokens were bound to a sign-in (or by a paired device of that name).
    settings.alerts.push_tokens.register(NAME, parse_registration(
        push_body(token="b7" * 32), settings.alerts.apns_topics,
        settings.alerts.apns_environments, ISSUED, expires_at=None))
    assert apply(server, ACCOUNT, 1) == ()
    assert push_tokens(settings) == {}


def test_a_registration_never_lands_on_a_replacement_sign_in(settings, serve, provider,
                                                             monkeypatch):
    server = serve(settings)
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    real, calls = api_server.load_devices, []

    def replaced_after_the_guard(settings_):
        found = real(settings_)
        calls.append(1)
        if len(calls) == 1:
            return found  # what the guard sees
        # Meanwhile a new sign-in took the name.
        return tuple(replace(d, sha256=devices.digest("the new holder's token"),
                             session=replace(d.session, family="ef" * 16))
                     if d.name == NAME else d for d in found)

    monkeypatch.setattr(api_server, "load_devices", replaced_after_the_guard)
    resp, _ = remote(server, "POST", "/push-token", token=answer["access_token"],
                     body=push_body())
    assert resp.status == 401 and push_tokens(settings) == {}


def test_a_token_from_before_binding_keeps_its_signed_in_recipient(settings, serve, provider):
    server = serve(settings)
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    assert remote(server, "POST", "/push-token", token=answer["access_token"],
                  body=push_body())[0].status == 200
    family = stored(settings)[NAME].session.family
    # As the earlier release wrote it: schema 3, no family.
    store = settings.alerts.push_tokens
    old = json.loads(store.path.read_text("utf-8"))
    old["schema_version"] = 3
    for kinds in old["devices"].values():
        for entry in kinds.values():
            del entry["family"]
    store.path.write_text(json.dumps(old), "utf-8")
    assert store.current(store.read()) == {}  # unbound under a signed-in name: not current
    assert api_server.bind_push_tokens(settings) == 1  # at API start
    assert [t.family for t in store.current(store.read()).values()] == [family]
    assert api_server.bind_push_tokens(settings) == 0  # once only


def test_a_sign_in_a_raised_floor_ended_registers_nothing(settings, serve, provider):
    server = serve(settings)
    answer = doc(sign_in(server, grant(provider, sv=1))[1])
    assert remote(server, "POST", "/push-token", token=answer["access_token"],
                  body=push_body())[0].status == 200
    # The floor rose and the process died before the device list dropped the sign-in.
    settings.revocation_path.write_text(revocation.render(
        revocation.raised(floors(settings), ACCOUNT, 2, unbound=True)), "ascii")
    store = settings.alerts.push_tokens
    assert store.current(store.read()) == {}  # its token is no longer pushed to
    assert NAME in stored(settings)


def test_a_paired_device_whose_name_was_paired_again_registers_nothing(
        settings, serve, monkeypatch):
    server = serve(settings)
    old = devices.Device("Old phone", devices.digest("old-token"), ISSUED, None)
    settings.devices_path.write_text(devices.render((old,)), "ascii")
    real, calls = api_server.load_devices, []

    def paired_again_after_the_guard(settings_):
        calls.append(1)
        found = real(settings_)
        return found if len(calls) == 1 else tuple(
            replace(d, sha256=devices.digest("new-token")) for d in found)

    monkeypatch.setattr(api_server, "load_devices", paired_again_after_the_guard)
    resp, _ = remote(server, "POST", "/push-token", token="old-token", body=push_body())
    assert resp.status == 401 and push_tokens(settings) == {}
