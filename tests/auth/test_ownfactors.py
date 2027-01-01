"""The Security page's side of an account: what it signs in with, and the removal of a passkey."""

from __future__ import annotations

import secrets
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import ThreadingHTTPServer

import pytest
from authenticator import OWNER, Authenticator
from test_accountsetup import _secret
from test_factors import GOOD, _acknowledged, _code
from test_factors import factors as factors  # noqa: F401  (the fixture, used by name)
from test_live_proof import SITE, _call
from test_site_grant import _signed_in

from tickr.auth import grant, ownfactors, server
from tickr.auth.store import Account

MAC = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/26.0 Safari/605"
OTHER = "2"


@pytest.fixture
def page(factors, cfg, rsa_key):  # noqa: F811
    f, store, device = factors
    on = replace(cfg, grant=replace(cfg.grant, web_enabled=True),
                 site=replace(cfg.site, enabled=True))
    signer = grant.signer(rsa_key, on.grant)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(
        server.Service.build(on, store, signer, f)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1], store, device, signer, on
    httpd.shutdown()
    httpd.server_close()


def _proof(port, device, purpose):
    status, body = _call(port, "/passkey/challenge", {"purpose": purpose})
    assert status == 200, body
    return device.assertion(body["challenge"])


def _second(store, account=OWNER, **made):
    """The id of one more passkey of the account, written as a registration leaves it."""
    return grant.b64(_added(store, account, **made).credential_id)


def _added(store, account=OWNER, **made):
    device = Authenticator(secrets.token_bytes(16))
    with store.ceremony() as work:
        held = work.passkeys_of(account)
        key = replace(device.passkey(), account_id=account, **made)
        if held:
            key = replace(key, user_handle=held[0].user_handle)
        work.add_passkey(key, datetime.now(UTC))
    device.handle = key.user_handle
    return device


def _listed(port, answer):
    return _call(port, "/account/factors", {"read": answer["account_read"]})


def test_the_site_lists_what_the_account_signs_in_with(page):
    port, store, device, _, on = page
    _second(store, system="iOS")
    status, signed = _signed_in(port, device)
    assert status == 200 and signed["account_read_expires_in"] == on.site.account_read_seconds
    status, listed = _listed(port, signed)
    assert status == 200 and listed["password"] is False and listed["totp"] is False
    old, new = listed["passkeys"]
    assert old["system"] is None and old["last_used_at"] is not None and old["created_at"]
    assert new["system"] == "iOS" and new["last_used_at"] is None
    status, changed = _call(port, "/password/set", {
        "proof": _proof(port, device, "password-set"), "password": GOOD})
    assert status == 200 and changed["status"] == "ok"
    # The change ended the read the page held and answered the next one.
    assert _listed(port, signed) == (401, {"error": ownfactors.READ_REFUSED})
    status, listed = _listed(port, changed)
    assert status == 200 and listed["password"] is True and listed["totp"] is False
    _, started = _call(port, "/totp/enroll", {"proof": _proof(port, device, "totp-enroll")})
    status, newest = _call(port, "/totp/enroll/confirm", {
        "enrollment": started["enrollment"],
        "code": _code(_secret(started), on, datetime.now(UTC))})
    assert status == 200 and _listed(port, changed)[0] == 401
    assert _listed(port, newest)[1]["totp"] is True


def test_an_app_gets_no_account_read(page):
    port, _, device, _, _ = page
    status, answer = _signed_in(port, device, "tickr-mac")
    assert status == 200 and "account_read" not in answer
    _, body = _call(port, "/passkey/challenge", {"purpose": "password-set"}, origin=None)
    status, answer = _call(port, "/password/set", {
        "proof": device.assertion(body["challenge"]), "password": GOOD}, origin=None)
    assert (status, answer) == (200, {"status": "ok"})


def test_only_an_unexpired_account_read_of_an_active_account_lists(page):
    port, store, device, signer, on = page
    now = datetime.now(UTC)
    _, signed = _signed_in(port, device)
    expired, _ = signer.account_read(
        on.site, OWNER, now - timedelta(seconds=on.site.account_read_seconds), 0)
    version = store.read().account(OWNER).security_version
    good, _ = signer.account_read(on.site, OWNER, now, version)
    assert _listed(port, {"account_read": good})[0] == 200
    head, claims, signature = good.split(".")
    broken = f"{head}.{claims}.{signature[::-1]}"
    nobody, _ = signer.account_read(on.site, "9", now, 0)
    for token in (expired, broken, nobody, signed["grant"], signed["site_grant"], "", "a.b.c",
                  "\u00e9.b.c", None, 7, ["x"]):
        assert _listed(port, {"account_read": token}) == (
            401, {"error": ownfactors.READ_REFUSED}), token
    with store.ceremony() as work:
        work.db.execute("UPDATE accounts SET active = 0 WHERE id = ?", (OWNER,))
    assert _listed(port, {"account_read": good})[0] == 401


def test_removing_a_passkey_ends_the_sign_ins_and_keeps_the_last_one(page):
    port, store, device, _, _ = page
    extra = _second(store)
    _, signed = _signed_in(port, device)
    before = store.read().account(OWNER).security_version
    status, changed = _call(port, "/passkey/remove", {
        "proof": _proof(port, device, "passkey-remove"), "id": extra})
    assert status == 200 and changed["status"] == "ok"
    assert store.read().account(OWNER).security_version == before + 1
    assert [e.cause for e in store.read().undelivered()][-1] == "passkey_removed"
    assert _listed(port, signed)[0] == 401
    (left,) = _listed(port, changed)[1]["passkeys"]
    assert left["id"] != extra
    for named, status, code in ((left["id"], 409, ownfactors.LAST_PASSKEY),
                                (extra, 404, ownfactors.NO_PASSKEY),
                                (None, 404, ownfactors.NO_PASSKEY)):
        assert _call(port, "/passkey/remove", {
            "proof": _proof(port, device, "passkey-remove"), "id": named}) == (
                status, {"error": code})
    assert store.read().account(OWNER).security_version == before + 1
    _acknowledged(store)
    assert _signed_in(port, device)[0] == 200


def test_a_passkey_may_remove_itself(page):
    port, store, device, _, _ = page
    other = _added(store)
    before = store.read().account(OWNER).security_version
    status, changed = _call(port, "/passkey/remove", {
        "proof": _proof(port, device, "passkey-remove"), "id": grant.b64(device.credential_id)})
    assert status == 200 and changed["status"] == "ok"
    assert store.read().account(OWNER).security_version == before + 1
    _acknowledged(store)
    assert _signed_in(port, device)[0] == 401
    assert _signed_in(port, other)[0] == 200


def test_a_passkey_of_another_account_or_a_proof_for_another_change_removes_nothing(page):
    port, store, device, _, _ = page
    extra = _second(store)
    with store.ceremony() as work:
        work.add_account(Account(OTHER, "other@example.invalid", "member", True),
                         datetime.now(UTC))
    foreign = _second(store, OTHER)
    assert _call(port, "/passkey/remove", {
        "proof": _proof(port, device, "passkey-remove"), "id": foreign}) == (
            404, {"error": ownfactors.NO_PASSKEY})
    assert _call(port, "/passkey/remove", {
        "proof": _proof(port, device, "passkey-register"), "id": extra})[0] == 401
    assert len(store.read().passkeys_of(OWNER)) == 2
    assert len(store.read().passkeys_of(OTHER)) == 1


def test_a_new_passkey_keeps_the_system_it_was_made_on(page):
    port, _, device, _, _ = page
    status, started = _call(port, "/passkey/register/start", {
        "proof": _proof(port, device, "passkey-register")})
    assert status == 200, started
    new = Authenticator(secrets.token_bytes(16))
    status, done = _call(port, "/passkey/register/finish", {
        "registration": started["registration"],
        "credential": new.registration(started["options"]["challenge"])}, SITE, agent=MAC)
    assert (status, done) == (200, {"status": "ok"})
    _, signed = _signed_in(port, device)
    assert [k["system"] for k in _listed(port, signed)[1]["passkeys"]] == [None, "macOS"]
