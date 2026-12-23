"""The API's half of a broker key change (docs/broker-keys.md): POST /broker/key on the live socket
of the site's page is handed to the credentials worker over its Unix socket, and the worker's
answer handed back in words the page knows.

The API decides nothing here. It cannot read the sealed key, and the worker checks the grant
itself. One request goes out at most once: the grant is spent by it, so after a lost answer the
page reads what came of it, with the read grant it got beside the first.

The wire format of the worker's socket is defined here for both ends (broker/keysocket.py).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from tickr.api import authsocket
from tickr.api.brokergrant import Action
from tickr.api.contract import (
    BrokerChangeKind,
    BrokerKeyAnswerV1,
    BrokerKeyAttemptState,
    BrokerKeyAttemptV1,
    BrokerKeyCause,
    BrokerKeyCauseV1,
    BrokerKeyChoiceV1,
    ContractError,
    parse_json,
    parse_time,
)

ROUTE = "/broker/key"
REQUEST_FORMAT = "tickr-broker-key-request-v1"
ANSWER_FORMAT = "tickr-broker-key-answer-v1"
COMMON = frozenset({"action", "grant"})  # in every request
FIELDS = {Action.CREATE: frozenset({"envelope"}), Action.READ: frozenset[str](),
          Action.SELECT: frozenset({"handle"}), Action.REMOVE: frozenset[str]()}
NOT_SENT = "the broker keys service cannot be reached; nothing was sent"
NO_ANSWER = "the broker keys service did not answer; read what came of the request"

# The worker's causes the owner can act on; any other is OTHER, with its text.
_CAUSES = {
    "the broker refused the key": BrokerKeyCause.KEY_REFUSED,
    "the app key or the app secret is empty": BrokerKeyCause.KEY_MALFORMED,
    "the app key or the app secret has a character no key has": BrokerKeyCause.KEY_MALFORMED,
    "the key reaches no account the bot can trade": BrokerKeyCause.NO_ACCOUNT,
    "not approved in the broker app in time": BrokerKeyCause.NOT_APPROVED,
    "no account was chosen in time": BrokerKeyCause.NOT_CHOSEN,
    "replaced by a newer request": BrokerKeyCause.REPLACED,
    "a newer attempt replaced this one": BrokerKeyCause.REPLACED,
    "no such attempt": BrokerKeyCause.REPLACED,
    "the broker did not answer; try again": BrokerKeyCause.BROKER_SILENT,
    "the broker check failed": BrokerKeyCause.BROKER_SILENT,
    "approved, but the broker gave no account list in time": BrokerKeyCause.BROKER_SILENT,
    "the active key changed since the owner looked": BrokerKeyCause.KEY_CHANGED,
    "the active key changed since this attempt started": BrokerKeyCause.KEY_CHANGED,
    "no key is connected": BrokerKeyCause.KEY_CHANGED,
    "the grant has expired; ask again": BrokerKeyCause.CONFIRM_AGAIN,
    "the grant was already used": BrokerKeyCause.CONFIRM_AGAIN,
    "the grant is for another envelope": BrokerKeyCause.CONFIRM_AGAIN,
}
_UNDER_WAY = "another key change is under way ("  # followed by which one
_OTHER_STEP = "the grant is not for "  # followed by the action; a new passkey check cures it


class RelayFailed(Exception):
    """No answer to hand back. `sent`: the worker may have carried the request out."""

    def __init__(self, cause: str, sent: bool) -> None:
        super().__init__(cause)
        self.cause = cause
        self.sent = sent


class BadKeyRequest(Exception):
    """The body is no step of a key change; `cause` is our own sentence about it."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


@dataclass(frozen=True)
class RelaySettings:
    """Where the workers' sockets are and what bounds a request (`[broker_keys]`)."""

    folder: Path
    environments: frozenset[str]  # those with keys from the site, each with a socket
    peer: authsocket.Source  # the worker's uid, the time and the size of an answer; no path
    max_request_bytes: int


def relay(settings: RelaySettings, body: Mapping[str, Any]) -> BrokerKeyAnswerV1:
    """Send the page's request once; the worker's answer. Raises BadKeyRequest, RelayFailed."""
    source, request = _request(settings, body)
    try:
        text = authsocket.exchange(source, json.dumps(request).encode("utf-8"))
    except authsocket.FetchError as failed:
        raise RelayFailed(NO_ANSWER if failed.sent else NOT_SENT, failed.sent) from None
    try:
        return _answer(parse_json(text))
    except (ContractError, KeyError, TypeError, ValueError):  # never the text itself
        raise RelayFailed(NO_ANSWER, True) from None


def _request(settings: RelaySettings,
             body: Mapping[str, Any]) -> tuple[authsocket.Source, dict[str, str]]:
    environment = body.get("environment")
    if not isinstance(environment, str) or environment not in settings.environments:
        raise BadKeyRequest("environment must name one whose broker key is entered on the site")
    fields = {name: value for name, value in body.items()
              if name != "environment" and isinstance(value, str)}
    try:
        needed = COMMON | FIELDS[Action(fields.get("action", ""))]
    except ValueError:
        raise BadKeyRequest("action must be create, read, select or remove") from None
    if set(fields) != needed or len(body) != len(needed) + 1:
        raise BadKeyRequest(f"{fields['action']} takes environment, "
                            f"{', '.join(sorted(needed))}, each a string")
    source = replace(settings.peer, path=settings.folder / f"{environment}.sock")
    return source, {"format": REQUEST_FORMAT, **fields}


def _answer(answer: Any) -> BrokerKeyAnswerV1:
    if answer["format"] != ANSWER_FORMAT:
        raise ValueError("another format")
    refused, attempt = answer.get("refused"), answer.get("attempt")
    generation, pending = answer.get("generation"), answer.get("pending")
    if generation is not None and type(generation) is not int:
        raise ValueError("generation")
    return BrokerKeyAnswerV1(None if refused is None else _cause(refused),
                             None if attempt is None else _attempt(attempt), generation,
                             None if pending is None else BrokerChangeKind(pending))


def _attempt(row: Any) -> BrokerKeyAttemptV1:
    return BrokerKeyAttemptV1(
        _text(row["id"]), BrokerKeyAttemptState(row["state"]), _text(row["key_last4"]),
        None if row["cause"] is None else _cause(row["cause"]), parse_time(row["deadline"]),
        tuple(BrokerKeyChoiceV1(_text(c["handle"]), _text(c["label"])) for c in row["choices"]))


def _cause(value: Any) -> BrokerKeyCauseV1:
    text = _text(value)
    if text.startswith(_UNDER_WAY):
        return BrokerKeyCauseV1(BrokerKeyCause.CHANGE_UNDER_WAY, text)
    if text.startswith(_OTHER_STEP):
        return BrokerKeyCauseV1(BrokerKeyCause.CONFIRM_AGAIN, text)
    return BrokerKeyCauseV1(_CAUSES.get(text, BrokerKeyCause.OTHER), text)


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("not text")
    return value
