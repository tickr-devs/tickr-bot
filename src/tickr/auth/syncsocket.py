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

Enrollment (`EnrollServer`, only while `[sync] enrollment_enabled`) has its own socket,
`[sync] enroll_socket_file` in the same folder, made and checked the same way, so no snapshot
read can ever enroll. There the accepted peer sends one request, at most `[sync]
max_request_bytes`, and closes its side; it must name this deployment (`[sync] deployment`,
refused while "none") and recipient (`[sync] recipient`). A challenge request {"format",
"deployment", "recipient"} gets `sync.challenge`'s document; an enrollment request {"format",
"deployment", "recipient", "grant"} carries the operator's signed grant for that challenge
(auth/enrollgrant.py, checked against `[sync] enroll_public_key`) and gets `sync.enroll`'s
document. Any refusal is {"format", "refused": cause}. The claim is committed before the answer
is sent, so a lost answer never yields a second enrollment.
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
from datetime import UTC, datetime
from pathlib import Path

from tickr.auth import enrollgrant
from tickr.auth.config import NO_DEPLOYMENT as DEPLOYMENT_NONE
from tickr.auth.config import NO_OPERATOR_KEY, SyncConfig
from tickr.auth.store import Store
from tickr.auth.sync import (
    ENROLLMENT_FORMAT,
    AlreadyEnrolled,
    ChallengePending,
    NoChallenge,
    challenge,
    enroll,
    snapshot,
)

# struct ucred as SO_PEERCRED returns it on Linux: pid, uid, gid (protocol constant).
PEERCRED = struct.Struct("3i")
UID_FIELD = 1  # index of the uid in struct ucred
SOCKET_MODE = 0o660  # owner and group may connect; others may not
CHALLENGE_REQUEST_FORMAT = "tickr-auth-enroll-challenge-request-v1"  # protocol constant
ENROLL_REQUEST_FORMAT = "tickr-auth-enroll-request-v2"  # protocol constant of a grant request
CHALLENGE_FIELDS = frozenset({"format", "deployment", "recipient"})
ENROLL_FIELDS = frozenset({"format", "deployment", "recipient", "grant"})

# Causes an enrollment request is refused with (never with request data).
BAD_REQUEST = "bad_request"  # not one bounded JSON object of the request format
NO_DEPLOYMENT = "no_deployment"  # [sync] deployment is "none": no deployment id installed
WRONG_DEPLOYMENT = "wrong_deployment"
WRONG_RECIPIENT = "wrong_recipient"
ALREADY_ENROLLED = "already_enrolled"
NO_KEY = "no_operator_key"  # [sync] enroll_public_key is "none": no grant can be checked
CHALLENGE_PENDING = "challenge_pending"  # one unexpired challenge is out for the recipient
NO_CHALLENGE = "no_challenge"  # the grant names no pending challenge (spent, expired, unknown)


class SyncSocketError(Exception):
    """The socket cannot be made safely; the text names the path's problem, never data."""


def peer_uid(conn: socket.socket) -> int:
    """The uid the kernel recorded for the other end of a connected Unix socket."""
    raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, PEERCRED.size)
    return PEERCRED.unpack(raw)[UID_FIELD]


class SnapshotServer:
    """One thread that answers the API's snapshot requests until stopped."""

    thread_name = "auth-sync"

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
        return Path(self.rules.socket_dir) / self.socket_file()

    def socket_file(self) -> str:
        return self.rules.socket_file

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
            self.answer(conn)

    def answer(self, conn: socket.socket) -> None:
        """Answer one accepted peer: the snapshot; nothing is read."""
        self._send(conn, snapshot(self.store, self._now()), "snapshot")

    def _send(self, conn: socket.socket, document: dict[str, object], what: str) -> None:
        body = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        try:
            conn.sendall(body)
            conn.shutdown(socket.SHUT_WR)
        except OSError as exc:
            self._log(f"auth sync: {what} not delivered ({type(exc).__name__})\n")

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
        thread = threading.Thread(target=self.run, name=self.thread_name, daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()


class EnrollServer(SnapshotServer):
    """The enrollment socket: one explicit request, one claim (`sync.enroll`)."""

    thread_name = "auth-enroll"

    def socket_file(self) -> str:
        return self.rules.enroll_socket_file

    def answer(self, conn: socket.socket) -> None:
        request = self._request(conn)
        cause = self._check(request)
        # The answer gets its own full bound, however late the request completed.
        conn.settimeout(self.rules.answer_timeout_seconds)
        if cause is None and request is not None:
            try:
                if request["format"] == CHALLENGE_REQUEST_FORMAT:
                    document = challenge(self.store, self.rules.deployment,
                                         self.rules.recipient,
                                         self.rules.enroll_challenge_seconds, self._now())
                    self._log(f"auth sync: enrollment challenge for {self.rules.recipient} "
                              "issued\n")
                    self._send(conn, document, "challenge")
                    return
                text = request["grant"]
                grant = enrollgrant.check(text, enrollgrant.load_public_key(
                    self.rules.enroll_public_key), self.rules.deployment, self.rules.recipient,
                    self.rules.enroll_challenge_seconds, self._now())
                document = enroll(self.store, grant, text, self._now())
            except AlreadyEnrolled:
                cause = ALREADY_ENROLLED
            except ChallengePending:
                cause = CHALLENGE_PENDING
            except NoChallenge:
                cause = NO_CHALLENGE
            except enrollgrant.GrantRefused as exc:
                cause = exc.cause
            else:
                self._log(f"auth sync: enrollment of {self.rules.recipient} claimed\n")
                self._send(conn, document, "enrollment")
                return
        self._log(f"auth sync: enrollment refused ({cause})\n")
        self._send(conn, {"format": ENROLLMENT_FORMAT, "refused": cause}, "refusal")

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

    def _check(self, request: dict[str, object] | None) -> str | None:
        kind = None if request is None else request.get("format")
        fields = {CHALLENGE_REQUEST_FORMAT: CHALLENGE_FIELDS,
                  ENROLL_REQUEST_FORMAT: ENROLL_FIELDS}.get(kind) if isinstance(kind, str) \
            else None
        if request is None or fields is None or set(request) != fields \
                or not isinstance(request["deployment"], str) \
                or not isinstance(request["recipient"], str):
            return BAD_REQUEST
        if self.rules.deployment == DEPLOYMENT_NONE:
            return NO_DEPLOYMENT
        if self.rules.enroll_public_key == NO_OPERATOR_KEY:
            return NO_KEY
        if request["deployment"] != self.rules.deployment:
            return WRONG_DEPLOYMENT
        if request["recipient"] != self.rules.recipient:
            return WRONG_RECIPIENT
        return None
