"""The traded account: chosen from the App Key's account list at start and, when following
is on, again after a read refused for its account (a paper account's reset gives it a new id)."""

from __future__ import annotations

import logging
from collections import deque
from decimal import Decimal
from typing import Any

import pytest

from tickr.broker.base import BrokerCapabilities
from tickr.broker.budget import RequestBudget, RouteLimit
from tickr.broker.webull import (
    AdapterConfigError,
    BrokerReadFailed,
    MalformedResponse,
    Route,
    TransportFailure,
    WebullBroker,
    WireResponse,
)
from tickr.broker.webull.wire import (
    CHOSE_BY_CLASS,
    CHOSE_CONFIGURED,
    CHOSE_IN_USE,
    AccountTransport,
    choose_account,
    listed_accounts,
)
from tickr.config import GateResult

CAPABILITIES = BrokerCapabilities("Webull", 32, Decimal("0.01"), True)
PREFIXES = ("ap-", "probe-")
CONFIGURED = "CANARY-OLD-1100"
NEW = "CANARY-NEW-4410"
OTHER = "CANARY-OTHER-5520"
DENIED = WireResponse(403, {"error_code": "ACCOUNT_ACCESS_DENIED",
                            "message": "Invalid account or insufficient permissions."})


def accounts(*rows: tuple[str, str]) -> WireResponse:
    return WireResponse(200, [{"account_id": a, "account_class": c} for a, c in rows])


AFTER_RESET = accounts(("CANARY-CASH-1", "INDIVIDUAL_CASH"), ("CANARY-FUT-2", "FUTURES"),
                       (NEW, "INDIVIDUAL_MARGIN"), ("CANARY-CRYPTO-3", "CRYPTO"))
BEFORE_RESET = accounts(("CANARY-CASH-1", "INDIVIDUAL_CASH"), (CONFIGURED, "INDIVIDUAL_MARGIN"))


class AccountScript:
    """A scripted transport that, like SdkTransport, names a chosen account."""

    def __init__(self, *responses: WireResponse | Exception) -> None:
        self.responses: deque[WireResponse | Exception] = deque(responses)
        self.sent: list[tuple[Route, str]] = []
        self.configured_account = CONFIGURED
        self.account_id = CONFIGURED

    def send(self, route: Route, params: dict[str, Any]) -> WireResponse:
        self.sent.append((route, self.account_id))
        item = self.responses.popleft()
        if isinstance(item, Exception):
            raise item
        return item

    def is_own_account(self, account_id: str) -> bool:
        return account_id == self.account_id

    def use_account(self, account_id: str) -> None:
        self.account_id = account_id

    def lists(self) -> int:
        return sum(route is Route.ACCOUNTS for route, _ in self.sent)


def broker(*responses, follow=True, limits=None):
    clock = [1000.0]
    transport = AccountScript(*responses)
    budget = RequestBudget(RouteLimit(30, 60, 60), limits, clock=lambda: clock[0])
    b = WebullBroker(transport, budget, 3, CAPABILITIES, PREFIXES,
                     lambda _protective: GateResult(True, "test: open"), clock=lambda: clock[0],
                     history_max_pages=3, history_fill_max_pages=3, cash_activities_max_pages=3,
                     follow_account_class=follow, account_relist_seconds=60.0)
    return b, transport, clock


def test_the_scripted_transport_is_an_account_transport():
    assert isinstance(AccountScript(), AccountTransport)


def test_choice_order():
    listed = [("A", "INDIVIDUAL_CASH"), ("B", "INDIVIDUAL_MARGIN"), ("C", "FUTURES")]
    assert choose_account(listed, "C", "A", True) == ("C", CHOSE_IN_USE)
    assert choose_account(listed, "X", "A", True) == ("A", CHOSE_CONFIGURED)
    assert choose_account(listed, "X", "Y", True) == ("B", CHOSE_BY_CLASS)
    assert choose_account(listed, "X", "Y", False) is None
    assert choose_account([("A", "INDIVIDUAL_CASH")], "X", "X", True) is None
    assert choose_account([("B", "INDIVIDUAL_MARGIN"), ("D", "INDIVIDUAL_MARGIN")],
                          "X", "X", True) is None


def test_an_account_row_without_an_id_is_malformed():
    assert listed_accounts({"data": [{"account_id": "A"}]}) == [("A", "")]
    with pytest.raises(MalformedResponse):
        listed_accounts([{"account_class": "INDIVIDUAL_MARGIN"}])


@pytest.mark.parametrize("follow", [True, False])
def test_a_listed_configured_account_stays(follow):
    b, t, _ = broker(BEFORE_RESET, follow=follow)
    b.resolve_account()
    assert t.account_id == CONFIGURED and b.traded_account() == CONFIGURED


def test_after_a_reset_the_one_margin_account_is_traded_and_never_logged(caplog):
    caplog.set_level(logging.DEBUG)
    b, t, _ = broker(AFTER_RESET, WireResponse(200, []))
    b.resolve_account()
    assert b.positions() == [] and t.sent[-1] == (Route.POSITIONS, NEW)
    assert "its one INDIVIDUAL_MARGIN account" in caplog.text
    assert NEW not in caplog.text and CONFIGURED not in caplog.text


def test_without_following_an_unlisted_configured_account_refuses_the_start():
    b, t, _ = broker(AFTER_RESET, follow=False)
    with pytest.raises(AdapterConfigError, match="not listed for this App Key"):
        b.resolve_account()
    assert t.account_id == CONFIGURED


def test_two_margin_accounts_refuse_the_start():
    b, t, _ = broker(accounts((NEW, "INDIVIDUAL_MARGIN"), (OTHER, "INDIVIDUAL_MARGIN")))
    with pytest.raises(AdapterConfigError, match="not exactly one INDIVIDUAL_MARGIN"):
        b.resolve_account()
    assert t.account_id == CONFIGURED


@pytest.mark.parametrize("answer", [WireResponse(500, {"error_code": "INTERNAL_ERROR"}),
                                    WireResponse(200, {"data": "nothing"}),
                                    TransportFailure("SDK.HttpError")])
def test_an_unreadable_list_keeps_the_configured_account(answer):
    b, t, _ = broker(answer)
    b.resolve_account()
    assert t.account_id == CONFIGURED


def test_a_denied_read_re_reads_the_list_at_most_once_per_bound():
    b, t, clock = broker(BEFORE_RESET, DENIED, DENIED, AFTER_RESET, WireResponse(200, []),
                         DENIED, BEFORE_RESET)
    b.resolve_account()
    with pytest.raises(BrokerReadFailed):
        b.positions()  # within the bound: no re-read
    assert t.lists() == 1
    clock[0] += 60
    with pytest.raises(BrokerReadFailed):
        b.open_orders()  # the denied read is never resent
    assert t.lists() == 2 and t.account_id == NEW
    assert b.positions() == [] and t.sent[-1] == (Route.POSITIONS, NEW)
    clock[0] += 60
    with pytest.raises(BrokerReadFailed):
        b.positions()
    assert t.lists() == 3 and t.account_id == CONFIGURED  # listed again: switched back


def test_switching_back_to_the_configured_account_says_so(caplog):
    b, t, clock = broker(AFTER_RESET, DENIED, BEFORE_RESET)
    b.resolve_account()
    clock[0] += 60
    with pytest.raises(BrokerReadFailed):
        b.positions()
    assert t.account_id == CONFIGURED
    assert "the configured account, listed again" in caplog.text


@pytest.mark.parametrize("answer", [accounts(("CANARY-CASH-1", "INDIVIDUAL_CASH")),
                                    TransportFailure("SDK.HttpError")])
def test_a_re_read_naming_nothing_to_trade_or_failing_keeps_the_account(answer):
    b, t, clock = broker(AFTER_RESET, DENIED, answer)
    b.resolve_account()
    clock[0] += 60
    with pytest.raises(BrokerReadFailed):
        b.positions()
    assert t.lists() == 2 and t.account_id == NEW


def test_without_following_a_denied_read_re_reads_nothing():
    b, t, clock = broker(BEFORE_RESET, DENIED, follow=False)
    b.resolve_account()
    clock[0] += 60
    with pytest.raises(BrokerReadFailed):
        b.positions()
    assert t.lists() == 1


def test_a_denied_read_before_the_start_choice_re_reads_nothing():
    b, t, clock = broker(DENIED)
    clock[0] += 600
    with pytest.raises(BrokerReadFailed):
        b.positions()
    assert t.lists() == 0


def test_a_full_accounts_window_sends_no_re_read():
    b, t, clock = broker(BEFORE_RESET, DENIED,
                         limits={Route.ACCOUNTS.path: RouteLimit(1, 600, 60)})
    b.resolve_account()
    clock[0] += 60
    with pytest.raises(BrokerReadFailed):
        b.positions()
    assert t.lists() == 1 and t.account_id == CONFIGURED


class Recorded:
    """A transport that cannot name another account (a recorded one)."""

    def send(self, route: Route, params: dict[str, Any]) -> WireResponse:
        raise AssertionError("nothing is sent")

    def is_own_account(self, account_id: str) -> bool:
        return account_id == CONFIGURED


def test_a_recorded_transport_has_no_account_to_choose():
    b = WebullBroker(Recorded(), RequestBudget(RouteLimit(30, 60, 60)), 3, CAPABILITIES,
                     PREFIXES, lambda _protective: GateResult(True, "test: open"),
                     history_max_pages=3, history_fill_max_pages=3, cash_activities_max_pages=3,
                     account_relist_seconds=60.0)
    assert b.traded_account() is None
    with pytest.raises(AdapterConfigError):
        b.resolve_account()
