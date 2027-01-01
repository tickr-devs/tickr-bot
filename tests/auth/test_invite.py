"""Invites (tickr.auth.invite): the owner invites an email, the link's token adds the account's
first passkey once, and nothing here signs a grant."""

from __future__ import annotations

import base64
import hashlib
import threading
import tomllib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import ThreadingHTTPServer

import pytest
from authenticator import Authenticator
from conftest import CONFIG
from test_factors import GOOD, _code, _proof
from test_factors import factors as factors  # noqa: F401  (the fixture, used by name)
from test_live_proof import _call, _parts

from tickr.auth import accountsetup, config, flows, grant, invite, passkey, server
from tickr.auth.store import INVITE, Account, Refusal

EMAIL = "Member@example.invalid"


def _invited(f, store, cfg, owner, email=EMAIL, now=None):
    return invite.create(f, _proof(store, cfg, owner, passkey.PROOF_INVITE), email, now=now)


def _device(options, credential=b"member-credential"):
    handle = base64.urlsafe_b64decode(options["user"]["id"] + "==")
    return Authenticator(credential_id=credential, handle=handle)


def test_an_invite_makes_a_member_in_setup_and_adds_one_passkey(factors, cfg):
    f, store, owner = factors
    made = _invited(f, store, cfg, owner)
    account = store.read().account(made["account"])
    assert (account.email, account.role, account.active, account.setup_required) == \
        (EMAIL, "member", True, True)
    assert made["expires_in"] == cfg.invite.invite_seconds
    rows = store.read().db.execute("SELECT digest, data FROM pending").fetchall()
    assert len(rows) == 1 and made["invite"] not in str(rows)  # its digest only
    started = invite.register_start(f, made["invite"])
    options = started["options"]
    assert started["email"] == options["user"]["name"] == EMAIL
    assert options["authenticatorSelection"]["userVerification"] == "required"
    device = _device(options)
    invite.register_finish(f, started["registration"], device.registration(options["challenge"]))
    assert [k.credential_id for k in store.read().passkeys_of(account.id)] == \
        [b"member-credential"]
    assert store.read().account(account.id).setup_required  # a password and TOTP are missing
    with pytest.raises(Refusal) as spent:
        invite.register_start(f, made["invite"])
    assert spent.value.code == invite.INVITE_REFUSED


def test_two_registrations_of_one_invite_give_one_passkey(factors, cfg):
    f, store, owner = factors
    made = _invited(f, store, cfg, owner)
    first, second = (invite.register_start(f, made["invite"]) for _ in range(2))
    invite.register_finish(f, first["registration"], _device(first["options"]).registration(
        first["options"]["challenge"]))
    with pytest.raises(Refusal):
        invite.register_finish(f, second["registration"], _device(
            second["options"], b"other").registration(second["options"]["challenge"]))
    assert len(store.read().passkeys_of(made["account"])) == 1


def test_a_failed_registration_leaves_the_invite_usable(factors, cfg):
    f, store, owner = factors
    made = _invited(f, store, cfg, owner)
    started = invite.register_start(f, made["invite"])
    challenge = started["options"]["challenge"]
    device = _device(started["options"])
    with pytest.raises(Refusal, match="registration refused"):
        invite.register_finish(f, started["registration"],
                               device.registration(challenge, origin="https://evil.example"))
    with pytest.raises(Refusal, match="no pending invite registration"):
        invite.register_finish(f, started["registration"], device.registration(challenge))
    again = invite.register_start(f, made["invite"])
    invite.register_finish(f, again["registration"],
                           device.registration(again["options"]["challenge"]))


@pytest.mark.parametrize("change", ["expired", "version", "disabled", "set_up"])
def test_an_ended_invite_opens_and_finishes_nothing(factors, cfg, change):
    f, store, owner = factors
    now = datetime.now(UTC)
    made = _invited(f, store, cfg, owner, now=now)
    late = now + timedelta(seconds=cfg.invite.invite_seconds - 1)
    started = invite.register_start(f, made["invite"], now=late)
    then = late
    if change == "expired":
        then = now + timedelta(seconds=cfg.invite.invite_seconds)
    with store.ceremony() as work:
        if change == "version":
            work.advance(made["account"], "sign_out_everywhere", now)
        elif change == "disabled":
            work.disable_account(made["account"])
        elif change == "set_up":
            work.db.execute("UPDATE accounts SET setup_required = 0 WHERE id = ?",
                            (made["account"],))
    with pytest.raises(Refusal):
        invite.register_finish(f, started["registration"], _device(
            started["options"]).registration(started["options"]["challenge"]), now=then)
    with pytest.raises(Refusal) as refused:
        invite.register_start(f, made["invite"], now=then)
    assert refused.value.code == invite.INVITE_REFUSED
    assert store.read().passkeys_of(made["account"]) == []


@pytest.mark.parametrize("token", [None, 7, "", "x", "A" * 43])
def test_an_unknown_token_is_refused(factors, cfg, token):
    with pytest.raises(Refusal) as refused:
        invite.register_start(factors[0], token)
    assert refused.value.code == invite.INVITE_REFUSED


def test_only_the_owner_invites_and_only_with_that_proof(factors, cfg):
    f, store, owner = factors
    admin = Authenticator(credential_id=b"admin", handle=b"admin-handle")
    with store.ceremony() as work:
        work.add_account(Account("2", "admin@example.invalid", "admin", True), datetime.now(UTC))
        work.add_passkey(admin.passkey("2"), datetime.now(UTC))
    with pytest.raises(Refusal, match="not the owner"):
        _invited(f, store, cfg, admin)
    with pytest.raises(Refusal, match="challenge unknown"):
        invite.create(f, _proof(store, cfg, owner, passkey.PROOF_PASSWORD), EMAIL)
    with pytest.raises(Refusal, match="challenge unknown"):  # and it sets no password
        f.set_password(_proof(store, cfg, owner, passkey.PROOF_INVITE), "a long enough password")
    assert store.read().account_by_email(EMAIL) is None


def test_an_address_with_an_account_is_not_invited_again(factors, cfg):
    f, store, owner = factors
    _invited(f, store, cfg, owner)
    for email in (EMAIL.lower(), "OWNER@example.invalid"):
        with pytest.raises(Refusal) as refused:
            _invited(f, store, cfg, owner, email)
        assert refused.value.code == invite.ACCOUNT_EXISTS
    assert store.read().db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 2


@pytest.mark.parametrize("email", [None, 7, "", "a@b", "a b@example.com", "a@example.com,b@c.de",
                                   "A <a@example.com>", "a@example.com\nBcc: b@c.de",
                                   "a" * 65 + "@example.com", "a@" + "b" * 250 + ".com"])
def test_only_one_plain_address_is_invited(factors, cfg, email):
    f, store, owner = factors
    with pytest.raises(Refusal) as refused:
        _invited(f, store, cfg, owner, email)
    assert refused.value.code == invite.EMAIL_INVALID


def test_waiting_invites_hold_back_no_ceremony(factors, cfg):
    f, store, owner = factors
    small = replace(cfg, pending=replace(cfg.pending, max_waiting=1, max_per_account=1))
    f = flows.Factors(small, store, f.passwords, f.box)
    for number in range(3):
        made = _invited(f, store, cfg, owner, f"person{number}@example.invalid")
    assert store.read().db.execute("SELECT COUNT(*) FROM pending WHERE kind = ?",
                                   (INVITE,)).fetchone()[0] == 3
    invite.register_start(f, made["invite"])  # its own registration takes the one place
    with pytest.raises(Refusal, match="this account holds"):
        invite.register_start(f, made["invite"])


# over HTTP

@pytest.fixture
def serving(factors, cfg, rsa_key):
    f, store, owner = factors
    started = []

    def start(enabled=True):
        on = replace(cfg, grant=replace(cfg.grant, web_enabled=True),
                     site=replace(cfg.site, enabled=True),
                     invite=replace(cfg.invite, enabled=enabled))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(server.Service.build(
            on, store, grant.signer(rsa_key, on.grant), f)))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        started.append(httpd)
        return httpd.server_address[1]

    yield start, store, owner
    for httpd in started:
        httpd.shutdown()
        httpd.server_close()


def _owner_proof(port, owner, purpose="member-invite"):
    status, body = _call(port, "/passkey/challenge", {"purpose": purpose})
    assert status == 200, body
    return owner.assertion(body["challenge"])


def test_the_site_invites_and_registers_the_first_passkey(factors, serving):
    start, store, owner = serving
    port = start()
    status, made = _call(port, "/invite/create", {"proof": _owner_proof(port, owner),
                                                  "email": EMAIL})
    assert status == 200, made
    _is_receipt(made, "invite", factors[0].cfg, made["account"])
    status, started = _call(port, "/invite/register/start", {"invite": made["invite"]})
    assert status == 200, started
    device = _device(started["options"])
    status, opened = _call(port, "/invite/register/finish", {
        "registration": started["registration"],
        "credential": device.registration(started["options"]["challenge"])},
        agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)")
    assert status == 200 and opened["missing"] == ["password", "totp"], opened
    assert [row[1] for row in store.read().passkey_list(made["account"])] == ["macOS"]
    assert _call(port, "/invite/register/start", {"invite": made["invite"]}) == \
        (401, {"error": "invite_refused"})
    assert _call(port, "/invite/create", {"proof": _owner_proof(port, owner),
                                          "email": EMAIL}) == (409, {"error": "account_exists"})


def test_every_invite_route_is_off_with_the_switch(serving):
    start, _, _ = serving
    port = start(enabled=False)
    for path in ("/invite/create", "/invite/register/start", "/invite/register/finish",
                 "/setup/password", "/setup/totp/enroll", "/invite/again", "/member/remove",
                 "/member/removal"):
        assert _call(port, path, {}) == (404, {"error": "not_found"})
    for purpose in ("member-invite", "member-invite-again", "member-remove"):
        assert _call(port, "/passkey/challenge", {"purpose": purpose})[0] == 404


def test_guessed_invites_spend_the_address_budget(serving, cfg):
    port = serving[0]()
    answers = [_call(port, "/invite/register/start", {"invite": "A" * 43})[0]
               for _ in range(cfg.limits.failures_per_address + 1)]
    assert answers == [401] * cfg.limits.failures_per_address + [429]


INVITE_NEEDS = (("passkey", "enabled"), ("password", "enabled"), ("totp", "enabled"),
                ("grant", "web_enabled"))


@pytest.mark.parametrize("missing", INVITE_NEEDS)
def test_invites_need_every_factor_and_the_site(tmp_path, missing):
    raw = tomllib.loads(CONFIG.read_text("utf-8"))
    raw["invite"]["enabled"] = True
    for section, key in INVITE_NEEDS:
        raw[section][key] = True
    # These need some of it too: off, so that the invite check is the one that answers.
    for section in ("live", "broker", "places", "site", "reset", "self_recovery"):
        raw[section]["enabled"] = False
    assert config.parse(raw, tmp_path).invite.enabled
    raw[missing[0]][missing[1]] = False
    with pytest.raises(config.ConfigError, match=r"\[invite\] enabled"):
        config.parse(raw, tmp_path)


# invite again and remove

def _set_up(factors, cfg, now):
    """A member with every factor: (account id, device, TOTP secret)."""
    from test_accountsetup import _joined, _password, _secret
    f, _, _ = factors
    account, device, opened = _joined(factors, cfg, now)
    _password(f, opened, now)
    started = accountsetup.totp_start(f, opened["setup"], now=now)
    secret = _secret(started)
    f.totp_enroll_confirm(started["enrollment"], _code(secret, cfg, now), now=now)
    return account, device, secret


def _again(f, store, cfg, owner, email=EMAIL):
    return invite.again(f, _proof(store, cfg, owner, passkey.PROOF_INVITE_AGAIN), email)


def _remove(f, store, cfg, owner, email=EMAIL):
    invite.remove(f, _proof(store, cfg, owner, passkey.PROOF_REMOVE), email)


def _signs_in(store, cfg, device):
    challenge = passkey.challenge(store, cfg.passkey)["challenge"]
    return passkey.sign_in(store, cfg.passkey, device.assertion(challenge)).account


def test_inviting_again_retires_every_factor_and_starts_over(factors, cfg):
    f, store, owner = factors
    account, device, _ = _set_up(factors, cfg, datetime.now(UTC))
    handle = store.read().user_handle(account)
    made = _again(f, store, cfg, owner, EMAIL.upper())
    assert (made["account"], made["email"]) == (account, EMAIL)
    held = store.read().account(account)
    assert held.setup_required and held.security_version == 1
    assert store.read().password_hash(account) is None and store.read().totp(account) is None
    with pytest.raises(Refusal, match="unknown credential"):
        _signs_in(store, cfg, device)
    started = invite.register_start(f, made["invite"])
    fresh = _device(started["options"], b"second-credential")
    assert fresh.handle == handle
    opened = invite.register_finish(f, started["registration"], fresh.registration(
        started["options"]["challenge"]))
    assert opened["missing"] == ["password", "totp"]
    assert _signs_in(store, cfg, fresh).id == account


def test_inviting_again_ends_the_older_link_and_setup(factors, cfg):
    f, store, owner = factors
    first = _invited(f, store, cfg, owner)
    started = invite.register_start(f, first["invite"])
    second = _again(f, store, cfg, owner)
    with pytest.raises(Refusal, match="no open invite"):
        invite.register_start(f, first["invite"])
    with pytest.raises(Refusal, match="no pending invite registration"):
        invite.register_finish(f, started["registration"], _device(
            started["options"]).registration(started["options"]["challenge"]))
    invite.register_start(f, second["invite"])


def test_a_removed_member_gets_in_no_way_until_invited_again(factors, cfg):
    f, store, owner = factors
    now = datetime.now(UTC)
    account, device, secret = _set_up(factors, cfg, now)
    later = now + timedelta(seconds=cfg.totp.step_seconds)
    pending = f.password_sign_in(EMAIL, GOOD, now=later)
    _remove(f, store, cfg, owner)
    held = store.read().account(account)
    assert not held.active and held.security_version == 1
    with pytest.raises(Refusal):
        f.totp_sign_in(pending, _code(secret, cfg, later), now=later)
    with pytest.raises(Refusal):
        f.password_sign_in(EMAIL, GOOD, now=later)
    with pytest.raises(Refusal, match="may not sign in"):
        _signs_in(store, cfg, device)
    invite.register_start(f, _again(f, store, cfg, owner)["invite"])
    assert store.read().account(account).active


@pytest.mark.parametrize("email", ["owner@example.invalid", "admin@example.invalid",
                                   "nobody@example.invalid", "", None, 7])
def test_only_a_member_is_invited_again_or_removed(factors, cfg, email):
    f, store, owner = factors
    with store.ceremony() as work:
        work.add_account(Account("2", "admin@example.invalid", "admin", True), datetime.now(UTC))
    before = store.read().authority()
    for change, event in ((_again, "invite_again_refused"), (_remove, "member_remove_refused")):
        with pytest.raises(Refusal) as refused:
            change(f, store, cfg, owner, email)
        assert refused.value.code == invite.NO_MEMBER
        assert _last_journal(store) == (event, "1", "no such member")
    assert store.read().authority() == before


def test_a_member_whose_bot_can_not_be_told_is_not_removed(factors, cfg):
    f, store, owner = factors
    account = _invited(f, store, cfg, owner)["account"]
    first = cfg.bots["first"]
    f.cfg = replace(cfg, bots={"first": replace(first, accounts=(*first.accounts, account),
                                          owner=account)})
    before = store.read().authority()
    with pytest.raises(Refusal) as refused:
        _remove(f, store, cfg, owner)
    assert refused.value.code == invite.HAS_BOT
    assert _last_journal(store) == ("member_remove_refused", "1", "member has a bot")
    assert store.read().authority() == before and store.read().account(account).active


def test_the_site_is_told_a_member_has_a_bot_and_nobody_is_locked_out(factors, serving, cfg):
    f, store, owner = factors
    port = serving[0]()
    account = _invited(f, store, cfg, owner)["account"]
    first = cfg.bots["first"]
    f.cfg = replace(cfg, bots={"first": replace(first, accounts=(*first.accounts, account),
                                          owner=account)})
    limits = cfg.limits
    for _ in range(max(limits.failures_per_address, limits.failures_per_account) + 1):
        assert _call(port, "/member/remove", {
            "proof": _owner_proof(port, owner, "member-remove"), "email": EMAIL}) == \
            (409, {"error": "has_bot"})
    assert store.read().account(account).active


def _last_journal(store):
    return tuple(store.read().db.execute(
        "SELECT event, account_id, cause FROM journal ORDER BY id DESC LIMIT 1").fetchone())


def test_each_owner_proof_serves_its_own_change_only(factors, cfg):
    f, store, owner = factors
    account, device, _ = _set_up(factors, cfg, datetime.now(UTC))
    proofs = {invite.create: passkey.PROOF_INVITE, invite.again: passkey.PROOF_INVITE_AGAIN,
              invite.remove: passkey.PROOF_REMOVE}
    events = {invite.create: "invite_refused", invite.again: "invite_again_refused",
              invite.remove: "member_remove_refused"}
    for change, right in proofs.items():
        for wrong in set(proofs.values()) - {right}:
            with pytest.raises(Refusal, match="challenge unknown"):
                change(f, _proof(store, cfg, owner, wrong), EMAIL)
        with pytest.raises(Refusal, match="not the owner"):  # a member's own proof
            change(f, _proof(store, cfg, device, right), EMAIL)
        assert _last_journal(store) == (events[change], account, "not the owner")
    assert store.read().account(account).security_version == 0


def _is_receipt(answer, change, cfg, account):
    header, claims = _parts(answer["receipt"])
    assert header["typ"] == grant.MEMBER_RECEIPT_TYPE and header["alg"] == "RS256"
    issued, jti = claims.pop("iat"), claims.pop("jti")
    assert claims.pop("exp") - issued == cfg.site.grant_lifetime_seconds <= 60
    assert 0 < len(jti) <= 128
    expected = {"iss": cfg.grant.issuer, "aud": cfg.site.grant_audience,
                "sub": account, "email": EMAIL, "by": "owner@example.invalid",
                "change": change, "token_use": grant.MEMBER_RECEIPT_USE}
    if "invite" in answer:
        expected["invite_sha256"] = hashlib.sha256(answer["invite"].encode()).hexdigest()
    assert claims == expected


def test_the_site_invites_again_and_removes(factors, serving):
    f, store, owner = factors
    port = serving[0]()
    _invited(f, store, f.cfg, owner)
    status, made = _call(port, "/invite/again", {
        "proof": _owner_proof(port, owner, "member-invite-again"), "email": EMAIL})
    assert status == 200 and made["email"] == EMAIL
    assert set(made) == {"account", "email", "invite", "expires_in", "receipt"}
    remove = "member-remove"
    status, gone = _call(port, "/member/remove", {"proof": _owner_proof(port, owner, remove),
                                                  "email": EMAIL.upper()})
    assert status == 200 and set(gone) == {"status", "receipt"}
    _is_receipt(made, "invite-again", f.cfg, made["account"])
    _is_receipt(gone, "remove", f.cfg, made["account"])
    # A lost answer: the same removal again answers a receipt of its own.
    status, repeated = _call(port, "/member/remove", {
        "proof": _owner_proof(port, owner, remove), "email": EMAIL})
    assert status == 200
    _is_receipt(repeated, "remove", f.cfg, made["account"])
    assert _parts(repeated["receipt"])[1]["jti"] != _parts(gone["receipt"])[1]["jti"]
    assert _call(port, "/invite/register/start", {"invite": made["invite"]})[0] == 401
    assert _call(port, "/member/remove", {"proof": _owner_proof(port, owner, remove),
                                          "email": "owner@example.invalid"}) == \
        (404, {"error": "no_such_member"})
