"""The credentials worker's door: a Unix socket on which the API relays what the owner's page
sent (docs/broker-keys.md). `tickr.localsocket` makes the socket and answers only the API's
account; whoever that account is run by, a request does nothing without a broker grant, which
`KeyWorker` checks.

One request per connection, a JSON object with `format`, `action`, `grant` and what the action
needs (`FIELDS`). One answer:

- create: {"format", "attempt"}: the attempt as the page may show it;
- read: {"format", "attempt", "generation", "pending"}: the latest attempt, the committed key's
  generation and the change under way, each null when none;
- select: {"format", "generation"}: the key's generation, pending until the bot runs it;
- remove: {"format", "removing": true};
- anything refused: {"format", "refused": cause}. A cause is plain words from the worker, never
  a part of the request; a failure nobody foresaw has the one cause `FAILED`, and only its type
  is logged.

The API may lose an answer. It must not repeat the request: the grant is spent, and a read says
what came of it: a create by its attempt, a select or a remove by generation and pending.

`broker/keyprocess.py` runs it for an environment that names a `credential_state_file`; none
does yet.
"""

from __future__ import annotations

import socket
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from tickr.api.brokergrant import Action, BrokerGrantRefused
from tickr.broker.enrollment import AttemptView, EnrollmentRefused
from tickr.broker.keyentry import EnvelopeRefused
from tickr.broker.keystate import KeyStateRefused
from tickr.broker.keyworker import KeyWorker
from tickr.localsocket import LocalServer

REQUEST_FORMAT = "tickr-broker-key-request-v1"
ANSWER_FORMAT = "tickr-broker-key-answer-v1"
COMMON = frozenset({"format", "action", "grant"})  # in every request
FIELDS = {Action.CREATE: frozenset({"envelope"}), Action.READ: frozenset[str](),
          Action.SELECT: frozenset({"handle"}), Action.REMOVE: frozenset[str]()}
BAD_REQUEST = "the request is not one the worker knows"
FAILED = "the worker could not do this"
REFUSALS = (BrokerGrantRefused, EnvelopeRefused, EnrollmentRefused, KeyStateRefused)


@dataclass(frozen=True)
class KeySocketRules:
    """The socket's place, its one reader and its bounds; the caller builds it from config."""

    socket_dir: str
    socket_file: str
    reader_uid: int  # the API's account
    reader_gid: int
    answer_timeout_seconds: int
    backlog: int
    max_request_bytes: int


class KeyServer(LocalServer[KeySocketRules]):
    thread_name = "broker-keys"
    log_name = "broker keys"

    def __init__(self, rules: KeySocketRules, worker: KeyWorker,
                 log: Callable[[str], None] = sys.stderr.write,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        super().__init__(rules, log)
        self._worker = worker
        self._now = now

    def socket_file(self) -> str:
        return self.rules.socket_file

    def answer(self, conn: socket.socket) -> None:
        document = {"format": ANSWER_FORMAT, **self._reply(self._request(conn))}
        # The answer gets its own full bound, however long the request and the broker took.
        conn.settimeout(self.rules.answer_timeout_seconds)
        self._send(conn, document, "answer")

    def _reply(self, request: dict[str, object] | None) -> dict[str, object]:
        fields = _fields(request)
        if fields is None:
            return {"refused": BAD_REQUEST}
        try:
            return self._act(fields)
        except REFUSALS as refused:
            return {"refused": refused.cause}
        except Exception as exc:  # noqa: BLE001 - its text may hold broker or file detail
            self._log(f"{self.log_name}: {fields['action']} failed ({type(exc).__name__})\n")
            return {"refused": FAILED}

    def _act(self, fields: dict[str, str]) -> dict[str, object]:
        grant, now = fields["grant"], self._now()
        match Action(fields["action"]):
            case Action.CREATE:
                return {"attempt": _shown(self._worker.create(grant, fields["envelope"], now))}
            case Action.READ:
                found = self._worker.read(grant, now)
                return {"attempt": None if found.attempt is None else _shown(found.attempt),
                        "generation": found.generation, "pending": found.pending}
            case Action.SELECT:
                return {"generation": self._worker.select(grant, fields["handle"], now)}
            case Action.REMOVE:
                self._worker.remove(grant, now)
                return {"removing": True}


def _fields(request: dict[str, object] | None) -> dict[str, str] | None:
    """The request's fields if it is exactly one of the known requests, all of them text."""
    if request is None or request.get("format") != REQUEST_FORMAT:
        return None
    fields = {name: value for name, value in request.items() if isinstance(value, str)}
    try:
        needed = COMMON | FIELDS[Action(fields.get("action", ""))]
    except ValueError:
        return None
    return fields if set(request) == set(fields) == needed else None


def _shown(view: AttemptView) -> dict[str, object]:
    return {"id": view.attempt_id, "state": view.state.value, "key_last4": view.key_last4,
            "cause": view.cause, "deadline": view.deadline.isoformat(),
            "choices": [{"handle": c.handle, "label": c.label} for c in view.choices]}
