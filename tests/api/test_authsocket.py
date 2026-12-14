"""The API's half of the snapshot transport (api/authsocket.py): only the right peer's complete,
bounded UTF-8 text comes back; everything else is one FetchError cause, and nothing is sent."""

from __future__ import annotations

import os
import socket
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from tickr.api import authsocket as a


class Peer:
    """A Unix socket server in this process (so its uid is ours) that sends `body` and records
    what the client sent."""

    def __init__(self, path: Path, body: bytes, close: bool = True) -> None:
        self.received = b""
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(path))
        self.listener.listen(1)
        self.release = threading.Event()
        self.thread = threading.Thread(target=self._serve, args=(body, close), daemon=True)
        self.thread.start()

    def _serve(self, body: bytes, close: bool) -> None:
        conn, _ = self.listener.accept()
        with conn:
            conn.sendall(body)
            if not close:
                self.release.wait(5)
            conn.shutdown(socket.SHUT_WR)
            conn.settimeout(5)
            self.received = conn.recv(64)

    def done(self) -> None:
        self.release.set()
        self.thread.join(5)
        self.listener.close()


def source(path: Path, **change) -> a.Source:
    return replace(a.Source(path, os.getuid(), 2, 64), **change)


def test_the_right_peer_s_text_is_returned_and_nothing_is_sent(tmp_path):
    path = tmp_path / "s.sock"
    peer = Peer(path, '{"generation":"é"}'.encode())
    assert a.fetch(source(path)) == '{"generation":"é"}'
    peer.done()
    assert peer.received == b""


def test_a_socket_owned_by_another_uid_is_refused_before_reading(tmp_path):
    path = tmp_path / "s.sock"
    peer = Peer(path, b"{}")
    with pytest.raises(a.FetchError) as caught:
        a.fetch(source(path, uid=os.getuid() + 1))
    assert caught.value.cause == a.WRONG_PEER
    peer.done()
    assert peer.received == b""


def test_no_socket_is_unreachable(tmp_path):
    with pytest.raises(a.FetchError) as caught:
        a.fetch(source(tmp_path / "absent.sock"))
    assert caught.value.cause == a.UNREACHABLE


@pytest.mark.parametrize(("body", "cause"), [(b"x" * 65, a.TOO_LARGE), (b"\xff{}", a.NOT_TEXT)])
def test_an_oversized_or_non_text_answer_is_refused(tmp_path, body, cause):
    path = tmp_path / "s.sock"
    peer = Peer(path, body)
    with pytest.raises(a.FetchError) as caught:
        a.fetch(source(path))
    assert caught.value.cause == cause
    peer.done()


def test_exactly_the_limit_is_accepted(tmp_path):
    path = tmp_path / "s.sock"
    peer = Peer(path, b"x" * 64)
    assert a.fetch(source(path)) == "x" * 64
    peer.done()


def test_an_answer_that_never_ends_times_out_on_the_whole_deadline(tmp_path):
    path = tmp_path / "s.sock"
    peer = Peer(path, b"{", close=False)
    ticks = iter([0.0, 0.0, 3.0, 3.0])  # deadline 2 s; the second read starts past it
    with pytest.raises(a.FetchError) as caught:
        a.fetch(source(path), clock=lambda: next(ticks))
    assert caught.value.cause == a.TIMEOUT
    peer.done()


def test_a_request_is_sent_whole_and_failures_say_whether_it_left(tmp_path):
    path = tmp_path / "s.sock"
    with pytest.raises(a.FetchError) as absent:
        a.exchange(source(path), b"{}")
    assert absent.value.sent is False
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        listener.listen(1)  # connect completes from the backlog; nothing is ever accepted
        with pytest.raises(a.FetchError) as wrong:
            a.exchange(source(path, uid=os.getuid() + 1), b"{}")
    assert wrong.value.cause == a.WRONG_PEER and wrong.value.sent is False
