"""Setting up an invited account (tickr.auth.accountsetup): password and TOTP with a setup token,
from the first passkey or a later passkey sign-in, until the account may get grants."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta

import pytest
from test_factors import GOOD, _acknowledged, _code, _proof
from test_factors import factors as factors  # noqa: F401  (the fixtures, used by name)
from test_invite import _device, _invited
from test_invite import serving as serving  # noqa: F401
from test_live_proof import _call

from tickr.auth import accountsetup, flows, invite, passkey, server
from tickr.auth.store import Refusal


def _joined(factors, cfg, now=None):
    """An invited person with their first passkey: (account id, device, the setup answer)."""
    f, store, owner = factors
    made = _invited(f, store, cfg, owner, now=now)
    started = invite.register_start(f, made["invite"], now=now)
    device = _device(started["options"])
    opened = invite.register_finish(f, started["registration"], device.registration(
        started["options"]["challenge"]), now=now)
    return made["account"], device, opened


def _secret(started):
    return base64.b32decode(started["secret"] + "=" * (-len(started["secret"]) % 8))


def _password(f, opened, now):
    return accountsetup.set_password(f, opened["setup"], GOOD, now=now)


def _totp(f, cfg, opened, now):
    started = accountsetup.totp_start(f, opened["setup"], now=now)
    f.totp_enroll_confirm(started["enrollment"], _code(_secret(started), cfg, now), now=now)


def test_password_then_totp_finish_the_setup(factors, cfg):
    f, store, _ = factors
    now = datetime.now(UTC)
    account, _, opened = _joined(factors, cfg, now)
    assert opened["missing"] == ["password", "totp"]
    assert _password(f, opened, now) == ["totp"]
    assert store.read().account(account).setup_required
    _totp(f, cfg, opened, now)
    done = store.read().account(account)
    assert not done.setup_required and done.security_version == 0
    assert store.read().db.execute("SELECT COUNT(*) FROM pending").fetchone()[0] == 0
    for use in (lambda: _password(f, opened, now), lambda: _totp(f, cfg, opened, now)):
        with pytest.raises(Refusal) as refused:
            use()
        assert refused.value.code == accountsetup.SETUP_REFUSED


def test_totp_first_leaves_the_token_for_the_password(factors, cfg):
    f, store, _ = factors
    now = datetime.now(UTC)
    account, _, opened = _joined(factors, cfg, now)
    _totp(f, cfg, opened, now)
    assert store.read().account(account).setup_required
    assert _password(f, opened, now) == []
    assert not store.read().account(account).setup_required


def test_a_newer_setup_token_an_expiry_or_a_change_ends_the_older(factors, cfg):
    f, store, _ = factors
    now = datetime.now(UTC)
    account, _, first = _joined(factors, cfg, now)
    with store.ceremony() as work:
        second = accountsetup.begin(f, work, work.account(account), now)
    with pytest.raises(Refusal, match="no open setup"):
        _password(f, first, now)
    late = now + timedelta(seconds=cfg.pending.setup_seconds)
    with pytest.raises(Refusal, match="no open setup"):
        _password(f, second, late)
    with store.ceremony() as work:
        work.advance(account, "sign_out_everywhere", now)
    with pytest.raises(Refusal, match="no open setup"):
        _password(f, second, now)
    assert store.read().password_hash(account) is None


def test_setup_that_ends_while_the_password_is_hashed_stores_none(factors, cfg, monkeypatch):
    f, store, _ = factors
    account, _, opened = _joined(factors, cfg)
    hashing = f.passwords.hash

    def disabled_meanwhile(value):
        with store.ceremony() as work:
            work.disable_account(account)
        return hashing(value)

    monkeypatch.setattr(f.passwords, "hash", disabled_meanwhile)
    with pytest.raises(Refusal, match="no open setup"):
        accountsetup.set_password(f, opened["setup"], GOOD)
    assert store.read().password_hash(account) is None


def test_setup_passwords_have_the_same_rules(factors, cfg):
    f, store, _ = factors
    account, _, opened = _joined(factors, cfg)
    for value, code in (("short", "password_length"), (7, "password_invalid"),
                        ("breached password!!", "password_breached")):
        with pytest.raises(Refusal) as refused:
            accountsetup.set_password(f, opened["setup"], value)
        assert refused.value.code == code
    assert store.read().password_hash(account) is None
    accountsetup.set_password(f, opened["setup"], GOOD)  # and the token is still good


def test_the_setup_token_opens_nothing_else(factors, cfg):
    f, _, _ = factors
    _, _, opened = _joined(factors, cfg)
    with pytest.raises(Refusal):
        f.totp_sign_in(opened["setup"], "123456")
    with pytest.raises(Refusal):
        f.totp_enroll_confirm(opened["setup"], "123456")
    with pytest.raises(Refusal):
        invite.register_start(f, opened["setup"])
    with pytest.raises(Refusal):
        flows.register_finish(f, opened["setup"], {})


def test_a_totp_change_outside_setup_still_ends_every_sign_in(factors, cfg):
    f, store, owner = factors
    now = datetime.now(UTC)
    started = f.totp_enroll_start(_proof(store, cfg, owner, passkey.PROOF_TOTP), now=now)
    f.totp_enroll_confirm(started["enrollment"], _code(_secret(started), cfg, now), now=now)
    assert store.read().account("1").security_version == 1


def _begun(f, store, now, account="1"):
    with store.ceremony() as work:
        return accountsetup.begin(f, work, work.account(account), now)


def test_an_account_outside_setup_gets_what_it_lacks_and_keeps_its_sign_ins(factors, cfg):
    f, store, _ = factors
    now = datetime.now(UTC)
    opened = _begun(f, store, now)
    assert opened["missing"] == ["password", "totp"]
    assert _password(f, opened, now) == ["totp"]
    _totp(f, cfg, opened, now)
    done = store.read().account("1")
    assert done.security_version == 0 and not done.setup_required
    assert store.read().password_hash("1") and store.read().totp("1")


def test_outside_setup_a_factor_that_is_there_is_never_replaced(factors, cfg):
    f, store, _ = factors
    now = datetime.now(UTC)
    opened = _begun(f, store, now)
    first, second = (accountsetup.totp_start(f, opened["setup"], now=now) for _ in range(2))
    f.totp_enroll_confirm(first["enrollment"], _code(_secret(first), cfg, now), now=now)
    kept = store.read().totp("1")
    with pytest.raises(Refusal) as refused:
        f.totp_enroll_confirm(second["enrollment"], _code(_secret(second), cfg, now), now=now)
    assert refused.value.code == flows.CODE_REFUSED
    with pytest.raises(Refusal, match="no open setup"):
        accountsetup.totp_start(f, opened["setup"], now=now)
    _password(f, opened, now)
    hashed = store.read().password_hash("1")
    with pytest.raises(Refusal, match="no open setup"):
        _password(f, opened, now)
    assert (store.read().totp("1"), store.read().password_hash("1")) == (kept, hashed)


def test_only_a_site_sign_in_asks_an_account_outside_setup_for_what_it_lacks(
        factors, cfg, serving, monkeypatch):
    f, store, owner = factors
    woken = []
    monkeypatch.setattr(server.Service, "wake_notifier", lambda self: woken.append(1))
    port = serving[0]()
    assert "grant" in _sign_in(port, owner, "tickr-ios")[1]
    status, opened = _sign_in(port, owner, "tickr-web")
    assert status == 200 and opened["missing"] == ["password", "totp"] and "grant" not in opened
    assert len(woken) == 2  # each sign-in may have ended an open recovery
    now = datetime.now(UTC)
    _password(f, opened, now)
    _totp(f, cfg, opened, now)
    assert "grant" in _sign_in(port, owner, "tickr-web")[1]


def _sign_in(port, device, client):
    origin = {} if client == "tickr-web" else {"origin": None}  # an app sends no Origin
    _, body = _call(port, "/passkey/challenge", {"client": client}, **origin)
    return _call(port, "/passkey/sign-in", {"credential": device.assertion(body["challenge"])},
                 **origin)


def test_a_person_who_stopped_goes_on_from_a_passkey_sign_in(factors, cfg, serving):
    f, store, owner = factors
    port = serving[0]()
    _, device, _ = _joined(factors, cfg)
    assert _sign_in(port, device, "tickr-ios") == (403, {"error": server.SETUP_REQUIRED})
    status, opened = _sign_in(port, device, "tickr-web")
    assert status == 200 and set(opened) == {"setup", "missing", "email", "expires_in"}
    assert _call(port, "/setup/password", {"setup": opened["setup"], "password": GOOD}) == \
        (200, {"missing": ["totp"]})
    status, opened = _sign_in(port, device, "tickr-web")
    assert opened["missing"] == ["totp"]
    status, started = _call(port, "/setup/totp/enroll", {"setup": opened["setup"]})
    assert status == 200, started
    assert _call(port, "/totp/enroll/confirm", {
        "enrollment": started["enrollment"],
        "code": _code(_secret(started), cfg, datetime.now(UTC))}) == (200, {"status": "ok"})
    status, answer = _sign_in(port, device, "tickr-web")
    assert status == 200 and "site_grant" in answer and "setup" not in answer
    # the setup is over; an app has nothing to open until the account has a bot
    assert _sign_in(port, device, "tickr-ios") == (403, {"error": server.NO_BOT})
    _acknowledged(store)
    now = datetime.now(UTC)
    opened = _begun(f, store, now)
    _password(f, opened, now)
    _totp(f, cfg, opened, now)
    assert "grant" in _sign_in(port, owner, "tickr-web")[1]


def test_a_guessed_setup_token_is_refused_and_counted(serving, cfg):
    port = serving[0]()
    body = {"setup": "A" * 43}
    assert _call(port, "/setup/totp/enroll", body) == (401, {"error": "setup_refused"})
    for _ in range(cfg.limits.failures_per_address - 1):
        _call(port, "/setup/password", {**body, "password": GOOD})
    assert _call(port, "/setup/totp/enroll", body)[0] == 429
