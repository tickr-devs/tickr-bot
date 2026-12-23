"""How a key the owner just entered is checked with Webull (`enrollment.Validator`): a token,
which in an environment with token checking the owner approves in the Webull app, then the
account list. Nothing here can place, cancel or replace an order.

The broker being busy or silent for a moment is no verdict on the key: `poll` says "pending",
or "listing" once the key is approved, and the attempt's own deadline ends the waiting. Only the
broker's refusal, or a token that turned invalid, ends it sooner. `begin` is asked once and says
so when it got no answer: the owner is still looking at the page and can press again.

The token stays in memory here and goes to the sealed store with the key. Not wired: no process
builds this.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from tickr.broker.base import BrokerError
from tickr.broker.enrollment import BrokerAccount, EnrollmentRefused, TokenState
from tickr.broker.webull.wire import TRADED_ACCOUNT_CLASS, account_rows

# The states a Webull access token has (docs/webull-facts.md).
TOKEN_NORMAL = "NORMAL"
TOKEN_WAITS = "PENDING"
TOKEN_ENDED = frozenset({"INVALID", "EXPIRED"})


class KeyRefused(Exception):
    """The broker does not accept this key."""


class CheckUnavailable(Exception):
    """No usable answer; the same question may be asked again."""


@dataclass(frozen=True)
class Token:
    value: str = field(repr=False)
    status: str


class Session(Protocol):
    """One candidate key's connection. Each call asks the broker once and raises `KeyRefused` or
    `CheckUnavailable`."""

    def token_needed(self) -> bool: ...

    def create_token(self) -> Token: ...

    def check_token(self, value: str) -> Token: ...

    def use_token(self, value: str) -> None:
        """Sign the next calls with this approved token; asks nothing."""
        ...

    def account_list(self) -> Any: ...


class WebullKeyCheck:
    """`enrollment.Validator` for one candidate."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self._token: Token | None = None  # None before `begin`, or when no token is needed
        self._approved = False
        self._accounts: tuple[BrokerAccount, ...] | None = None

    def begin(self) -> TokenState:
        try:
            if self._session.token_needed():
                self._take(self._session.create_token())
            else:
                self._approved = True
            return self._state()
        except KeyRefused:
            return TokenState.REFUSED
        except CheckUnavailable:
            raise EnrollmentRefused("the broker did not answer; try again") from None

    def poll(self) -> TokenState:
        try:
            if not self._approved and self._token is not None:
                self._take(self._session.check_token(self._token.value))
            return self._state()
        except KeyRefused:
            return TokenState.REFUSED
        except CheckUnavailable:  # from the token question: the owner's approval is still open
            return TokenState.PENDING

    def accounts(self) -> Sequence[BrokerAccount]:
        return self._accounts or ()

    def token(self) -> str | None:
        return None if self._token is None else self._token.value

    def _take(self, token: Token) -> None:
        if token.status not in TOKEN_ENDED | {TOKEN_NORMAL, TOKEN_WAITS}:
            raise EnrollmentRefused("the broker gave the token a state Tickr does not know")
        self._token = token
        if token.status == TOKEN_NORMAL:
            self._session.use_token(token.value)
            self._approved = True

    def _state(self) -> TokenState:
        """Approved only once the accounts are read too, so a list that did not come is asked for
        again by the next `poll` instead of ending the attempt."""
        if self._token is not None and self._token.status in TOKEN_ENDED:
            return TokenState.REFUSED
        if not self._approved:
            return TokenState.PENDING
        if self._accounts is None:
            try:
                rows = account_rows(self._session.account_list())
            except (CheckUnavailable, BrokerError):  # no answer, or not an account list
                return TokenState.LISTING
            self._accounts = tuple(
                BrokerAccount(row.account_id, row.number, row.label or row.account_class,
                              tradable=row.account_class == TRADED_ACCOUNT_CLASS)
                for row in rows)
        return TokenState.APPROVED
