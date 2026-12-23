"""Serves the authority snapshot (`sync.snapshot`) to the trading API on a Unix socket: the
transport the API's reconciliation pulls from (tickr/api/authsocket.py there). Off while
`[sync] enabled` is false: no socket is made.

The socket is `[sync] socket_dir`/`socket_file`, made and guarded as `tickr.localsocket` says:
it answers only `[sync] reader_uid` (the API's account) and belongs to `[sync] reader_gid`. Its
folder is mounted read-only into the API's container only, so only the API can reach it and
nothing but this service can put a socket there. Nothing is ever read from a snapshot
connection: the accepted peer gets one compact JSON document and the connection ends, bounded by
`[sync] answer_timeout_seconds`.

Enrollment (`EnrollServer`, only while `[sync] enrollment_enabled`) has its own socket,
`[sync] enroll_socket_file` in the same folder, made and checked the same way, so no snapshot
read can ever enroll. There the accepted peer sends one request, {"format", "deployment",
"recipient"}, at most `[sync] max_request_bytes` and closes its side; it must name this
deployment (`[sync] deployment`, refused while "none") and recipient (`[sync] recipient`). The
answer is `sync.enroll`'s document, or {"format", "refused": cause}. The claim is committed
before the answer is sent, so a lost answer never yields a second enrollment.
"""

from __future__ import annotations

import socket
import sys
from collections.abc import Callable
from datetime import UTC, datetime

from tickr.auth.config import NO_DEPLOYMENT as DEPLOYMENT_NONE
from tickr.auth.config import SyncConfig
from tickr.auth.store import Store
from tickr.auth.sync import ENROLLMENT_FORMAT, AlreadyEnrolled, enroll, snapshot
from tickr.localsocket import LocalServer

ENROLL_REQUEST_FORMAT = "tickr-auth-enroll-request-v1"  # protocol constant of a request
REQUEST_FIELDS = frozenset({"format", "deployment", "recipient"})

# Causes an enrollment request is refused with (never with request data).
BAD_REQUEST = "bad_request"  # not one bounded JSON object of the request format
NO_DEPLOYMENT = "no_deployment"  # [sync] deployment is "none": no deployment id installed
WRONG_DEPLOYMENT = "wrong_deployment"
WRONG_RECIPIENT = "wrong_recipient"
ALREADY_ENROLLED = "already_enrolled"


class SnapshotServer(LocalServer[SyncConfig]):
    """Answers the API's snapshot requests."""

    thread_name = "auth-sync"
    log_name = "auth sync"

    def __init__(self, rules: SyncConfig, store: Store,
                 log: Callable[[str], None] = sys.stderr.write,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        super().__init__(rules, log)
        self.store = store
        self._now = now

    def socket_file(self) -> str:
        return self.rules.socket_file

    def answer(self, conn: socket.socket) -> None:
        """The snapshot; nothing is read."""
        self._send(conn, snapshot(self.store, self._now()), "snapshot")


class EnrollServer(SnapshotServer):
    """The enrollment socket: one explicit request, one claim (`sync.enroll`)."""

    thread_name = "auth-enroll"

    def socket_file(self) -> str:
        return self.rules.enroll_socket_file

    def answer(self, conn: socket.socket) -> None:
        cause = self._check(self._request(conn))
        # The answer gets its own full bound, however late the request completed.
        conn.settimeout(self.rules.answer_timeout_seconds)
        if cause is None:
            try:
                document = enroll(self.store, self.rules.deployment, self.rules.recipient,
                                  self._now())
            except AlreadyEnrolled:
                cause = ALREADY_ENROLLED
            else:
                self._log(f"auth sync: enrollment of {self.rules.recipient} claimed\n")
                self._send(conn, document, "enrollment")
                return
        self._log(f"auth sync: enrollment refused ({cause})\n")
        self._send(conn, {"format": ENROLLMENT_FORMAT, "refused": cause}, "refusal")

    def _check(self, request: dict[str, object] | None) -> str | None:
        if request is None or set(request) != REQUEST_FIELDS \
                or request["format"] != ENROLL_REQUEST_FORMAT \
                or not isinstance(request["deployment"], str) \
                or not isinstance(request["recipient"], str):
            return BAD_REQUEST
        if self.rules.deployment == DEPLOYMENT_NONE:
            return NO_DEPLOYMENT
        if request["deployment"] != self.rules.deployment:
            return WRONG_DEPLOYMENT
        if request["recipient"] != self.rules.recipient:
            return WRONG_RECIPIENT
        return None
