"""Broker key enrollment: checking a candidate key and choosing its account, before anything
active changes.

The owner enters an app key and secret on the website; the website never keeps them. This
module holds one candidate per owner and environment in memory only (no plaintext reaches a
disk), checks it with a read-only `Validator` (token approval and account list, nothing that
places, cancels or replaces an order), and offers the reachable accounts as masked labels with
random one-use handles. Choosing a handle returns an `Activation`: the binding a separate
activation worker must verify before the key becomes the active one. Nothing here writes a
secret, swaps a token or touches the trading process; this module is not wired to any route.

Rules:
- One live attempt per owner and environment. A new attempt or a removal supersedes the old
  one, and a superseded attempt never changes state again, so a late approval in the broker
  app is ignored.
- A handle is accepted only from the latest attempt, while it is valid, once.
- The activation names the active generation the owner saw; a different one refuses it.
- Every refusal carries one cause; no secret, account id or SDK text is ever in a cause.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Protocol

from tickr.api.contract import ACCOUNT_MASK


class EnrollmentConfigError(Exception):
    """A duration, size or key given to the book is not usable."""


class EnrollmentRefused(Exception):
    """A request this module will not carry out; `cause` says why, in plain words."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


def one_line(text: str) -> bool:
    """Whether the bot's start can read `text` back from a NAME='value' line."""
    return bool(text) and text.isascii() and text.isprintable() and "'" not in text


@dataclass(frozen=True)
class Candidate:
    """A key as entered. repr shows neither part; only `digest` and `last4` leave this object."""

    app_key: str = field(repr=False)
    app_secret: str = field(repr=False)

    def __post_init__(self) -> None:
        if not self.app_key.strip() or not self.app_secret.strip():
            raise EnrollmentRefused("the app key or the app secret is empty")
        if not one_line(self.app_key) or not one_line(self.app_secret):
            raise EnrollmentRefused("the app key or the app secret has a character no key has")

    @property
    def digest(self) -> str:
        """Identifies this exact key pair without revealing it."""
        return hashlib.sha256(f"{self.app_key}\n{self.app_secret}".encode()).hexdigest()

    @property
    def last4(self) -> str:
        return self.app_key[-4:]


class TokenState(Enum):
    """What the validator knows about the candidate's access token."""

    PENDING = "pending"  # waiting for the owner to approve it in the broker app
    LISTING = "listing"  # approved, but the broker has not given the account list yet
    APPROVED = "approved"  # and the accounts are read
    REFUSED = "refused"  # the broker rejected the key or the token


@dataclass(frozen=True)
class BrokerAccount:
    """An account the candidate key reaches. `number` is the one the owner knows from the broker
    app (`account_id` is the API's own). `tradable` is False for one the bot may not use (for
    example a cash account)."""

    account_id: str = field(repr=False)
    number: str = field(repr=False)
    label: str
    tradable: bool


class Validator(Protocol):
    """Read-only access with a candidate key. Deliberately no order method of any kind."""

    def begin(self) -> TokenState:
        """Ask the broker for a token; PENDING means the owner must approve it."""
        ...

    def poll(self) -> TokenState:
        ...

    def accounts(self) -> Sequence[BrokerAccount]:
        """Only called after APPROVED."""
        ...

    def token(self) -> str | None:
        """The access token behind APPROVED, None where the broker checks none; called only
        then. The bot starts with it, so a key is confirmed in the broker app once."""
        ...


class AttemptState(Enum):
    PENDING = "pending"
    VALID = "valid"  # approved, accounts offered, waiting for a choice
    REFUSED = "refused"
    EXPIRED = "expired"
    SUPERSEDED = "superseded"  # a newer attempt or a removal replaced it
    SELECTED = "selected"  # an account was chosen; an Activation was handed out

    @property
    def final(self) -> bool:
        return self not in (AttemptState.PENDING, AttemptState.VALID)


@dataclass(frozen=True)
class Choice:
    """One account as the website may show it."""

    handle: str
    label: str  # "Margin · •••• 4821"


@dataclass(frozen=True)
class Activation:
    """What the activation worker must verify against the owner's own authorization before it
    makes this key the active one. Plaintext stays in `candidate`, never in repr."""

    owner: str
    environment: str
    attempt_id: str
    candidate_digest: str
    account_digest: str
    account_label: str  # the masked number, as GET /broker shows it ("••••4821")
    expected_generation: int | None  # the active generation the owner replaced; None = first key
    candidate: Candidate = field(repr=False)
    account_id: str = field(repr=False)
    token: str | None = field(repr=False)


@dataclass(frozen=True)
class AttemptView:
    """An attempt as the website may show it: no secret, no full account id."""

    attempt_id: str
    state: AttemptState
    key_last4: str
    cause: str | None
    choices: tuple[Choice, ...]
    deadline: datetime


@dataclass
class _Attempt:
    attempt_id: str
    owner: str
    environment: str
    key_last4: str
    candidate: Candidate | None  # dropped as soon as the attempt ends
    validator: Validator | None
    expected_generation: int | None
    deadline: datetime
    state: AttemptState = AttemptState.PENDING
    cause: str | None = None
    approved: bool = False  # in the broker app, or the broker asks for no approval
    handles: dict[str, BrokerAccount] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)

    def view(self) -> AttemptView:
        choices = tuple(Choice(h, self.labels[h]) for h in self.handles)
        return AttemptView(self.attempt_id, self.state, self.key_last4, self.cause,
                           choices, self.deadline)


def account_digest(key: bytes, owner: str, environment: str, account_id: str) -> str:
    """Identifies an account for one owner and environment. Keyed with a server-held secret,
    because a short account id alone could be found by trying them all."""
    message = f"{owner}\n{environment}\n{account_id}".encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def masked_label(account: BrokerAccount, shown: int) -> str:
    """The label plus the last `shown` characters of the number; refuses to show the whole number
    or nothing."""
    if not 0 < shown < len(account.number):
        raise EnrollmentRefused("the account number is too short to show masked")
    return f"{account.label} · {ACCOUNT_MASK} {account.number[-shown:]}"


class AttemptBook:
    """All enrollment attempts of this process, in memory.

    `validators` builds a read-only validator for a candidate; `active_generation(owner, env)`
    reads the generation that is active now (None: no key yet). Durations and sizes come from
    config through the caller: `pending_seconds` (how long the owner has to approve in the
    broker app), `choose_seconds` (how long accounts stay offered), `handle_bytes` (randomness
    of a handle and an attempt id), `shown_digits` (account number characters in a label);
    `digest_key` keys the account digest. Every public method holds one lock, so the book is
    safe under a threaded HTTP server; when a new attempt starts, ended attempts that were
    already replaced before it are forgotten."""

    def __init__(self, validators: Callable[[Candidate], Validator],
                 active_generation: Callable[[str, str], int | None], *,
                 pending_seconds: int, choose_seconds: int, handle_bytes: int,
                 shown_digits: int, digest_key: bytes) -> None:
        for name, value in (("pending_seconds", pending_seconds),
                            ("choose_seconds", choose_seconds),
                            ("handle_bytes", handle_bytes), ("shown_digits", shown_digits)):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise EnrollmentConfigError(f"{name} must be a positive whole number")
        if not digest_key:
            raise EnrollmentConfigError("digest_key is empty")
        self._lock = threading.Lock()
        self._digest_key = digest_key
        self._validators = validators
        self._active_generation = active_generation
        self._pending = timedelta(seconds=pending_seconds)
        self._choose = timedelta(seconds=choose_seconds)
        self._handle_bytes = handle_bytes
        self._shown = shown_digits
        self._attempts: dict[str, _Attempt] = {}
        self._latest: dict[tuple[str, str], str] = {}

    def create(self, owner: str, environment: str, candidate: Candidate,
               now: datetime) -> AttemptView:
        """Start checking `candidate`; supersedes any earlier attempt of this owner and env."""
        with self._lock:
            self._prune()
            self._supersede(owner, environment)
            attempt = _Attempt(
                attempt_id=secrets.token_urlsafe(self._handle_bytes), owner=owner,
                environment=environment, key_last4=candidate.last4, candidate=candidate,
                validator=None, expected_generation=self._active_generation(owner, environment),
                deadline=now + self._pending)
            self._attempts[attempt.attempt_id] = attempt
            self._latest[(owner, environment)] = attempt.attempt_id
            self._call(attempt, now, lambda: self._start(attempt, candidate))
            return attempt.view()

    def advance(self, attempt_id: str, now: datetime) -> AttemptView:
        """Poll a pending attempt once; expire attempts past their deadline."""
        with self._lock:
            return self._advance(attempt_id, now)

    def _advance(self, attempt_id: str, now: datetime) -> AttemptView:
        attempt = self._get(attempt_id)
        if attempt.state is AttemptState.PENDING:
            if now >= attempt.deadline:
                self._finish(attempt, AttemptState.EXPIRED, (
                    "approved, but the broker gave no account list in time" if attempt.approved
                    else "not approved in the broker app in time"))
            else:
                self._call(attempt, now, lambda: self._validator(attempt).poll())
        elif attempt.state is AttemptState.VALID and now >= attempt.deadline:
            self._finish(attempt, AttemptState.EXPIRED, "no account was chosen in time")
        return attempt.view()

    def select(self, owner: str, environment: str, attempt_id: str, handle: str,
               expected_generation: int | None, now: datetime) -> Activation:
        """Consume `handle` of the latest valid attempt and hand out its Activation, once."""
        with self._lock:
            return self._select(owner, environment, attempt_id, handle, expected_generation, now)

    def _select(self, owner: str, environment: str, attempt_id: str, handle: str,
                expected_generation: int | None, now: datetime) -> Activation:
        attempt = self._get(attempt_id)
        if (attempt.owner, attempt.environment) != (owner, environment):
            raise EnrollmentRefused("the attempt belongs to another owner or environment")
        if self._latest.get((owner, environment)) != attempt_id:
            raise EnrollmentRefused("a newer attempt replaced this one")
        self._advance(attempt_id, now)
        if attempt.state is not AttemptState.VALID:
            raise EnrollmentRefused(f"the attempt is {attempt.state.value}, not valid")
        account = attempt.handles.get(handle)
        if account is None:
            raise EnrollmentRefused("the chosen account is not one this attempt offered")
        if expected_generation != attempt.expected_generation \
                or expected_generation != self._active_generation(owner, environment):
            raise EnrollmentRefused("the active key changed since this attempt started")
        candidate = attempt.candidate
        if candidate is None:  # cannot happen: a VALID attempt keeps its candidate
            raise EnrollmentRefused("the attempt has no key any more")
        token = self._validator(attempt).token()
        label = ACCOUNT_MASK + account.number[-self._shown:]
        self._finish(attempt, AttemptState.SELECTED, None)
        return Activation(owner, environment, attempt_id, candidate.digest,
                          account_digest(self._digest_key, owner, environment, account.account_id),
                          label, attempt.expected_generation, candidate, account.account_id, token)

    def supersede(self, owner: str, environment: str) -> None:
        """End the current attempt of this owner and env (a new attempt or a removal)."""
        with self._lock:
            self._supersede(owner, environment)

    def _supersede(self, owner: str, environment: str) -> None:
        attempt_id = self._latest.pop((owner, environment), None)
        if attempt_id is not None:
            attempt = self._attempts[attempt_id]
            if not attempt.state.final:
                self._finish(attempt, AttemptState.SUPERSEDED, "replaced by a newer request")

    def latest(self, owner: str, environment: str) -> AttemptView | None:
        with self._lock:
            attempt_id = self._latest.get((owner, environment))
            return None if attempt_id is None else self._attempts[attempt_id].view()

    def _prune(self) -> None:
        latest = set(self._latest.values())
        for attempt_id in [a for a, t in self._attempts.items()
                           if t.state.final and a not in latest]:
            del self._attempts[attempt_id]

    def _start(self, attempt: _Attempt, candidate: Candidate) -> TokenState:
        attempt.validator = self._validators(candidate)
        return attempt.validator.begin()

    def _call(self, attempt: _Attempt, now: datetime, step: Callable[[], TokenState]) -> None:
        """Run one validator step. Any failure in it ends the attempt as refused with one plain
        cause: the validator's own text may carry provider detail and is never passed on."""
        try:
            self._apply(attempt, step(), now)
        except EnrollmentRefused as refused:
            self._finish(attempt, AttemptState.REFUSED, refused.cause)
        except Exception:  # noqa: BLE001 - every validator failure ends the attempt the same way
            self._finish(attempt, AttemptState.REFUSED, "the broker check failed")

    def _get(self, attempt_id: str) -> _Attempt:
        attempt = self._attempts.get(attempt_id)
        if attempt is None:
            raise EnrollmentRefused("no such attempt")
        return attempt

    @staticmethod
    def _validator(attempt: _Attempt) -> Validator:
        if attempt.validator is None:  # cannot happen: only running attempts are polled
            raise EnrollmentRefused("the attempt has ended")
        return attempt.validator

    def _apply(self, attempt: _Attempt, token: TokenState, now: datetime) -> None:
        attempt.approved = token in (TokenState.LISTING, TokenState.APPROVED)
        if token is TokenState.REFUSED:
            self._finish(attempt, AttemptState.REFUSED, "the broker refused the key")
        elif token is TokenState.APPROVED:
            usable = [a for a in self._validator(attempt).accounts() if a.tradable]
            if not usable:
                self._finish(attempt, AttemptState.REFUSED,
                             "the key reaches no account the bot can trade")
                return
            for account in usable:
                handle = secrets.token_urlsafe(self._handle_bytes)
                attempt.handles[handle] = account
                attempt.labels[handle] = masked_label(account, self._shown)
            attempt.state = AttemptState.VALID
            attempt.deadline = now + self._choose

    @staticmethod
    def _finish(attempt: _Attempt, state: AttemptState, cause: str | None) -> None:
        attempt.state = state
        attempt.cause = cause
        attempt.handles.clear()
        attempt.labels.clear()
        attempt.candidate = None
        attempt.validator = None
