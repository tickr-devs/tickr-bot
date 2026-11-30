"""Password sign-in with a TOTP second step, and factor changes behind a fresh passkey proof."""

from __future__ import annotations

import base64
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from authenticator import OWNER

from tickr.auth import flows, passkey, secretbox, totp
from tickr.auth.password import BreachUnknown, Passwords
from tickr.auth.store import SCHEMA, SCHEMA_VERSION, Refusal, Store

GOOD = "correct horse battery staple"


@pytest.fixture
def factors(cfg, setup, monkeypatch):
    store, device = setup
    rules = replace(cfg.password, time_cost=1, memory_kib=8)  # fast hashes in tests
    passwords = Passwords(rules, 1)
    monkeypatch.setattr(passwords, "breached", lambda value: value == "breached password!!")
    box = secretbox.parse("1:" + base64.b64encode(b"k" * secretbox.KEY_BYTES).decode(), "KEY")
    return flows.Factors(cfg, store, passwords, box), store, device


def _claims(token):
    import base64
    import json
    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def _proof(store, cfg, device, purpose=passkey.PROOF_PASSWORD):
    challenge = passkey.challenge(store, cfg.passkey, purpose=purpose)["challenge"]
    return device.assertion(challenge)


def _enrolled(factors_, cfg, device, now):
    f, store, _ = factors_
    f.set_password(_proof(store, cfg, device), GOOD, now=now)
    started = f.totp_enroll_start(_proof(store, cfg, device, passkey.PROOF_TOTP), now=now)
    secret = base64.b32decode(started["secret"] + "=" * (-len(started["secret"]) % 8))
    step = int(now.timestamp() // cfg.totp.step_seconds)
    f.totp_enroll_confirm(started["enrollment"], totp.code(secret, step, cfg.totp.digits),
                          now=now)
    return secret


def _acknowledged(store):
    with store.ceremony() as work:
        for event in work.undelivered():
            work.delivered(event[0], datetime.now(UTC))


def _code(secret, cfg, at):
    return totp.code(secret, int(at.timestamp() // cfg.totp.step_seconds), cfg.totp.digits)


def test_password_then_totp_signs_in_once_per_code(factors, cfg):
    f, store, device = factors
    now = datetime.now(UTC)
    secret = _enrolled(factors, cfg, device, now)
    later = now + timedelta(seconds=cfg.totp.step_seconds)
    pending = f.password_sign_in("Owner@Example.invalid", GOOD, now=later)
    assert f.totp_sign_in(pending, _code(secret, cfg, later), now=later).account.id == OWNER
    again = f.password_sign_in("owner@example.invalid", GOOD, now=later)
    with pytest.raises(Refusal, match="code refused"):  # the same step never works twice
        f.totp_sign_in(again, _code(secret, cfg, later), now=later)


def test_unknown_address_and_wrong_password_answer_alike(factors, cfg):
    f, store, device = factors
    _enrolled(factors, cfg, device, datetime.now(UTC))
    for email, password in (("nobody@example.invalid", GOOD), ("owner@example.invalid", "x")):
        with pytest.raises(Refusal) as refused:
            f.password_sign_in(email, password)
        assert (refused.value.code, refused.value.cause) == (flows.PASSWORD_REFUSED,
                                                             "password refused")


def test_a_password_alone_never_signs_in(factors, cfg):
    """Without TOTP enrolled the second step can never succeed."""
    f, store, device = factors
    f.set_password(_proof(store, cfg, device), GOOD)
    pending = f.password_sign_in("owner@example.invalid", GOOD)
    with pytest.raises(Refusal, match="code refused"):
        f.totp_sign_in(pending, "123456")
    assert store.read().journal_lines()[-1][3] == "no TOTP enrolled"


def test_wrong_codes_void_the_pending_sign_in(factors, cfg):
    f, store, device = factors
    now = datetime.now(UTC)
    secret = _enrolled(factors, cfg, device, now)
    later = now + timedelta(seconds=cfg.totp.step_seconds)
    pending = f.password_sign_in("owner@example.invalid", GOOD, now=later)
    for _ in range(cfg.pending.max_attempts):
        with pytest.raises(Refusal, match="code refused"):
            f.totp_sign_in(pending, "000000" if _code(secret, cfg, later) != "000000"
                           else "111111", now=later)
    with pytest.raises(Refusal, match="no pending sign-in"):
        f.totp_sign_in(pending, _code(secret, cfg, later), now=later)


def test_a_pending_sign_in_expires(factors, cfg):
    f, store, device = factors
    now = datetime.now(UTC)
    secret = _enrolled(factors, cfg, device, now)
    pending = f.password_sign_in("owner@example.invalid", GOOD, now=now)
    late = now + timedelta(seconds=cfg.pending.seconds + 1)
    with pytest.raises(Refusal, match="no pending sign-in"):
        f.totp_sign_in(pending, _code(secret, cfg, late), now=late)


def test_factor_changes_need_a_proof_challenge_not_a_sign_in_one(factors, cfg):
    f, store, device = factors
    sign_in_challenge = passkey.challenge(store, cfg.passkey)["challenge"]
    with pytest.raises(Refusal, match="challenge unknown"):
        f.set_password(device.assertion(sign_in_challenge), GOOD)
    with pytest.raises(Refusal, match="challenge unknown"):
        f.totp_enroll_start(device.assertion(sign_in_challenge))
    proof = passkey.challenge(store, cfg.passkey, purpose=passkey.PROOF_PASSWORD)["challenge"]
    with pytest.raises(Refusal, match="challenge unknown"):  # a proof never signs in
        passkey.sign_in(store, cfg.passkey, device.assertion(proof))


def test_new_passwords_are_checked(factors, cfg):
    f, store, device = factors
    with pytest.raises(Refusal) as short:
        f.set_password(_proof(store, cfg, device), "short")
    assert short.value.code == "password_length"
    with pytest.raises(Refusal) as breached:
        f.set_password(_proof(store, cfg, device), "breached password!!")
    assert breached.value.code == "password_breached"
    assert store.read().password_hash(OWNER) is None


def test_an_unreachable_breach_service_accepts_and_journals(factors, cfg, monkeypatch):
    f, store, device = factors

    def down(value):
        raise BreachUnknown("TimeoutError")

    monkeypatch.setattr(f.passwords, "breached", down)
    f.set_password(_proof(store, cfg, device), GOOD)
    assert store.read().journal_lines()[-1][1:] == ("password_set", OWNER,
                                                     "breach check unavailable (TimeoutError)")


def test_the_totp_secret_is_sealed_to_its_account(factors, cfg):
    f, store, device = factors
    _enrolled(factors, cfg, device, datetime.now(UTC))
    sealed, _ = store.read().totp(OWNER)
    assert f.box.open(sealed, OWNER, flows.TOTP_PURPOSE)
    with pytest.raises(secretbox.Unsealed):
        f.box.open(sealed, "2", flows.TOTP_PURPOSE)


def test_a_version_1_store_is_migrated(cfg):
    path = cfg.database_path
    path.parent.mkdir(parents=True)
    db = sqlite3.connect(path)
    db.executescript(SCHEMA.replace(",\n  requester TEXT NOT NULL DEFAULT ''", ""))  # as in v1
    db.execute("PRAGMA user_version = 1")
    db.close()
    store = Store(path, cfg.store.busy_timeout_seconds)
    store.open()
    assert store.read().db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert store.read().totp(OWNER) is None
    passkey.challenge(store, cfg.passkey, requester="203.0.113.7")  # the new column is there


def test_matching_step_rejects_malformed_codes(cfg):
    for given in ("12345", "1234567", "12345a", "١٢٣٤٥٦", None):
        assert totp.matching_step(b"s" * 20, given, 0.0, -1, cfg.totp) is None


def test_rfc_6238_vector(cfg):
    """RFC 6238 appendix B, SHA-1, T = 59 s: 94287082 (8 digits)."""
    assert totp.code(b"12345678901234567890", 59 // 30, 8) == "94287082"


def test_password_and_totp_through_the_service(factors, cfg, rsa_key):
    import http.client
    import json
    import threading
    from http.server import ThreadingHTTPServer

    from tickr.auth import grant, server

    f, store, device = factors
    now = datetime.now(UTC) - timedelta(seconds=cfg.totp.step_seconds)
    secret = _enrolled(factors, cfg, device, now)
    _acknowledged(store)  # the trading API took the revokes of the changes above
    svc = server.Service.build(cfg, store, grant.signer(rsa_key, cfg.grant), f)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(svc))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def post(path, body):
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
        conn.request("POST", f"/auth/v1{path}", json.dumps(body).encode(),
                     {"Host": "api.tickr.bot", "Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    try:
        assert post("/password/sign-in", {"email": "owner@example.invalid",
                                          "password": "wrong", "client": "tickr-mac"}) == (
            401, {"error": "password_refused"})
        status, body = post("/password/sign-in", {"email": "owner@example.invalid",
                                                  "password": GOOD, "client": "tickr-mac"})
        assert status == 200 and body["second_step"] == "totp"
        status, body = post("/totp/sign-in", {"pending": body["pending"],
                                              "code": _code(secret, cfg, datetime.now(UTC))})
        assert status == 200 and _claims(body["grant"])["client_id"] == "tickr-mac"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_the_address_budget_is_asked_before_any_hashing(factors, cfg, monkeypatch):
    f, _, _ = factors
    asked = []
    monkeypatch.setattr(f.passwords, "verify", lambda *a: pytest.fail("hashed"))
    for email in ("Owner@Example.invalid ", "nobody@example.invalid"):
        with pytest.raises(Refusal) as refused:
            f.password_sign_in(email, GOOD, address_allowed=lambda key: asked.append(key))
        assert refused.value.code == passkey.LIMITED
    assert asked[0] == flows.email_key("owner@example.invalid")


def test_one_account_holds_only_a_few_pending_sign_ins(factors, cfg):
    f, store, device = factors
    f.set_password(_proof(store, cfg, device), GOOD)
    for _ in range(cfg.pending.max_per_account):
        f.password_sign_in("owner@example.invalid", GOOD)
    with pytest.raises(Refusal) as refused:
        f.password_sign_in("owner@example.invalid", GOOD)
    assert refused.value.code == passkey.LIMITED


def test_a_rotated_data_key_still_opens_old_values_and_seals_with_the_newest():
    old = secretbox.parse("1:" + base64.b64encode(b"a" * 32).decode(), "KEY")
    sealed = old.seal(b"secret", OWNER, "totp")
    both = secretbox.parse("1:" + base64.b64encode(b"a" * 32).decode() + ",2:"
                           + base64.b64encode(b"b" * 32).decode(), "KEY")
    assert both.open(sealed, OWNER, "totp") == b"secret"
    assert not both.sealed_with_newest(sealed)
    assert both.sealed_with_newest(both.seal(b"secret", OWNER, "totp"))
    forged = bytes([2]) + sealed[1:]  # claiming another version does not open
    with pytest.raises(secretbox.Unsealed):
        both.open(forged, OWNER, "totp")
    for bad in ("x", "0:" + base64.b64encode(b"a" * 32).decode(), "1:" + "YQ=="):
        with pytest.raises(secretbox.DataKeyError):
            secretbox.parse(bad, "KEY")


def test_the_breach_check_refuses_redirects_and_long_answers(cfg, monkeypatch):
    import io

    from tickr.auth import password as module

    passwords = Passwords(replace(cfg.password, time_cost=1, memory_kib=8), 1)

    class Long(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(module._NO_REDIRECTS, "open",
                        lambda *a, **k: Long(b"0" * (cfg.password.breach_max_bytes + 1)))
    with pytest.raises(BreachUnknown, match="ResponseTooLarge"):
        passwords.breached("whatever password")
    handler = module._RefuseRedirects()
    with pytest.raises(module.urllib.error.URLError):
        handler.redirect_request(None, None, 302, "Found", {}, "http://evil.example/")


def test_a_disabled_account_cannot_finish_a_totp_sign_in(factors, cfg):
    f, store, device = factors
    now = datetime.now(UTC)
    secret = _enrolled(factors, cfg, device, now)
    later = now + timedelta(seconds=cfg.totp.step_seconds)
    pending = f.password_sign_in("owner@example.invalid", GOOD, now=later)
    store.read().db.execute("UPDATE accounts SET active = 0")
    with pytest.raises(Refusal, match="account may not sign in"):
        f.totp_sign_in(pending, _code(secret, cfg, later), now=later)


def test_wrong_passwords_never_block_the_owners_passkey(factors, cfg, rsa_key):
    import http.client
    import json
    import threading
    from http.server import ThreadingHTTPServer

    from tickr.auth import grant, server

    f, store, device = factors
    _acknowledged(store)  # the trading API took the revokes of the changes above
    svc = server.Service.build(cfg, store, grant.signer(rsa_key, cfg.grant), f)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(svc))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def post(path, body, forwarded):
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
        conn.request("POST", f"/auth/v1{path}", json.dumps(body).encode(),
                     {"Host": "api.tickr.bot", "Content-Type": "application/json",
                      "X-Forwarded-For": forwarded})
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    try:
        for n in range(cfg.limits.failures_per_account + 1):  # from many addresses
            post("/password/sign-in", {"email": "owner@example.invalid", "password": "x",
                                       "client": "tickr-ios"}, f"198.51.100.{n}")
        assert post("/password/sign-in", {"email": "owner@example.invalid", "password": "x",
                                          "client": "tickr-ios"},
                    "198.51.100.250") == (429, {"error": "rate_limited"})
        _, body = post("/passkey/challenge", {"client": "tickr-ios"}, "203.0.113.9")
        status, _ = post("/passkey/sign-in", {"credential": device.assertion(body["challenge"])},
                         "203.0.113.9")
        assert status == 200
    finally:
        httpd.shutdown()
        httpd.server_close()

def test_a_new_passkey_is_registered_behind_a_proof_and_then_signs_in(factors, cfg):
    from authenticator import Authenticator

    f, store, device = factors
    started = flows.register_start(f, _proof(store, cfg, device, passkey.PROOF_REGISTER))
    options = started["options"]
    assert options["authenticatorSelection"]["userVerification"] == "required"
    assert [c["id"] for c in options["excludeCredentials"]] == [passkey.b64url(b"credential-one")]
    second = Authenticator(credential_id=b"credential-two",
                           handle=base64.urlsafe_b64decode(options["user"]["id"] + "=="))
    flows.register_finish(f, started["registration"], second.registration(options["challenge"]))
    challenge = passkey.challenge(store, cfg.passkey)["challenge"]
    assert passkey.sign_in(store, cfg.passkey, second.assertion(challenge)).account.id == OWNER
    with pytest.raises(Refusal, match="no pending registration"):  # one attempt each
        flows.register_finish(f, started["registration"], second.registration(
            options["challenge"]))


@pytest.mark.parametrize("change", [{"origin": "https://evil.example"},
                                    {"flags": 0x01 | 0x08},  # no user verification
                                    {"extra": {"topOrigin": "https://evil.example"}}])
def test_a_registration_failing_a_check_is_refused(factors, cfg, change):
    from authenticator import Authenticator

    f, store, device = factors
    started = flows.register_start(f, _proof(store, cfg, device, passkey.PROOF_REGISTER))
    other = Authenticator(credential_id=b"credential-two")
    with pytest.raises(Refusal, match="registration refused"):
        flows.register_finish(f, started["registration"],
                              other.registration(started["options"]["challenge"], **change))
    assert store.read().passkey(b"credential-two") is None


def test_registering_a_stored_credential_again_adds_nothing(factors, cfg):
    f, store, device = factors
    started = flows.register_start(f, _proof(store, cfg, device, passkey.PROOF_REGISTER))
    before = store.read().passkeys_of(OWNER)
    with pytest.raises(Refusal, match="credential exists"):
        flows.register_finish(f, started["registration"],
                              device.registration(started["options"]["challenge"]))
    assert store.read().passkeys_of(OWNER) == before


def test_a_refused_registration_cannot_be_tried_again(factors, cfg):
    from authenticator import Authenticator

    f, store, device = factors
    started = flows.register_start(f, _proof(store, cfg, device, passkey.PROOF_REGISTER))
    challenge = started["options"]["challenge"]
    other = Authenticator(credential_id=b"credential-two")
    with pytest.raises(Refusal, match="registration refused"):
        flows.register_finish(f, started["registration"],
                              other.registration(challenge, origin="https://evil.example"))
    with pytest.raises(Refusal, match="no pending registration"):
        flows.register_finish(f, started["registration"], other.registration(challenge))
    assert store.read().passkey(b"credential-two") is None


def test_removing_the_proving_passkey_ends_its_registration(factors, cfg):
    from authenticator import Authenticator

    f, store, device = factors
    started = flows.register_start(f, _proof(store, cfg, device, passkey.PROOF_REGISTER))
    with store.ceremony() as work:
        assert work.remove_passkey(b"credential-one")  # the owner's last passkey, too
    other = Authenticator(credential_id=b"credential-two")
    with pytest.raises(Refusal, match="proving passkey removed"):
        flows.register_finish(f, started["registration"],
                              other.registration(started["options"]["challenge"]))
    assert store.read().passkey(b"credential-two") is None
    with pytest.raises(Refusal, match="no pending registration"):  # the entry ended
        flows.register_finish(f, started["registration"],
                              other.registration(started["options"]["challenge"]))


def test_a_disabled_account_cannot_finish_a_registration(factors, cfg):
    from authenticator import Authenticator

    f, store, device = factors
    started = flows.register_start(f, _proof(store, cfg, device, passkey.PROOF_REGISTER))
    store.read().db.execute("UPDATE accounts SET active = 0")
    other = Authenticator(credential_id=b"credential-two")
    with pytest.raises(Refusal, match="account may not sign in"):
        flows.register_finish(f, started["registration"],
                              other.registration(started["options"]["challenge"]))
    assert store.read().passkey(b"credential-two") is None


def _other_key_box():
    return secretbox.parse("2:" + base64.b64encode(b"z" * secretbox.KEY_BYTES).decode(), "KEY")


def test_an_enrolment_sealed_with_a_dropped_key_is_refused(factors, cfg):
    f, store, device = factors
    now = datetime.now(UTC)
    f.set_password(_proof(store, cfg, device), GOOD, now=now)
    started = f.totp_enroll_start(_proof(store, cfg, device, passkey.PROOF_TOTP), now=now)
    later = flows.Factors(cfg, store, f.passwords, _other_key_box())
    with pytest.raises(Refusal) as refused:
        later.totp_enroll_confirm(started["enrollment"], "000000", now=now)
    assert refused.value.code == flows.CODE_REFUSED
    assert store.read().totp(OWNER) is None
    with pytest.raises(Refusal):  # the enrolment is gone, not left to retry
        f.totp_enroll_confirm(started["enrollment"], "000000", now=now)


def test_reseal_stops_without_writing_when_a_secret_does_not_open(factors, cfg, monkeypatch):
    from tickr.auth import __main__ as cli
    f, store, device = factors
    _enrolled(factors, cfg, device, datetime.now(UTC))
    before = store.read().totp(OWNER)
    monkeypatch.setattr(cli.config, "load", lambda path: cfg)
    monkeypatch.setenv(cfg.secrets.data_key_variable,
                       "2:" + base64.b64encode(b"z" * secretbox.KEY_BYTES).decode())
    with pytest.raises(SystemExit) as stopped:
        cli.main(["reseal"])
    assert "does not open" in str(stopped.value)
    assert store.read().totp(OWNER) == before
