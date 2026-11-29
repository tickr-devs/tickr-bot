"""tickr-auth's passkey sign-in against a software authenticator built here (P-256, ES256),
through the real HTTP service and the bot's own grant check (tickr.api.signin)."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import threading
from dataclasses import replace
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from tickr.api import signin
from tickr.auth import config, grant, passkey, server
from tickr.auth.store import Account, Passkey, Refusal, Store

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "config" / "auth.toml"
UP, UV, BE, BS = 0x01, 0x04, 0x08, 0x10
ORIGIN = "https://tickr.bot"
OWNER = "1"
HANDLE = b"owner-user-handle"
CREDENTIAL = b"credential-one"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class Authenticator:
    def __init__(self, credential_id: bytes = CREDENTIAL, handle: bytes = HANDLE) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id, self.handle = credential_id, handle
        self.count = 0

    def cose(self) -> bytes:
        n = self.key.public_key().public_numbers()
        return cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"),
                            -3: n.y.to_bytes(32, "big")})

    def passkey(self, account: str = OWNER, eligible: bool = True) -> Passkey:
        return Passkey(self.credential_id, account, self.handle, self.cose(), 0, eligible)

    def assertion(self, challenge: str, *, origin: str = ORIGIN, rp_id: str = "tickr.bot",
                  flags: int = UP | UV | BE | BS, count: int | None = None,
                  handle: bytes | None = None, extra: dict | None = None) -> dict:
        client = {"type": "webauthn.get", "challenge": challenge, "origin": origin, **(extra or {})}
        client_json = json.dumps(client).encode()
        counter = self.count if count is None else count
        auth = hashlib.sha256(rp_id.encode()).digest() + bytes([flags]) + counter.to_bytes(4, "big")
        signature = self.key.sign(auth + hashlib.sha256(client_json).digest(),
                                  ec.ECDSA(hashes.SHA256()))
        return {"id": b64(self.credential_id), "rawId": b64(self.credential_id),
                "type": "public-key",
                "response": {"clientDataJSON": b64(client_json), "authenticatorData": b64(auth),
                             "signature": b64(signature),
                             "userHandle": b64(self.handle if handle is None else handle)}}


@pytest.fixture(scope="module")
def rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=3072)


@pytest.fixture
def cfg(tmp_path: Path):
    loaded = config.load(CONFIG, root=tmp_path)
    return replace(loaded, passkey=replace(loaded.passkey, enabled=True))


@pytest.fixture
def setup(cfg):
    store = Store(cfg.database_path, cfg.store.busy_timeout_seconds)
    store.open()
    device = Authenticator()
    now = datetime.now(UTC)
    with store.ceremony() as work:
        work.add_account(Account(OWNER, "owner@example.invalid", "owner", True), now)
        work.add_passkey(device.passkey(), now)
    return store, device


def _sign(store, cfg, credential):
    return passkey.sign_in(store, cfg.passkey, credential)


def test_the_shipped_config_loads_and_every_key_has_a_comment():
    from tickr.config import uncommented_keys
    text = CONFIG.read_text("utf-8")
    assert uncommented_keys(text) == []
    assert config.load(CONFIG).passkey.enabled is False  # off until the native checks pass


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
    assert store.read().journal_lines()[-1][1:] == ("passkey_refused", refused.value.account_id,
                                                     cause)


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


def test_the_grant_passes_the_bot_check(service, cfg):
    port, device, signer = service
    status, body, _ = _post(port, "/passkey/challenge", {})
    assert status == 200 and body["rp_id"] == "tickr.bot"
    status, body, _ = _post(port, "/passkey/sign-in",
                            {"credential": device.assertion(body["challenge"]),
                             "client": "tickr-ios"})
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
        _, body, _ = _post(port, "/passkey/challenge", {})
        statuses.append(_post(port, "/passkey/sign-in",
                              {"credential": device.assertion(body["challenge"],
                                                              origin="https://evil.example"),
                               "client": "tickr-ios"})[:2])
    assert statuses[:-1] == [(401, {"error": "passkey_refused"})] * cfg.limits.failures_per_address
    assert statuses[-1] == (429, {"error": "rate_limited"})


def test_wrong_host_unknown_client_and_off_switch(service, cfg):
    port, device, _ = service
    assert _post(port, "/passkey/challenge", {}, host="evil.example")[0] == 421
    _, body, _ = _post(port, "/passkey/challenge", {})
    assert _post(port, "/passkey/sign-in", {"credential": device.assertion(body["challenge"]),
                                            "client": "someone"})[0] == 400
    assert _post(port, "/nothing", {})[0] == 404


def test_the_grant_rules_match_what_the_bot_accepts():
    """One source per value: the bot's POST /session checks these claims; a grant that
    differs would be refused there. (`issuer` moves at the cutover, when the bot's
    remote_signin_issuer and key file switch from tickr.bot to this service.)"""
    import tomllib
    api = tomllib.loads((ROOT / "config" / "bot.toml").read_text("utf-8"))["api"]
    rules = config.load(CONFIG).grant
    assert rules.audience == api["remote_signin_audience"]
    assert rules.scope == api["remote_signin_scope"]
    assert set(rules.clients) == set(api["remote_signin_clients"])
    assert rules.lifetime_seconds <= api["remote_signin_max_lifetime_seconds"]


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
