"""The one-time enrollment of the trading API (sync.enroll, syncsocket.EnrollServer): an explicit
request on its own socket, claimed once and committed before the answer, never by a snapshot."""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from tickr.auth import config, sync, syncsocket

NOW = datetime(2026, 12, 6, 20, 0, tzinfo=UTC)
DEPLOYMENT = "d1" * 16


def request(deployment=DEPLOYMENT, recipient="api", **extra) -> bytes:
    return json.dumps({"format": syncsocket.ENROLL_REQUEST_FORMAT, "deployment": deployment,
                       "recipient": recipient, **extra}).encode()


@pytest.fixture
def servers(cfg, setup, tmp_path):
    store, _ = setup
    folder = tmp_path / "sync"
    folder.mkdir()
    lines: list[str] = []
    rules = replace(cfg.sync, enabled=True, socket_dir=str(folder), reader_uid=os.getuid(),
                    reader_gid=os.stat(folder).st_gid, deployment=DEPLOYMENT)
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


def test_an_explicit_request_enrolls_once_and_the_claim_is_stored(servers):
    enroll, _, store = servers
    answer = ask(enroll, request())
    assert answer["format"] == sync.ENROLLMENT_FORMAT
    assert answer["deployment"] == DEPLOYMENT and answer["recipient"] == "api"
    assert answer["snapshot"] == sync.snapshot(store, NOW)
    deployment, claim, revision, _ = store.read().enrollment("api")
    assert (deployment, claim, revision) == (DEPLOYMENT, answer["claim"],
                                             answer["snapshot"]["revision"])
    again = ask(enroll, request())
    assert again == {"format": sync.ENROLLMENT_FORMAT, "refused": syncsocket.ALREADY_ENROLLED}
    assert store.read().enrollment("api")[1] == claim  # never a second authorization


def test_a_snapshot_read_never_enrolls(servers):
    _, snap, store = servers
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.connect(str(snap.path))
        conn.sendall(request())  # even a peer that sends an enrollment request
        snap.answer_one()  # (nothing is read; the unread request may reset the connection)
    assert store.read().enrollment("api") is None
    assert set(ask(snap, None)) == {"generation", "revision", "accounts"}
    assert store.read().enrollment("api") is None


@pytest.mark.parametrize(("body", "cause"), [
    (request(deployment="d2" * 16), syncsocket.WRONG_DEPLOYMENT),
    (request(recipient="web"), syncsocket.WRONG_RECIPIENT),
    (request(extra="x"), syncsocket.BAD_REQUEST),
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
    body = request()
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
    answer = ask(enroll, request(deployment=config.NO_DEPLOYMENT))
    assert answer["refused"] == syncsocket.NO_DEPLOYMENT
    assert store.read().enrollment("api") is None


def test_another_uid_gets_nothing_and_claims_nothing(servers):
    enroll, _, store = servers
    enroll.rules = replace(enroll.rules, reader_uid=os.getuid() + 1)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.connect(str(enroll.path))
        conn.sendall(request())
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
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.connect(str(enroll.path))
        conn.sendall(request())
        conn.shutdown(socket.SHUT_WR)
    enroll.answer_one()  # the peer closed already
    assert store.read().enrollment("api") is not None
    assert ask(enroll, request())["refused"] == syncsocket.ALREADY_ENROLLED


def test_a_claim_is_never_changed_or_removed(setup):
    store, _ = setup
    sync.enroll(store, DEPLOYMENT, "api", NOW)
    for statement in ("UPDATE enrollments SET deployment = 'x'", "DELETE FROM enrollments"):
        with pytest.raises(sqlite3.IntegrityError), store.ceremony() as work:
            work.db.execute(statement)
    with pytest.raises(sync.AlreadyEnrolled):
        sync.enroll(store, DEPLOYMENT, "api", NOW)


def test_enrollment_stays_off_and_its_keys_are_checked(cfg):
    assert not cfg.sync.enrollment_enabled and cfg.sync.deployment == config.NO_DEPLOYMENT
    raw = config.tomllib.loads(config.Path(config.__file__).parents[3].joinpath(
        "config", "auth.toml").read_text("utf-8"))
    for key, value, cause in (("enrollment_enabled", True, "needs a deployment id"),
                              ("enroll_socket_file", raw["sync"]["socket_file"], "not socket_file"),
                              ("enroll_socket_file", "a/b.sock", "plain file name"),
                              ("deployment", "D1" * 16, "deployment"),
                              ("recipient", "API", "recipient")):
        bad = {**raw, "sync": {**raw["sync"], key: value}}
        with pytest.raises(config.ConfigError, match=cause):
            config.parse(bad, cfg.root)
    on = {**raw, "sync": {**raw["sync"], "enrollment_enabled": True, "deployment": "d1" * 16}}
    assert config.parse(on, cfg.root).sync.enrollment_enabled
    wrong = {**on, "sync": {**on["sync"], "deployment": "D1" * 16}}
    with pytest.raises(config.ConfigError, match="deployment"):
        config.parse(wrong, cfg.root)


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
    answer = ask(enroll, request())
    assert answer["format"] == sync.ENROLLMENT_FORMAT and "claim" in answer
    assert sent_with == [enroll.rules.answer_timeout_seconds]
    assert store.read().enrollment("api") is not None
