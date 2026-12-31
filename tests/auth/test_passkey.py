"""tickr-auth's passkey sign-in against a software authenticator built here (P-256, ES256),
through the real HTTP service and the bot's own grant check (tickr.api.signin)."""

from __future__ import annotations

import base64
import http.client
import json
import sqlite3
import threading
from dataclasses import replace
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer

import pytest
from authenticator import BE, BS, CREDENTIAL, HANDLE, OWNER, UP, UV, Authenticator, b64
from conftest import CONFIG, ROOT

from tickr.api import signin
from tickr.auth import config, grant, passkey, server
from tickr.auth.store import Account, Refusal, Store


def _sign(store, cfg, credential):
    return passkey.sign_in(store, cfg.passkey, credential)


def test_the_shipped_config_loads_and_every_key_has_a_comment():
    from tickr.config import uncommented_keys
    text = CONFIG.read_text("utf-8")
    assert uncommented_keys(text) == []
    assert config.load(CONFIG).passkey.enabled is True  # on: the site signs in with it


def test_a_valid_assertion_signs_the_owner_in_once(cfg, setup):
    store, device = setup
    challenge = passkey.challenge(store, cfg.passkey)["challenge"]
    signed = _sign(store, cfg, device.assertion(challenge))
    assert signed.account.id == OWNER
    with pytest.raises(Refusal) as again:
        _sign(store, cfg, device.assertion(challenge))
    assert again.value.cause == "challenge unknown, used or expired"


@pytest.mark.parametrize("change, cause", [
    ({"origin": "https://evil.example"}, "assertion refused (InvalidAuthenticationResponse)"),
    ({"origin": "https://api.tickr.bot"}, "assertion refused (InvalidAuthenticationResponse)"),
    ({"rp_id": "api.tickr.bot"}, "assertion refused (InvalidAuthenticationResponse)"),
    ({"flags": UP | BE | BS}, "assertion refused (InvalidAuthenticationResponse)"),
    ({"flags": UV | BE | BS}, "assertion refused (InvalidAuthenticationResponse)"),
    ({"flags": UP | UV | BS}, "backup eligibility changed since registration"),
    ({"handle": b"someone-else"}, "userHandle does not match the credential"),
    ({"extra": {"crossOrigin": True}}, "cross-origin or embedded ceremony"),
    ({"extra": {"topOrigin": "https://evil.example"}}, "cross-origin or embedded ceremony"),
])
def test_each_failed_check_refuses_with_one_journaled_cause(cfg, setup, change, cause):
    store, device = setup
    challenge = passkey.challenge(store, cfg.passkey)["challenge"]
    with pytest.raises(Refusal) as refused:
        _sign(store, cfg, device.assertion(challenge, **change))
    assert (refused.value.code, refused.value.cause) == (passkey.REFUSED, cause)
    line = store.read().journal_lines()[-1]
    assert (line[1], line[3]) == ("passkey_refused", cause)


def test_backup_state_without_eligibility_is_refused(cfg, tmp_path):
    store = Store(cfg.database_path, cfg.store.busy_timeout_seconds)
    store.open()
    device = Authenticator()
    now = datetime.now(UTC)
    with store.ceremony() as work:
        work.add_account(Account(OWNER, "owner@example.invalid", "owner", True), now)
        work.add_passkey(device.passkey(eligible=False), now)
    challenge = passkey.challenge(store, cfg.passkey)["challenge"]
    with pytest.raises(Refusal) as refused:
        _sign(store, cfg, device.assertion(challenge, flags=UP | UV | BS))
    assert refused.value.cause == "assertion refused (InvalidBackupFlags)"


def test_a_forged_signature_and_an_unknown_challenge_are_refused(cfg, setup):
    store, device = setup
    other = Authenticator()
    challenge = passkey.challenge(store, cfg.passkey)["challenge"]
    with pytest.raises(Refusal, match="assertion refused"):
        _sign(store, cfg, other.assertion(challenge))
    with pytest.raises(Refusal, match="challenge unknown"):
        _sign(store, cfg, device.assertion(b64(b"x" * 32)))


def test_the_counter_never_goes_back(cfg, setup):
    store, device = setup
    for count, ok in ((0, True), (5, True), (5, False), (4, False), (0, False), (9, True)):
        challenge = passkey.challenge(store, cfg.passkey)["challenge"]
        if ok:
            _sign(store, cfg, device.assertion(challenge, count=count))
        else:
            with pytest.raises(Refusal, match="assertion refused"):
                _sign(store, cfg, device.assertion(challenge, count=count))
    assert store.read().passkey(CREDENTIAL).sign_count == 9


def test_an_inactive_account_or_unknown_credential_cannot_sign_in(cfg, setup):
    store, device = setup
    store.read().db.execute("UPDATE accounts SET active = 0")
    challenge = passkey.challenge(store, cfg.passkey)["challenge"]
    with pytest.raises(Refusal, match="account may not sign in"):
        _sign(store, cfg, device.assertion(challenge))
    stranger = Authenticator(credential_id=b"not-stored")
    challenge = passkey.challenge(store, cfg.passkey)["challenge"]
    with pytest.raises(Refusal, match="unknown credential"):
        _sign(store, cfg, stranger.assertion(challenge))


def test_waiting_challenges_are_bounded(cfg, setup):
    store, _ = setup
    rules = replace(cfg.passkey, max_waiting_challenges=2)
    passkey.challenge(store, rules)
    passkey.challenge(store, rules)
    with pytest.raises(Refusal) as refused:
        passkey.challenge(store, rules)
    assert refused.value.code == passkey.BUSY


def test_an_expired_challenge_is_refused(cfg, setup):
    store, device = setup
    issued = datetime.now(UTC).timestamp() - cfg.passkey.challenge_seconds - 1
    challenge = passkey.challenge(store, cfg.passkey, now=issued)["challenge"]
    with pytest.raises(Refusal, match="challenge unknown, used or expired"):
        _sign(store, cfg, device.assertion(challenge))


def test_import_checks_every_row():
    device = Authenticator()
    row = {"account_id": OWNER, "credential_id": b64(CREDENTIAL), "user_handle": b64(HANDLE),
           "public_key": b64(device.cose()), "sign_count": 0, "backup_eligible": True,
           "passwordless": True}
    assert passkey.imported(row, {OWNER}).user_handle == HANDLE
    for bad, message in (({"passwordless": False}, "passwordless"),
                         ({"account_id": "2"}, "account"),
                         ({"public_key": b64(b"junk")}, "COSE"),
                         ({"sign_count": -1}, "sign_count")):
        with pytest.raises(ValueError, match=message):
            passkey.imported({**row, **bad}, {OWNER})



def test_import_refuses_a_stored_credential_or_another_handle_and_imports_nothing(
        cfg, setup, tmp_path, monkeypatch):
    from tickr.auth import __main__ as cli
    store, device = setup
    monkeypatch.setattr(cli.config, "load", lambda path: cfg)

    def row(credential, handle):
        return {"account_id": OWNER, "credential_id": b64(credential), "user_handle": b64(handle),
                "public_key": b64(Authenticator().cose()), "sign_count": 0,
                "backup_eligible": True, "passwordless": True}

    def run(rows, name):
        export = tmp_path / name
        export.write_text(json.dumps(rows))
        return cli.main(["import-passkeys", "--file", str(export)])

    for rows, message in (([row(b"new-key", HANDLE), row(CREDENTIAL, HANDLE)],
                           "row 2: credential already in this store"),
                          ([row(b"new-key", HANDLE), row(b"new-key", HANDLE)],
                           "row 2: credential already in this store"),
                          ([row(b"new-key", HANDLE), row(b"other-key", b"other-handle")],
                           "row 2: the passkey's user handle is not its account's")):
        with pytest.raises(SystemExit, match=message):
            run(rows, f"refused-{len(message)}-{rows[1]['credential_id']}.json")
        assert [k.credential_id for k in store.read().passkeys_of(OWNER)] == [CREDENTIAL]
    assert run([row(b"new-key", HANDLE)], "good.json") == 0
    assert len(store.read().passkeys_of(OWNER)) == 2

# Through the HTTP service, ending at the bot's own grant check.

@pytest.fixture
def service(cfg, setup, rsa_key):
    store, device = setup
    signer = grant.signer(rsa_key, cfg.grant)
    svc = server.Service.build(cfg, store, signer)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(svc))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd.server_address[1], device, signer
    httpd.shutdown()
    httpd.server_close()


def _post(port: int, path: str, body: object, host: str = "api.tickr.bot"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    data = json.dumps(body).encode()
    conn.request("POST", f"/auth/v1{path}", data,
                 {"Host": host, "Content-Type": "application/json"})
    response = conn.getresponse()
    return response.status, json.loads(response.read()), response.getheader("Retry-After")


@pytest.mark.parametrize(("path", "body", "call"), [
    ("/passkey/challenge", {"client": "tickr-ios"}, "challenge"),
    ("/passkey/sign-in", {"credential": {}}, "sign_in")])
def test_a_refusal_that_knows_how_long_to_wait_says_so(service, monkeypatch, path, body, call):
    def refuse(*_, **__):
        raise Refusal(passkey.LIMITED, "budget spent", retry_after=7)
    monkeypatch.setattr(passkey, call, refuse)
    assert _post(service[0], path, body) == (429, {"error": passkey.LIMITED}, "7")


def test_the_grant_passes_the_bot_check(service, cfg):
    port, device, signer = service
    status, body, _ = _post(port, "/passkey/challenge", {"client": "tickr-ios"})
    assert status == 200 and body["rp_id"] == "tickr.bot"
    status, body, _ = _post(port, "/passkey/sign-in",
                            {"credential": device.assertion(body["challenge"])})
    assert status == 200 and body["email"] == "owner@example.invalid"
    key = signin.load_key(grant.public_pem(signer).decode())
    rules = signin.Rules(issuer=cfg.grant.issuer, audience=cfg.grant.audience,
                         scope=cfg.grant.scope, clients=frozenset(cfg.grant.clients),
                         accounts=frozenset({OWNER}), max_lifetime_seconds=60,
                         clock_skew_seconds=5)
    checked = signin.check(body["grant"], key, rules, datetime.now(UTC))
    assert (checked.account, checked.client) == (OWNER, "tickr-ios")
    header = json.loads(base64.urlsafe_b64decode(body["grant"].split(".")[0] + "=="))
    assert header["kid"] == signer.kid


def test_refusals_are_uniform_and_rate_limited(service, cfg):
    port, device, _ = service
    statuses = []
    for _ in range(cfg.limits.failures_per_address + 1):
        _, body, _ = _post(port, "/passkey/challenge", {"client": "tickr-ios"})
        statuses.append(_post(port, "/passkey/sign-in",
                              {"credential": device.assertion(body["challenge"],
                                                              origin="https://evil.example")})[:2])
    assert statuses[:-1] == [(401, {"error": "passkey_refused"})] * cfg.limits.failures_per_address
    assert statuses[-1] == (429, {"error": "rate_limited"})


def test_wrong_host_unknown_client_and_off_switch(service, cfg):
    port, device, _ = service
    assert _post(port, "/passkey/challenge", {"client": "tickr-ios"},
                 host="evil.example")[0] == 421
    # The client is named when the ceremony starts, and only there.
    assert _post(port, "/passkey/challenge", {"client": "someone"})[0] == 400
    assert _post(port, "/passkey/challenge", {})[0] == 400
    assert _post(port, "/passkey/challenge",
                 {"purpose": "password-set", "client": "tickr-ios"})[0] == 400
    assert _post(port, "/passkey/challenge", {"client": "tickr-web"})[0] == 400  # web is off
    _, body, _ = _post(port, "/passkey/challenge", {"client": "tickr-ios"})
    assert _post(port, "/passkey/sign-in", {"credential": device.assertion(body["challenge"]),
                                            "client": "tickr-mac"})[0] == 400
    assert _post(port, "/nothing", {})[0] == 404


def test_the_grant_rules_match_what_the_bot_accepts():
    """One source per value: the bot's POST /session checks these claims; a grant that
    differs would be refused there. The apps sign in here, so the bot pins this service's
    issuer and key and requires the security version it always signs."""
    import tomllib
    api = tomllib.loads((ROOT / "config" / "bot.toml").read_text("utf-8"))["api"]
    rules = config.load(CONFIG).grant
    assert rules.audience == api["remote_signin_audience"]
    assert rules.scope == api["remote_signin_scope"]
    assert set(rules.clients) == set(api["remote_signin_clients"])
    assert rules.lifetime_seconds <= api["remote_signin_max_lifetime_seconds"]
    assert rules.issuer == api["remote_signin_issuer"] == api["web_signin_issuer"]
    assert api["remote_signin_key_file"] == api["web_signin_key_file"]
    assert api["remote_signin_require_version"] is True


def test_an_unexpected_verifier_error_still_consumes_the_challenge(cfg, setup, monkeypatch):
    store, device = setup
    challenge = passkey.challenge(store, cfg.passkey)["challenge"]

    def boom(**_):
        raise TypeError("unexpected")

    monkeypatch.setattr(passkey, "verify_authentication_response", boom)
    with pytest.raises(Refusal, match=r"assertion refused \(TypeError\)"):
        _sign(store, cfg, device.assertion(challenge))
    monkeypatch.undo()
    with pytest.raises(Refusal, match="challenge unknown, used or expired"):
        _sign(store, cfg, device.assertion(challenge))


def test_one_address_holds_only_a_few_waiting_challenges(cfg, setup):
    store, _ = setup
    for _ in range(cfg.passkey.max_waiting_per_address):
        passkey.challenge(store, cfg.passkey, requester="203.0.113.7")
    with pytest.raises(Refusal) as refused:
        passkey.challenge(store, cfg.passkey, requester="203.0.113.7")
    assert refused.value.code == passkey.LIMITED
    passkey.challenge(store, cfg.passkey, requester="198.51.100.1")  # others are not affected


def test_a_wrong_user_handle_is_not_charged_to_the_account(cfg, setup):
    store, device = setup
    challenge = passkey.challenge(store, cfg.passkey)["challenge"]
    with pytest.raises(Refusal) as refused:
        _sign(store, cfg, device.assertion(challenge, handle=b"guess"))
    assert refused.value.account_id is None
    assert store.read().journal_lines()[-1][2] == OWNER  # still journaled under the account


def test_an_unexpected_error_answers_503_without_its_text(service, monkeypatch, capsys):
    port, _, _ = service

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked /secret/path")

    monkeypatch.setattr(passkey, "challenge", locked)
    assert _post(port, "/passkey/challenge", {"client": "tickr-ios"})[:2] == \
        (503, {"error": "busy"})
    assert "secret" not in capsys.readouterr().err


@pytest.mark.parametrize("size", [15, 256])
def test_challenge_bytes_outside_16_to_255_is_refused(tmp_path, size):
    import tomllib

    from tickr.auth import config as auth_config

    raw = tomllib.loads(CONFIG.read_text("utf-8"))
    raw["passkey"]["challenge_bytes"] = size
    with pytest.raises(auth_config.ConfigError, match="challenge_bytes"):
        auth_config.parse(raw, tmp_path)


def test_the_revoke_url_reaches_the_bots_revoke_listener():
    """One source per value: tickr-auth posts revoke events to the bot's [api] host on its own
    revoke_port, never to another of the bot's ports, and both sides are switched on together
    (deliveries to a closed port would block every grant)."""
    import tomllib
    from urllib.parse import urlsplit
    api = tomllib.loads((ROOT / "config" / "bot.toml").read_text("utf-8"))["api"]
    rules = config.load(CONFIG).revoke
    url = urlsplit(rules.url)
    assert url.scheme == "http" and url.hostname == api["host"]
    assert url.port not in (api["port"], api["remote_port"], api["demo_port"])
    assert rules.enabled == (api["revoke_port"] != 0)
    if api["revoke_port"]:
        assert url.port == api["revoke_port"]
