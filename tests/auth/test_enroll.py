"""The one-time enrollment of the trading API (sync.challenge, sync.enroll,
syncsocket.EnrollServer): an operator challenge and its signed grant on their own socket, claimed
once and committed before the answer, never by a snapshot."""

from __future__ import annotations

import base64
import json
import os
import socket
import sqlite3
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from tickr.auth import config, enrollgrant, sync, syncsocket

NOW = datetime(2026, 12, 6, 20, 0, tzinfo=UTC)
DEPLOYMENT = "d1" * 16
RESERVATION = "ab" * 16
OPERATOR = Ed25519PrivateKey.generate()
PUBLIC = base64.b64encode(OPERATOR.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
                          ).decode("ascii")


def challenge_request(deployment=DEPLOYMENT, recipient="api", **extra) -> bytes:
    return json.dumps({"format": syncsocket.CHALLENGE_REQUEST_FORMAT, "deployment": deployment,
                       "recipient": recipient, **extra}).encode()


def grant_for(challenge: str, key=OPERATOR, **changes) -> str:
    payload = {"v": enrollgrant.GRANT_VERSION, "purpose": enrollgrant.PURPOSE,
               "deployment": DEPLOYMENT, "recipient": "api", "reservation": RESERVATION,
               "challenge": challenge, "expires_at": int(NOW.timestamp()) + 120, **changes}
    return enrollgrant.sign(payload, key)


def request(grant: str, deployment=DEPLOYMENT, recipient="api", **extra) -> bytes:
    return json.dumps({"format": syncsocket.ENROLL_REQUEST_FORMAT, "deployment": deployment,
                       "recipient": recipient, "grant": grant, **extra}).encode()


def enrolled(enroll) -> dict:
    """A challenge, then the operator's grant for it: the enrollment answer."""
    return ask(enroll, request(grant_for(ask(enroll, challenge_request())["challenge"])))


@pytest.fixture
def servers(cfg, setup, tmp_path):
    store, _ = setup
    folder = tmp_path / "sync"
    folder.mkdir()
    lines: list[str] = []
    rules = replace(cfg.sync, enabled=True, socket_dir=str(folder), reader_uid=os.getuid(),
                    reader_gid=os.stat(folder).st_gid, deployment=DEPLOYMENT,
                    enroll_public_key=PUBLIC)
    enroll = syncsocket.EnrollServer(rules, store, lines.append, lambda: NOW)
    snap = syncsocket.SnapshotServer(rules, store, lines.append, lambda: NOW)
    enroll.lines = lines
    enroll.bind()
    snap.bind()
    yield enroll, snap, store
    enroll.close()
    snap.close()


def ask(server, body: bytes | None) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(5)
        conn.connect(str(server.path))
        if body is not None:
            conn.sendall(body)
            conn.shutdown(socket.SHUT_WR)
        server.answer_one()
        got = b""
        while chunk := conn.recv(4096):
            got += chunk
    return json.loads(got)


def test_a_signed_grant_for_a_challenge_enrolls_once_and_the_claim_is_stored(servers):
    enroll, _, store = servers
    issued = ask(enroll, challenge_request())
    assert issued["format"] == sync.CHALLENGE_FORMAT
    assert (issued["deployment"], issued["recipient"]) == (DEPLOYMENT, "api")
    assert issued["expires_at"] == int(NOW.timestamp()) + enroll.rules.enroll_challenge_seconds
    grant = grant_for(issued["challenge"])
    answer = ask(enroll, request(grant))
    assert answer["format"] == sync.ENROLLMENT_FORMAT
    assert answer["deployment"] == DEPLOYMENT and answer["recipient"] == "api"
    assert answer["snapshot"] == sync.snapshot(store, NOW)
    deployment, claim, revision, _ = store.read().enrollment("api")
    assert (deployment, claim, revision) == (DEPLOYMENT, answer["claim"],
                                             answer["snapshot"]["revision"])
    row = store.read().db.execute("SELECT reservation, grant_sha256 FROM enrollments").fetchone()
    assert row == (RESERVATION, sync.digest(grant.encode()))
    assert store.read().db.execute("SELECT COUNT(*) FROM enroll_challenges").fetchone() == (0,)
    for again in (request(grant), challenge_request()):  # a replay, or a new challenge
        assert ask(enroll, again) == {"format": sync.ENROLLMENT_FORMAT,
                                      "refused": syncsocket.ALREADY_ENROLLED}
    assert store.read().enrollment("api")[1] == claim  # never a second authorization


def test_a_snapshot_read_never_enrolls(servers):
    _, snap, store = servers
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.connect(str(snap.path))
        conn.sendall(challenge_request())  # even a peer that sends an enrollment request
        snap.answer_one()  # (nothing is read; the unread request may reset the connection)
    assert store.read().enrollment("api") is None
    assert set(ask(snap, None)) == {"generation", "revision", "accounts"}
    assert store.read().enrollment("api") is None


@pytest.mark.parametrize(("body", "cause"), [
    (challenge_request(deployment="d2" * 16), syncsocket.WRONG_DEPLOYMENT),
    (challenge_request(recipient="web"), syncsocket.WRONG_RECIPIENT),
    (challenge_request(extra="x"), syncsocket.BAD_REQUEST),
    (request("x", deployment="d2" * 16), syncsocket.WRONG_DEPLOYMENT),
    (request("x", extra="x"), syncsocket.BAD_REQUEST),
    (json.dumps({"format": ["list"], "deployment": DEPLOYMENT, "recipient": "api"}).encode(),
     syncsocket.BAD_REQUEST),
    (b"not json", syncsocket.BAD_REQUEST),
    (b"[]", syncsocket.BAD_REQUEST),
    (json.dumps({"format": "other", "deployment": DEPLOYMENT, "recipient": "api"}).encode(),
     syncsocket.BAD_REQUEST),
])
def test_a_request_out_of_shape_or_for_another_target_is_refused_unclaimed(servers, body, cause):
    enroll, _, store = servers
    assert ask(enroll, body) == {"format": sync.ENROLLMENT_FORMAT, "refused": cause}
    assert store.read().enrollment("api") is None
    assert enroll.lines == [f"auth sync: enrollment refused ({cause})\n"]


def test_an_oversized_request_is_refused_with_bad_request_unclaimed(servers):
    enroll, _, store = servers
    answer = ask(enroll, b" " * (enroll.rules.max_request_bytes + 1))
    assert answer == {"format": sync.ENROLLMENT_FORMAT, "refused": syncsocket.BAD_REQUEST}
    assert store.read().enrollment("api") is None


@pytest.mark.parametrize("trickle", [False, True])
def test_a_peer_that_never_closes_or_trickles_is_refused_within_the_timeout(servers, trickle):
    enroll, _, store = servers
    enroll.rules = replace(enroll.rules, answer_timeout_seconds=1)
    body = challenge_request()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.connect(str(enroll.path))
        if not trickle:
            conn.sendall(body)  # complete, but its side stays open
        worker = threading.Thread(target=enroll.answer_one)
        started = time.monotonic()
        worker.start()
        for byte in body if trickle else b"":
            try:
                conn.send(bytes([byte]))
            except (BrokenPipeError, ConnectionResetError):
                break  # the server gave up on the request: the trickle ends here
            time.sleep(0.07)  # each byte well inside one recv timeout
        worker.join(5)
        elapsed = time.monotonic() - started
    assert not worker.is_alive() and elapsed < 3
    assert store.read().enrollment("api") is None
    assert enroll.lines == [f"auth sync: enrollment refused ({syncsocket.BAD_REQUEST})\n"]


def test_no_installed_deployment_refuses_every_request(servers):
    enroll, _, store = servers
    enroll.rules = replace(enroll.rules, deployment=config.NO_DEPLOYMENT)
    answer = ask(enroll, challenge_request(deployment=config.NO_DEPLOYMENT))
    assert answer["refused"] == syncsocket.NO_DEPLOYMENT
    assert store.read().enrollment("api") is None


def test_no_installed_operator_key_refuses_every_request(servers):
    enroll, _, store = servers
    enroll.rules = replace(enroll.rules, enroll_public_key=config.NO_OPERATOR_KEY)
    assert ask(enroll, challenge_request())["refused"] == syncsocket.NO_KEY
    assert store.read().db.execute("SELECT COUNT(*) FROM enroll_challenges").fetchone() == (0,)


def test_another_uid_gets_nothing_and_claims_nothing(servers):
    enroll, _, store = servers
    enroll.rules = replace(enroll.rules, reader_uid=os.getuid() + 1)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.connect(str(enroll.path))
        conn.sendall(challenge_request())
        conn.shutdown(socket.SHUT_WR)
        enroll.answer_one()
        try:
            assert conn.recv(4096) == b""
        except ConnectionResetError:
            pass  # closed with the request unread: nothing was sent either way
    assert store.read().enrollment("api") is None


def test_a_lost_answer_leaves_the_claim(servers):
    """The claim commits before the send: a peer gone before the answer still used it up."""
    enroll, _, store = servers
    grant = grant_for(ask(enroll, challenge_request())["challenge"])
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.connect(str(enroll.path))
        conn.sendall(request(grant))
        conn.shutdown(socket.SHUT_WR)
    enroll.answer_one()  # the peer closed already
    assert store.read().enrollment("api") is not None
    assert ask(enroll, request(grant))["refused"] == syncsocket.ALREADY_ENROLLED


def test_a_claim_is_never_changed_or_removed(setup):
    store, _ = setup
    issued = sync.challenge(store, DEPLOYMENT, "api", 120, NOW)
    text = grant_for(issued["challenge"])
    grant = enrollgrant.check(text, enrollgrant.load_public_key(PUBLIC), DEPLOYMENT, "api", 120,
                              NOW)
    sync.enroll(store, grant, text, NOW)
    for statement in ("UPDATE enrollments SET deployment = 'x'", "DELETE FROM enrollments"):
        with pytest.raises(sqlite3.IntegrityError), store.ceremony() as work:
            work.db.execute(statement)
    with pytest.raises(sync.AlreadyEnrolled):
        sync.enroll(store, grant, text, NOW)


def test_enrollment_stays_off_and_its_keys_are_checked(cfg):
    assert not cfg.sync.enrollment_enabled and cfg.sync.deployment == config.NO_DEPLOYMENT
    raw = config.tomllib.loads(config.Path(config.__file__).parents[3].joinpath(
        "config", "auth.toml").read_text("utf-8"))
    assert cfg.sync.enroll_public_key == config.NO_OPERATOR_KEY
    for key, value, cause in (("enrollment_enabled", True, "needs deployment"),
                              ("enroll_public_key", "c2hvcnQ=", "Ed25519"),
                              ("enroll_public_key", "not base64!", "Ed25519"),
                              ("enroll_socket_file", raw["sync"]["socket_file"], "not socket_file"),
                              ("enroll_socket_file", "a/b.sock", "plain file name"),
                              ("deployment", "D1" * 16, "deployment"),
                              ("recipient", "API", "recipient")):
        bad = {**raw, "sync": {**raw["sync"], key: value}}
        with pytest.raises(config.ConfigError, match=cause):
            config.parse(bad, cfg.root)


def test_a_late_request_is_answered_under_the_full_timeout(servers, monkeypatch):
    """However little of the read deadline is left, the answer is sent with its own bound."""
    enroll, _, store = servers
    read = syncsocket.EnrollServer._request
    sent_with: list[float | None] = []

    def late(self, conn):
        got = read(self, conn)
        conn.settimeout(0.001)  # as if the request completed just before the deadline
        return got

    def send(self, conn, document, what):
        sent_with.append(conn.gettimeout())
        syncsocket.SnapshotServer._send(self, conn, document, what)

    monkeypatch.setattr(syncsocket.EnrollServer, "_request", late)
    monkeypatch.setattr(syncsocket.EnrollServer, "_send", send)
    answer = enrolled(enroll)
    assert answer["format"] == sync.ENROLLMENT_FORMAT and "claim" in answer
    assert sent_with == [enroll.rules.answer_timeout_seconds] * 2
    assert store.read().enrollment("api") is not None


def b64(data: bytes) -> str:
    return enrollgrant.b64url(data)


def flipped(grant: str) -> str:
    """The grant with one bit of its signature changed."""
    body, signature = grant.split(".")
    raw = bytearray(enrollgrant.unb64url(signature))
    raw[0] ^= 1
    return f"{body}.{b64(bytes(raw))}"


@pytest.mark.parametrize(("make", "cause"), [
    (lambda c: grant_for(c, key=Ed25519PrivateKey.generate()), enrollgrant.BAD_SIGNATURE),
    (lambda c: flipped(grant_for(c)), enrollgrant.BAD_SIGNATURE),
    (lambda c: grant_for(c).replace(".", ""), enrollgrant.BAD_GRANT),
    (lambda c: grant_for(c, purpose="tickr-live-on"), enrollgrant.BAD_GRANT),
    (lambda c: grant_for(c, v=True), enrollgrant.BAD_GRANT),
    (lambda c: grant_for(c, reservation="AB" * 16), enrollgrant.BAD_GRANT),
    (lambda c: grant_for(c, expires_at=float(NOW.timestamp() + 120)), enrollgrant.BAD_GRANT),
    (lambda c: grant_for(c, expires_at=int(NOW.timestamp()) + 119), syncsocket.NO_CHALLENGE),
    (lambda c: grant_for(c, deployment="d2" * 16), enrollgrant.WRONG_DEPLOYMENT),
    (lambda c: grant_for(c, recipient="web"), enrollgrant.WRONG_RECIPIENT),
    (lambda c: grant_for(c, expires_at=int(NOW.timestamp())), enrollgrant.GRANT_EXPIRED),
    (lambda c: grant_for(c, expires_at=int(NOW.timestamp()) + 121), enrollgrant.GRANT_EXPIRED),
    (lambda c: grant_for(b64(b"\x01" * enrollgrant.CHALLENGE_BYTES)), syncsocket.NO_CHALLENGE),
    (lambda c: grant_for(b64(b"\x01" * 8)), enrollgrant.BAD_GRANT),
])
def test_a_refused_grant_claims_and_consumes_nothing(servers, make, cause):
    enroll, _, store = servers
    issued = ask(enroll, challenge_request())["challenge"]
    assert ask(enroll, request(make(issued)))["refused"] == cause
    assert store.read().enrollment("api") is None
    # The challenge is still pending: the right grant for it enrolls.
    assert "claim" in ask(enroll, request(grant_for(issued)))


def test_one_challenge_at_a_time_and_an_expired_one_never_enrolls(servers):
    enroll, _, store = servers
    first = ask(enroll, challenge_request())["challenge"]
    assert ask(enroll, challenge_request())["refused"] == syncsocket.CHALLENGE_PENDING
    later = NOW.timestamp() + enroll.rules.enroll_challenge_seconds
    enroll._now = lambda: datetime.fromtimestamp(later, UTC)
    expired = grant_for(first, expires_at=int(later) + 1)
    assert ask(enroll, request(expired))["refused"] == syncsocket.NO_CHALLENGE
    second = ask(enroll, challenge_request())  # the expired one no longer blocks a new one
    assert second["challenge"] != first
    assert store.read().db.execute("SELECT COUNT(*) FROM enroll_challenges").fetchone() == (1,)
    assert "claim" in ask(enroll, request(grant_for(second["challenge"],
                                                    expires_at=second["expires_at"])))


def test_a_grant_must_carry_its_challenge_s_exact_expiry(servers):
    enroll, _, store = servers
    enroll.rules = replace(enroll.rules, enroll_challenge_seconds=30)
    issued = ask(enroll, challenge_request())["challenge"]
    enroll.rules = replace(enroll.rules, enroll_challenge_seconds=120)
    assert ask(enroll, request(grant_for(issued, expires_at=int(NOW.timestamp()) + 60))
               )["refused"] == syncsocket.NO_CHALLENGE
    assert store.read().enrollment("api") is None


def test_a_store_restored_to_before_the_challenge_refuses_the_grant(servers, cfg):
    """A copy taken before the challenge (a rollback without reboot) never accepts its grant,
    and a copy taken after the enrollment is enrolled already."""
    enroll, _, store = servers
    copy = cfg.database_path.with_name("before.sqlite")
    with sqlite3.connect(cfg.database_path) as live, sqlite3.connect(copy) as saved:
        live.backup(saved)
    grant = grant_for(ask(enroll, challenge_request())["challenge"])
    with sqlite3.connect(copy) as saved, sqlite3.connect(cfg.database_path) as live:
        saved.backup(live)  # the store as it was before the challenge
    assert ask(enroll, request(grant))["refused"] == syncsocket.NO_CHALLENGE
    assert store.read().enrollment("api") is None


def test_two_grants_for_one_challenge_enroll_once(servers):
    enroll, _, store = servers
    issued = ask(enroll, challenge_request())["challenge"]
    one, two = grant_for(issued), grant_for(issued, reservation="cd" * 16)
    assert "claim" in ask(enroll, request(one))
    assert ask(enroll, request(two))["refused"] == syncsocket.ALREADY_ENROLLED


def test_concurrent_grants_for_one_challenge_enroll_once(setup):
    store, _ = setup
    issued = sync.challenge(store, DEPLOYMENT, "api", 120, NOW)["challenge"]
    key = enrollgrant.load_public_key(PUBLIC)
    texts = [grant_for(issued, reservation=f"{n:02x}" * 16) for n in range(4)]
    outcomes: list[str] = []

    def run(text):
        grant = enrollgrant.check(text, key, DEPLOYMENT, "api", 120, NOW)
        try:
            sync.enroll(store, grant, text, NOW)
            outcomes.append("enrolled")
        except (sync.AlreadyEnrolled, sync.NoChallenge) as exc:
            outcomes.append(type(exc).__name__)

    workers = [threading.Thread(target=run, args=(t,)) for t in texts]
    for w in workers:
        w.start()
    for w in workers:
        w.join(10)
    assert sorted(outcomes).count("enrolled") == 1 and len(outcomes) == 4


def test_the_operator_commands_make_a_key_and_sign_a_grant_this_service_accepts(
        cfg, tmp_path, monkeypatch, capsys):
    from tickr.auth import __main__ as cli
    key_file = tmp_path / "operator.key"
    monkeypatch.setattr(cli.config, "load", lambda path: cfg)
    assert cli.main(["new-operator-key", "--out", str(key_file)]) == 0
    assert os.stat(key_file).st_mode & 0o777 == 0o600
    public = capsys.readouterr().out.split('enroll_public_key = "')[1].split('"')[0]
    with pytest.raises(FileExistsError):  # an existing file is never overwritten
        cli.main(["new-operator-key", "--out", str(key_file)])
    capsys.readouterr()
    challenge = b64(b"\x07" * enrollgrant.CHALLENGE_BYTES)
    args = ["sign-enroll-grant", "--key", str(key_file), "--reservation", RESERVATION,
            "--challenge", challenge, "--expires-at", str(int(NOW.timestamp()) + 60)]
    assert cli.main(args) == 1  # no deployment installed yet
    assert "deployment" in capsys.readouterr().err
    signed = replace(cfg, sync=replace(cfg.sync, deployment=DEPLOYMENT, enroll_public_key=public))
    monkeypatch.setattr(cli.config, "load", lambda path: signed)
    assert cli.main(args) == 0
    grant = enrollgrant.check(capsys.readouterr().out.strip(),
                              enrollgrant.load_public_key(public), DEPLOYMENT, "api", 120, NOW)
    assert (grant.reservation, grant.challenge) == (RESERVATION, b"\x07" * 32)
    other = replace(signed, sync=replace(signed.sync, enroll_public_key=PUBLIC))
    monkeypatch.setattr(cli.config, "load", lambda path: other)
    assert cli.main(args) == 1
    assert "not [sync] enroll_public_key" in capsys.readouterr().err
    for flag, value in (("--reservation", "XYZ"), ("--challenge", "short")):
        bad = list(args)
        bad[bad.index(flag) + 1] = value
        monkeypatch.setattr(cli.config, "load", lambda path: signed)
        assert cli.main(bad) == 1


def test_enrollment_status_shows_the_enrollment_by_digests_only(servers, cfg, monkeypatch,
                                                                 capsys):
    from tickr.auth import __main__ as cli
    enroll, _, store = servers
    shown = replace(cfg, sync=replace(cfg.sync, deployment=DEPLOYMENT))
    monkeypatch.setattr(cli.config, "load", lambda path: shown)

    class Clock(datetime):  # the command reads the same clock as the servers
        @classmethod
        def now(cls, tz=None):
            return NOW
    monkeypatch.setattr(cli, "datetime", Clock)
    assert cli.main(["enrollment-status"]) == 0
    before = json.loads(capsys.readouterr().out)
    assert before["enrolled"] is False and before["challenge_pending"] is False
    assert before["configured_deployment"] == DEPLOYMENT
    issued = ask(enroll, challenge_request())
    assert cli.main(["enrollment-status"]) == 0
    assert json.loads(capsys.readouterr().out)["challenge_pending"] is True
    grant = grant_for(issued["challenge"])
    answer = ask(enroll, request(grant))
    assert cli.main(["enrollment-status"]) == 0
    text = capsys.readouterr().out
    after = json.loads(text)
    generation, revision = store.read().authority()
    assert after == {"recipient": "api", "configured_deployment": DEPLOYMENT,
                     "generation": generation, "revision": revision,
                     "challenge_pending": False, "enrolled": True, "deployment": DEPLOYMENT,
                     "claim_sha256": sync.digest(answer["claim"].encode()),
                     "enrolled_revision": answer["snapshot"]["revision"],
                     "reservation": RESERVATION, "grant_sha256": sync.digest(grant.encode())}
    assert answer["claim"] not in text and grant not in text
