"""Talks to tickr-auth over its Unix sockets (tickr/auth/syncsocket.py there): the API's half of
the transport `authsync.Reconciler.snapshot` is fed from, and of the one enrollment request.
`fetch` is called by the poller (api/authpoll.py), which runs only while `[api]
auth_sync_enabled` is true, on `[api] auth_sync_socket`; `exchange` with a request is called
only by `authprovision.enroll`, on `[api] auth_sync_enroll_socket`.

It connects, checks that the socket's owner is tickr-auth's account (`SO_PEERCRED` uid equal to
`[api] auth_sync_uid`, read from the kernel, not from anything the peer says), sends the request
if there is one (`fetch` sends nothing), then reads one UTF-8 JSON document until the peer
closes. A wrong owner, an absent
socket, a slow or oversized answer or bytes that are not UTF-8 are a FetchError with one cause,
and none of it reaches the checkpoint: only text from the right peer, complete and bounded, is
returned to be parsed (strictly) by `authsync`.
"""

from __future__ import annotations

import re
import socket
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

# struct ucred as SO_PEERCRED returns it on Linux: pid, uid, gid (protocol constant).
PEERCRED = struct.Struct("3i")
UID_FIELD = 1  # index of the uid in struct ucred
SUN_PATH_MAX = 107  # bytes of a Unix socket path (sockaddr_un.sun_path, 108 with its NUL)

# Causes, one per failed fetch (never with peer data).
UNREACHABLE = "snapshot_unreachable"  # no socket, or nobody listening
WRONG_PEER = "snapshot_wrong_peer"  # the socket is not tickr-auth's
TOO_LARGE = "snapshot_too_large"
TIMEOUT = "snapshot_timeout"
NOT_TEXT = "snapshot_not_text"

NO_DEPLOYMENT = "none"  # [api] auth_sync_deployment while no deployment id is installed
RECIPIENT = "api"  # the logical recipient as first bound (tickr-auth's [sync] recipient)
# A recipient name, as tickr-auth's [sync] recipient (fullmatch); a new one binds the API again.
RECIPIENT_NAME = re.compile(r"[a-z]{1,32}")


@dataclass(frozen=True)
class Source:
    """Where and how to fetch (`[api] auth_sync_socket` or `auth_sync_enroll_socket`,
    `auth_sync_uid`, `auth_sync_timeout_seconds`, `auth_sync_max_snapshot_bytes`)."""
    path: Path
    uid: int
    timeout_seconds: int
    max_bytes: int


class FetchError(Exception):
    """A snapshot that could not be fetched; `cause` is one of the names above. `sent` is true
    once sending a request began (the peer may have acted on it), false when nothing left."""

    def __init__(self, cause: str, sent: bool = False) -> None:
        super().__init__(cause)
        self.cause = cause
        self.sent = sent


def peer_uid(conn: socket.socket) -> int:
    """The uid the kernel recorded for the other end of a connected Unix socket."""
    raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, PEERCRED.size)
    return PEERCRED.unpack(raw)[UID_FIELD]


def fetch(source: Source, clock: Callable[[], float] = time.monotonic) -> str:
    """One snapshot's text from tickr-auth, all of it within `timeout_seconds`."""
    return exchange(source, None, clock)


def exchange(source: Source, request: bytes | None,
             clock: Callable[[], float] = time.monotonic) -> str:
    """One answer's text from tickr-auth, all of it within `timeout_seconds`: after the peer
    check, `request` (if any) is sent and the sending side closed, then the answer is read."""
    path, expected_uid = source.path, source.uid
    timeout_seconds, max_bytes = source.timeout_seconds, source.max_bytes
    deadline = clock() + timeout_seconds
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(timeout_seconds)
        try:
            conn.connect(str(path))
        except TimeoutError:
            raise FetchError(TIMEOUT) from None
        except OSError:
            raise FetchError(UNREACHABLE) from None
        if peer_uid(conn) != expected_uid:
            raise FetchError(WRONG_PEER)
        if request is not None:
            try:
                conn.sendall(request)
                conn.shutdown(socket.SHUT_WR)
            except TimeoutError:
                raise FetchError(TIMEOUT, sent=True) from None
            except OSError:
                raise FetchError(UNREACHABLE, sent=True) from None
        sent = request is not None
        received = bytearray()
        while True:
            left = deadline - clock()
            if left <= 0:
                raise FetchError(TIMEOUT, sent)
            conn.settimeout(left)
            try:
                chunk = conn.recv(max_bytes + 1 - len(received))
            except TimeoutError:
                raise FetchError(TIMEOUT, sent) from None
            except OSError:
                raise FetchError(UNREACHABLE, sent) from None
            if not chunk:
                break
            received += chunk
            if len(received) > max_bytes:
                raise FetchError(TOO_LARGE, sent)
    try:
        return received.decode("utf-8")
    except UnicodeDecodeError:
        raise FetchError(NOT_TEXT, sent) from None
