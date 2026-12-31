"""Security versions, the revoke outbox and its sender (store.advance, flows.current, revoker)."""

from __future__ import annotations

import base64
import json
import socket
import sqlite3
import threading
import tomllib
from dataclasses import replace
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from authenticator import OWNER
from conftest import CONFIG
from test_factors import GOOD, _acknowledged, _code, _enrolled, _proof
from test_factors import factors as factors  # noqa: F401 - the fixture

from tickr.auth import config, grant, passkey, revoker, server
from tickr.auth.passkey import SignedIn
from tickr.auth.store import Account, Event, Refusal

# The body tickr-auth posts and the trading API reads (tests/api/test_revocation.py reads it too).
EVENT_FIXTURE = Path(__file__).parents[1] / "fixtures" / "revoke" / "event.json"


def _version(store):
    return store.read().account(OWNER).security_version


def _claims(token):
    body = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


def test_a_password_change_raises_the_version_and_queues_one_event(factors, cfg):  # noqa: F811
    f, store, device = factors
    f.set_password(_proof(store, cfg, device), GOOD)
    assert _version(store) == 1
    (event,) = store.read().undelivered()
    assert (event.account, event.version, event.cause) == (OWNER, 1, "password_set")
    # The store's identity, and the revision of the change itself (nothing moved it since).
    assert (event.generation, event.revision) == store.read().authority()


def test_an_event_keeps_the_revision_of_its_own_change(factors, cfg):  # noqa: F811
    _, store, _ = factors
    with store.ceremony() as work:
        work.advance(OWNER, "password_set", datetime.now(UTC))
    (first,) = store.read().undelivered()
    with store.ceremony() as work:
        work.add_account(Account("2", "admin@example.invalid", "admin", True), datetime.now(UTC))
    assert store.read().authority()[1] > first.revision
    assert store.read().undelivered() == [first]  # later changes never move it
    with pytest.raises(sqlite3.IntegrityError, match="never changes"), \
            store.ceremony() as work:
        work.db.execute("UPDATE outbox SET revision = revision + 1")
    assert store.read().newest_events() == [first]


def test_the_body_is_the_format_the_trading_api_reads():
    event = Event("0123456789abcdef0123456789abcdef", OWNER, 3, "password_set",
                  "89abcdef0123456789abcdef01234567", 12)
    assert revoker.body(event) == EVENT_FIXTURE.read_bytes()


def test_no_grant_is_signed_while_a_revoke_waits(factors, cfg, rsa_key):  # noqa: F811
    f, store, device = factors
    f.set_password(_proof(store, cfg, device), GOOD)
    svc = server.Service.build(cfg, store, grant.signer(rsa_key, cfg.grant), f)
    handler = server.handler(svc)
    account = store.read().account(OWNER)
    with pytest.raises(Refusal) as refused:
        handler._grant(None, SignedIn(account, b"", "tickr-ios"))  # noqa: SLF001 - the one signing path
    assert refused.value.code == server.REVOCATION_PENDING
    _acknowledged(store)
    answer = handler._grant(None, SignedIn(account, b"", "tickr-ios"))  # noqa: SLF001
    assert _claims(answer.body["grant"])[grant.VERSION_CLAIM] == 1


def test_a_grant_for_an_older_version_is_refused(factors, cfg, rsa_key):  # noqa: F811
    f, store, _ = factors
    svc = server.Service.build(cfg, store, grant.signer(rsa_key, cfg.grant), f)
    stale = store.read().account(OWNER)
    with store.ceremony() as work:
        work.advance(OWNER, "sign_out_everywhere", datetime.now(UTC))
    _acknowledged(store)
    with pytest.raises(Refusal) as refused:
        server.handler(svc)._grant(None, SignedIn(stale, b"", "tickr-ios"))  # noqa: SLF001
    assert refused.value.code == passkey.REFUSED


def test_a_change_ends_every_ceremony_started_before_it(factors, cfg):  # noqa: F811
    f, store, device = factors
    now = datetime.now(UTC)
    secret = _enrolled(factors, cfg, device, now)
    pending = f.password_sign_in("owner@example.invalid", GOOD, now=now)
    proof = _proof(store, cfg, device, passkey.PROOF_TOTP)
    enrolment = f.totp_enroll_start(proof, now=now)["enrollment"]
    with store.ceremony() as work:
        work.advance(OWNER, "sign_out_everywhere", now)
    with pytest.raises(Refusal):
        f.totp_sign_in(pending, _code(secret, cfg, now), now=now)
    with pytest.raises(Refusal):
        f.totp_enroll_confirm(enrolment, _code(secret, cfg, now), now=now)


def test_a_proof_made_before_a_change_does_not_carry_past_it(factors, cfg, monkeypatch):  # noqa: F811
    f, store, device = factors
    real_hash = f.passwords.hash

    def change_meanwhile(value):  # the hash is computed outside the transaction
        with store.ceremony() as work:
            work.advance(OWNER, "sign_out_everywhere", datetime.now(UTC))
        return real_hash(value)

    monkeypatch.setattr(f.passwords, "hash", change_meanwhile)
    with pytest.raises(Refusal, match="account changed since the proof"):
        f.set_password(_proof(store, cfg, device), GOOD)
    assert store.read().password_hash(OWNER) is None


def test_a_password_checked_across_a_change_is_refused(factors, cfg, monkeypatch):  # noqa: F811
    f, store, device = factors
    f.set_password(_proof(store, cfg, device), GOOD)
    real_verify = f.passwords.verify

    def change_meanwhile(stored, given):
        with store.ceremony() as work:
            work.advance(OWNER, "sign_out_everywhere", datetime.now(UTC))
        return real_verify(stored, given)

    monkeypatch.setattr(f.passwords, "verify", change_meanwhile)
    with pytest.raises(Refusal):
        f.password_sign_in("owner@example.invalid", GOOD)


def test_the_commands_raise_the_version(factors, cfg, monkeypatch):  # noqa: F811
    from tickr.auth import __main__ as cli
    _, store, _ = factors
    monkeypatch.setattr(cli.config, "load", lambda path: cfg)
    assert cli.main(["sign-out-everywhere", "--id", OWNER]) == 0
    assert cli.main(["remove-passkey", "--credential", passkey.b64url(b"credential-one")]) == 0
    assert cli.main(["disable-account", "--id", OWNER]) == 0
    causes = [event[3] for event in store.read().undelivered()]
    assert causes == ["sign_out_everywhere", "passkey_removed", "account_disabled"]
    account = store.read().account(OWNER)
    assert (account.security_version, account.active) == (3, False)
    assert cli.main(["sign-out-everywhere", "--id", "nobody"]) == 1


# The sender.

def test_the_sender_marks_only_acknowledged_events(factors, cfg):  # noqa: F811
    _, store, _ = factors
    with store.ceremony() as work:
        work.add_account(Account("2", "admin@example.invalid", "admin", True), datetime.now(UTC))
        work.advance(OWNER, "password_set", datetime.now(UTC))
        work.advance("2", "password_set", datetime.now(UTC))
    sent = []

    def send(rules, token, event):
        sent.append(event)
        return revoker.DELIVERED if event[1] == OWNER else "HTTP 409"

    sender = revoker.Revoker(cfg.revoke, store, "token", {OWNER, "2"}, {OWNER, "2"}, send)
    assert sender.deliver_due() is False
    assert [e[1] for e in store.read().undelivered()] == ["2"]
    assert store.read().revoke_pending("2") and not store.read().revoke_pending(OWNER)
    sent.clear()
    # From start, each account's newest event, delivered or not, until each got 204.
    assert sender.resend_newest() is False
    assert sorted(e[1] for e in sent) == [OWNER, "2"]
    sent.clear()
    assert sender.resend_newest() is False
    assert [e[1] for e in sent] == ["2"]


def test_a_failing_event_is_reported_once_per_outcome(factors, cfg, capsys):  # noqa: F811
    _, store, _ = factors
    with store.ceremony() as work:
        work.advance(OWNER, "password_set", datetime.now(UTC))
    answers = iter(["HTTP 409", "HTTP 409", "URLError", revoker.DELIVERED])
    sender = revoker.Revoker(cfg.revoke, store, "token", {OWNER}, {OWNER},
                             lambda *_: next(answers))
    for _ in range(4):
        sender.deliver_due()
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 3
    assert "HTTP 409" in lines[0] and "URLError" in lines[1] and "after failures" in lines[2]
    assert "token" not in "".join(lines)


def test_no_error_ends_the_sender(factors, cfg, monkeypatch, capsys):  # noqa: F811
    _, store, _ = factors

    def broken():
        raise RuntimeError("store gone")

    sender = revoker.Revoker(cfg.revoke, store, "token", {OWNER}, {OWNER},
                             lambda *_: revoker.DELIVERED)
    monkeypatch.setattr(store, "read", broken)
    assert sender.deliver_once() is False
    assert "RuntimeError" in capsys.readouterr().err
    monkeypatch.undo()
    assert sender.deliver_once() is True


class _Bot(BaseHTTPRequestHandler):
    seen: list = []

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Bot.seen.append((self.headers["Authorization"], body))
        self.send_response(204 if self.headers["Authorization"] == "Bearer right" else 401)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


def test_post_delivers_the_event_to_the_trading_api(cfg):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Bot)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    rules = replace(cfg.revoke, url=f"http://127.0.0.1:{httpd.server_port}/internal/revoke")
    try:
        event = Event("e" * 32, OWNER, 4, "password_set", "f" * 32, 7)
        assert revoker.post(rules, "right", event) == revoker.DELIVERED
        assert "cannot help" in revoker.post(rules, "wrong", event)
        assert _Bot.seen[0] == ("Bearer right", {"event_id": "e" * 32, "account": OWNER,
                                                  "security_version": 4,
                                                  "cause": "password_set",
                                                  "generation": "f" * 32, "revision": 7})
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert revoker.post(rules, "right", event) != revoker.DELIVERED  # nobody listening


EVENT = Event("e" * 32, OWNER, 1, "password_set", "f" * 32, 1)


class _Redirecting(BaseHTTPRequestHandler):
    followed: list = []

    def do_POST(self):  # noqa: N802
        self.send_response(302)
        self.send_header("Location", "/elsewhere")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):  # noqa: N802
        _Redirecting.followed.append(self.headers["Authorization"])
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


def test_a_redirect_is_never_followed(cfg):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Redirecting)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    rules = replace(cfg.revoke, url=f"http://127.0.0.1:{httpd.server_port}/internal/revoke")
    try:
        assert revoker.post(rules, "right", EVENT) == "URLError"
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert _Redirecting.followed == []


def test_an_answer_that_is_not_http_is_a_failed_delivery(cfg):
    listener = socket.create_server(("127.0.0.1", 0))

    def answer_garbage():
        conn, _ = listener.accept()
        with conn:
            conn.recv(65536)
            conn.sendall(b"not http at all\r\n\r\n")

    threading.Thread(target=answer_garbage, daemon=True).start()
    port = listener.getsockname()[1]
    rules = replace(cfg.revoke, url=f"http://127.0.0.1:{port}/internal/revoke")
    try:
        assert revoker.post(rules, "right", EVENT) == \
            "BadStatusLine"
    finally:
        listener.close()


def test_sign_in_cannot_be_on_without_revoke_delivery(tmp_path):
    raw = tomllib.loads(CONFIG.read_text("utf-8"))
    raw["passkey"]["enabled"] = True
    raw["revoke"]["enabled"] = False
    with pytest.raises(config.ConfigError, match="revoke"):
        config.parse(raw, tmp_path)
    raw["revoke"]["enabled"] = True
    with pytest.raises(config.ConfigError, match="events_per_answer"):
        config.parse({**raw, "revoke": {**raw["revoke"], "events_per_answer": 0}}, tmp_path)
    config.parse(raw, tmp_path)
    raw["revoke"]["url"] = "http://api.tickr.bot:8771/internal/revoke"
    with pytest.raises(config.ConfigError, match="loopback"):
        config.parse(raw, tmp_path)


def test_the_token_variable_is_required(cfg, monkeypatch):
    monkeypatch.delenv(cfg.revoke.token_variable, raising=False)
    with pytest.raises(revoker.RevokeTokenError, match=cfg.revoke.token_variable):
        revoker.token_from_environment(cfg.revoke)
