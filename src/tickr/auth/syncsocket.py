"""Serves the authority snapshot (`sync.snapshot`) to the trading API on a Unix socket: the
transport the API's reconciliation pulls from (tickr/api/authsocket.py there). Off while
`[sync] enabled` is false: no socket is made.

The socket is `[sync] socket_dir`/`socket_file`, created by this service with mode
SOCKET_MODE (owner and group read/write, others nothing). The folder is the host's, owned by
this service's account with the API's group and its setgid bit (2750), so the socket gets the
API's group (`[sync] reader_gid`, checked after the bind: connecting needs write permission on
the socket); it is mounted read-only into the API's container only, so only the API can reach
it and nothing but this service can put a socket there. When the server stops, the listener
is closed and the socket removed, so a later connect is refused at once.

A connection is answered only when the kernel says its other end runs as `[sync] reader_uid`
(the API's account, from `SO_PEERCRED`, not from anything the peer says); any other peer is
closed without a byte and logged with its uid. Nothing is ever read from a connection: the
accepted peer gets one compact JSON document and the connection ends. Connections are
answered one at a time, so snapshots never interleave, and each is bounded by `[sync]
answer_timeout_seconds`.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import struct
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from tickr.auth.config import SyncConfig
from tickr.auth.store import Store
from tickr.auth.sync import snapshot

# struct ucred as SO_PEERCRED returns it on Linux: pid, uid, gid (protocol constant).
PEERCRED = struct.Struct("3i")
UID_FIELD = 1  # index of the uid in struct ucred
SOCKET_MODE = 0o660  # owner and group may connect; others may not


class SyncSocketError(Exception):
    """The socket cannot be made safely; the text names the path's problem, never data."""


def peer_uid(conn: socket.socket) -> int:
    """The uid the kernel recorded for the other end of a connected Unix socket."""
    raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, PEERCRED.size)
    return PEERCRED.unpack(raw)[UID_FIELD]


class SnapshotServer:
    """One thread that answers the API's snapshot requests until stopped."""

    def __init__(self, rules: SyncConfig, store: Store,
                 log: Callable[[str], None] = sys.stderr.write,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self.rules = rules
        self.store = store
        self._log = log
        self._now = now
        self._stop = threading.Event()
        self._listener: socket.socket | None = None

    @property
    def path(self) -> Path:
        return Path(self.rules.socket_dir) / self.rules.socket_file

    def bind(self) -> None:
        """Make the socket: the folder must exist and not be a link; a stale socket of ours is
        replaced, anything else at the path is refused."""
        folder = Path(self.rules.socket_dir)
        if folder.is_symlink() or not folder.is_dir():
            raise SyncSocketError(f"{folder} is not a folder")
        try:
            mode = os.lstat(self.path).st_mode
        except FileNotFoundError:
            mode = None
        if mode is not None:
            if not stat.S_ISSOCK(mode):
                raise SyncSocketError(f"{self.path} exists and is not a socket")
            os.unlink(self.path)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            previous = os.umask(0o777 & ~SOCKET_MODE)  # created with SOCKET_MODE, never wider
            try:
                listener.bind(str(self.path))
            finally:
                os.umask(previous)
            os.chmod(self.path, SOCKET_MODE)
            # The API connects through the socket's group: the folder's setgid bit gives the
            # socket the folder's group, which must be the API's.
            if os.stat(self.path).st_gid != self.rules.reader_gid:
                raise SyncSocketError(f"{self.path} is not in group {self.rules.reader_gid} "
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
            raise SyncSocketError("not bound")
        try:
            conn, _ = self._listener.accept()
        except TimeoutError:
            return
        with conn:
            uid = peer_uid(conn)
            if uid != self.rules.reader_uid:
                self._log(f"auth sync: refused a peer with uid {uid}\n")
                return
            conn.settimeout(self.rules.answer_timeout_seconds)
            body = json.dumps(snapshot(self.store, self._now()), sort_keys=True,
                              separators=(",", ":")).encode("utf-8")
            try:
                conn.sendall(body)
                conn.shutdown(socket.SHUT_WR)
            except OSError as exc:
                self._log(f"auth sync: snapshot not delivered ({type(exc).__name__})\n")

    def run(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    self.answer_one()
                except Exception as exc:  # noqa: BLE001 - survives; only the type is logged
                    self._log(f"auth sync: answer failed ({type(exc).__name__})\n")
                    # Never a busy loop on a broken socket.
                    self._stop.wait(self.rules.answer_timeout_seconds)
        finally:
            self.close()

    def start(self) -> threading.Thread:
        self.bind()
        thread = threading.Thread(target=self.run, name="auth-sync", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()
