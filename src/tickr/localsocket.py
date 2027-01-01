"""A Unix socket that answers one account on this machine: what tickr-auth's snapshot socket
(auth/syncsocket.py) and the credentials worker's (broker/keysocket.py) have in common.

The socket is made by the serving process with mode SOCKET_MODE (owner and group read/write,
others nothing). Its folder is the host's, owned by the serving account with the reader's group
and its setgid bit (2750), so the socket gets the reader's group (checked after the bind:
connecting needs write permission on the socket). When the server stops, the listener is closed
and the socket removed, so a later connect is refused at once.

A connection is answered only when the kernel says its other end runs as `reader_uid` (from
`SO_PEERCRED`, not from anything the peer says); any other peer is closed without a byte and
logged with its uid. Connections are answered one at a time, so two answers never interleave.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import struct
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

# struct ucred as SO_PEERCRED returns it on Linux: pid, uid, gid (protocol constant).
PEERCRED = struct.Struct("3i")
UID_FIELD = 1  # index of the uid in struct ucred
SOCKET_MODE = 0o660  # owner and group may connect; others may not


class LocalSocketError(Exception):
    """The socket cannot be made safely; the text names the path's problem, never data."""


class SocketRules(Protocol):
    """What a server needs from its process's config."""

    @property
    def socket_dir(self) -> str: ...

    @property
    def reader_uid(self) -> int: ...

    @property
    def reader_gid(self) -> int: ...

    @property
    def answer_timeout_seconds(self) -> int: ...

    @property
    def backlog(self) -> int: ...

    @property
    def max_request_bytes(self) -> int: ...


def peer_uid(conn: socket.socket) -> int:
    """The uid the kernel recorded for the other end of a connected Unix socket."""
    raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, PEERCRED.size)
    return PEERCRED.unpack(raw)[UID_FIELD]


def answered(path: Path) -> bool:
    """Whether a server answers on this socket; a file one left behind refuses the connection."""
    with socket.socket(socket.AF_UNIX) as door:
        try:
            door.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError):
            return False
    return True


class LocalServer[Rules: SocketRules]:
    """One thread that answers accepted peers until stopped; a subclass says how."""

    thread_name: str
    log_name: str  # what a log line starts with

    def __init__(self, rules: Rules, log: Callable[[str], None] = sys.stderr.write) -> None:
        self.rules = rules
        self._log = log
        self._stop = threading.Event()
        self._listener: socket.socket | None = None

    @property
    def path(self) -> Path:
        return Path(self.rules.socket_dir) / self.socket_file()

    def socket_file(self) -> str:
        raise NotImplementedError

    def answer(self, conn: socket.socket) -> None:
        """Answer one accepted peer."""
        raise NotImplementedError

    def bind(self) -> None:
        """Make the socket: the folder must exist and not be a link; a stale socket of ours is
        replaced, anything else at the path is refused."""
        folder = Path(self.rules.socket_dir)
        if folder.is_symlink() or not folder.is_dir():
            raise LocalSocketError(f"{folder} is not a folder")
        try:
            mode = os.lstat(self.path).st_mode
        except FileNotFoundError:
            mode = None
        if mode is not None:
            if not stat.S_ISSOCK(mode):
                raise LocalSocketError(f"{self.path} exists and is not a socket")
            os.unlink(self.path)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            previous = os.umask(0o777 & ~SOCKET_MODE)  # created with SOCKET_MODE, never wider
            try:
                listener.bind(str(self.path))
            finally:
                os.umask(previous)
            os.chmod(self.path, SOCKET_MODE)
            # The reader connects through the socket's group: the folder's setgid bit gives the
            # socket the folder's group, which must be the reader's.
            if os.stat(self.path).st_gid != self.rules.reader_gid:
                raise LocalSocketError(f"{self.path} is not in group {self.rules.reader_gid} "
                                       f"(the folder needs that group and its setgid bit)")
            listener.listen(self.rules.backlog)
            listener.settimeout(self.rules.answer_timeout_seconds)  # stop() seen between accepts
        except BaseException:
            listener.close()
            self.path.unlink(missing_ok=True)
            raise
        self._listener = listener

    def close(self) -> None:
        """Close the listener and remove the socket, so a later connect is refused at once."""
        if self._listener is not None:
            self._listener.close()
            self._listener = None
            self.path.unlink(missing_ok=True)

    def answer_one(self) -> None:
        """Accept one connection (or time out) and answer it."""
        if self._listener is None:
            raise LocalSocketError("not bound")
        try:
            conn, _ = self._listener.accept()
        except TimeoutError:
            return
        with conn:
            uid = peer_uid(conn)
            if uid != self.rules.reader_uid:
                self._log(f"{self.log_name}: refused a peer with uid {uid}\n")
                return
            conn.settimeout(self.rules.answer_timeout_seconds)
            self.answer(conn)

    def _send(self, conn: socket.socket, document: dict[str, object], what: str) -> None:
        body = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        try:
            conn.sendall(body)
            conn.shutdown(socket.SHUT_WR)
        except OSError as exc:
            self._log(f"{self.log_name}: {what} not delivered ({type(exc).__name__})\n")

    def _request(self, conn: socket.socket) -> dict[str, object] | None:
        """The peer's request, read until it closes its side, all of it within one
        `answer_timeout_seconds` from now; None when it is not one bounded JSON object in time
        (a peer that trickles or never closes its side holds the thread no longer)."""
        limit = self.rules.max_request_bytes
        deadline = time.monotonic() + self.rules.answer_timeout_seconds
        received = bytearray()
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                conn.settimeout(left)
                chunk = conn.recv(limit + 1 - len(received))
                if not chunk:
                    break
                received += chunk
                if len(received) > limit:
                    return None
            document = json.loads(received.decode("utf-8"))
        except (OSError, ValueError, RecursionError):  # TimeoutError is an OSError
            return None
        return document if isinstance(document, dict) else None

    def run(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    self.answer_one()
                except Exception as exc:  # noqa: BLE001 - survives; only the type is logged
                    self._log(f"{self.log_name}: answer failed ({type(exc).__name__})\n")
                    # Never a busy loop on a broken socket.
                    self._stop.wait(self.rules.answer_timeout_seconds)
        finally:
            self.close()

    def start(self) -> threading.Thread:
        self.bind()
        thread = threading.Thread(target=self.run, name=self.thread_name, daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()
