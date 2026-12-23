"""The credentials worker's socket (broker/keysocket.py): a whole key change through it, with real
grants and envelopes, and what it does with everything else."""

from __future__ import annotations

import json
import os
import socket
from dataclasses import replace

import pytest

from tickr.broker import keysocket
from tickr.broker.keystate import KeyState

from .test_keyworker import NOW, PAIR, Desk, Store, _worker


@pytest.fixture
def desk():
    return Desk()


@pytest.fixture
def state(tmp_path):
    made = KeyState(tmp_path / "keys.json", "paper")
    made.create()
    return made


@pytest.fixture
def server(tmp_path, state):
    folder = tmp_path / "keys"
    folder.mkdir()
    rules = keysocket.KeySocketRules(
        socket_dir=str(folder), socket_file="keys.sock", reader_uid=os.getuid(),
        reader_gid=os.stat(folder).st_gid, answer_timeout_seconds=5, backlog=2,
        max_request_bytes=8192)
    store = Store()
    worker = _worker(state, store)
    lines: list[str] = []
    built = keysocket.KeyServer(rules, worker, lines.append, lambda: NOW)
    built.lines, built.store, built.worker = lines, store, worker
    built.bind()
    yield built
    built.close()


def send(server, body: bytes) -> bytes:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(5)
        conn.connect(str(server.path))
        conn.sendall(body)
        conn.shutdown(socket.SHUT_WR)
        server.answer_one()
        got = b""
        while chunk := conn.recv(4096):
            got += chunk
        return got


def ask(server, action: str, grant: str, **fields: object) -> dict:
    answer = json.loads(send(server, json.dumps(
        {"format": keysocket.REQUEST_FORMAT, "action": action, "grant": grant,
         **fields}).encode()))
    assert answer.pop("format") == keysocket.ANSWER_FORMAT
    return answer


def test_a_key_is_checked_chosen_and_removed_through_the_socket(server, desk, state):
    assert ask(server, "read", desk.grant("read")) == {
        "attempt": None, "generation": None, "pending": None}
    envelope = desk.seal()
    begun = ask(server, "create", desk.create(envelope), envelope=envelope)["attempt"]
    assert (begun["state"], begun["key_last4"], begun["choices"]) == ("pending", "8K2Q", [])

    server.worker.poll(NOW)
    offered = ask(server, "read", desk.grant("read"))["attempt"]
    assert offered["id"] == begun["id"] and offered["state"] == "valid"
    [choice] = offered["choices"]
    assert choice["label"] == "Margin · •••• 4821"

    select = desk.grant("select", generation=None, attempt=begun["id"])
    assert ask(server, "select", select, handle=choice["handle"]) == {"generation": 1}
    assert server.store.kept == {1: (PAIR["app_key"], "ACC-0001-4821", "TOKEN-1")}
    assert server.worker.adopted(1)

    remove = desk.grant("remove", generation=1, mode="now")
    assert ask(server, "remove", remove) == {"removing": True}
    assert state.read().generation == 0
    assert server.lines == []


def test_a_read_tells_what_a_lost_answer_said(server, desk):
    def offered():
        envelope = desk.seal()
        ask(server, "create", desk.create(envelope), envelope=envelope)
        server.worker.poll(NOW)
        return ask(server, "read", desk.grant("read"))["attempt"]

    def choose(attempt):
        ask(server, "select", desk.grant("select", generation=None, attempt=attempt["id"]),
            handle=attempt["choices"][0]["handle"])
        return ask(server, "read", desk.grant("read"))

    server.store.fails = True
    kept = choose(offered())
    assert (kept["attempt"]["state"], kept["generation"], kept["pending"]) \
        == ("selected", None, None)  # not stored, so nothing changed
    server.store.fails = False
    stored = choose(offered())
    assert (stored["attempt"]["state"], stored["generation"], stored["pending"]) \
        == ("selected", 2, "replace")
    assert server.worker.adopted(2)

    for mode, generation in (("when_flat", 2), ("now", None)):
        ask(server, "remove", desk.grant("remove", generation=2, mode=mode))
        assert ask(server, "read", desk.grant("read")) == {
            "attempt": None, "generation": generation, "pending": f"remove_{mode}"}


def test_no_answer_holds_the_key_the_account_or_the_envelope(server, desk):
    envelope = desk.seal()
    grant = desk.create(envelope)
    body = {"format": keysocket.REQUEST_FORMAT, "action": "create", "grant": grant,
            "envelope": envelope}
    answers = send(server, json.dumps(body).encode()) + send(server, json.dumps(body).encode())
    server.worker.poll(NOW)
    answers += json.dumps(ask(server, "read", desk.grant("read"))).encode()
    for secret in (*PAIR.values(), "ACC-0001-4821", envelope, grant):
        assert secret.encode() not in answers


def test_a_refusal_says_the_worker_s_cause_and_changes_nothing(server, desk, state):
    envelope = desk.seal()
    grant = desk.create(envelope)
    assert "attempt" in ask(server, "create", grant, envelope=envelope)
    before = state.read()
    for action, token, fields, cause in (
            ("create", grant, {"envelope": envelope}, "the grant was already used"),
            ("remove", desk.grant("read"), {}, "the grant is not for remove"),
            ("create", desk.create(envelope), {"envelope": desk.seal()},
             "the grant is for another envelope"),
            ("remove", desk.grant("remove", generation=None, mode="now"), {},
             "no key is connected")):
        assert ask(server, action, token, **fields) == {"refused": cause}
    assert state.read() == before


@pytest.mark.parametrize("change", [
    {"format": "tickr-broker-key-request-v2"}, {"action": "adopt"}, {"action": None},
    {"grant": 7}, {"envelope": "x"}, {"extra": "x"}, {"extra": None}])
def test_a_request_of_another_shape_never_reaches_the_worker(server, desk, change):
    body = {"format": keysocket.REQUEST_FORMAT, "action": "read", "grant": desk.grant("read"),
            **change}
    server._worker = None  # anything that reached it would be logged as failed
    answer = json.loads(send(server, json.dumps(body).encode()))
    assert answer["refused"] == keysocket.BAD_REQUEST and server.lines == []


@pytest.mark.parametrize("action,given,missing", [
    ("read", {}, "grant"), ("read", {}, "action"), ("read", {}, "format"),
    ("select", {}, "handle"), ("create", {}, "envelope"), ("remove", {}, "grant"),
    ("select", {"handle": "h"}, "grant"), ("create", {"envelope": "e"}, "grant")])
def test_a_request_that_lacks_a_field_never_reaches_the_worker(server, action, given, missing):
    body = {"format": keysocket.REQUEST_FORMAT, "action": action, "grant": "g", **given}
    body.pop(missing, None)
    server._worker = None  # anything that reached it would be logged as failed
    answer = json.loads(send(server, json.dumps(body).encode()))
    assert answer["refused"] == keysocket.BAD_REQUEST and server.lines == []


@pytest.mark.parametrize("body", [b"", b"[]", b"not json", b"{" * 8193])
def test_text_that_is_no_request_is_refused(server, body):
    assert json.loads(send(server, body))["refused"] == keysocket.BAD_REQUEST


def test_an_unforeseen_failure_is_answered_and_logged_without_its_text(server, desk, monkeypatch):
    def fail(*_args):
        raise RuntimeError(PAIR["app_secret"])

    monkeypatch.setattr(server.worker, "read", fail)
    assert ask(server, "read", desk.grant("read")) == {"refused": keysocket.FAILED}
    assert server.lines == ["broker keys: read failed (RuntimeError)\n"]


def test_another_account_gets_nothing(server, desk):
    server.rules = replace(server.rules, reader_uid=os.getuid() + 1)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.connect(str(server.path))
        server.answer_one()
        assert conn.recv(4096) == b""
    assert server.lines == [f"broker keys: refused a peer with uid {os.getuid()}\n"]
