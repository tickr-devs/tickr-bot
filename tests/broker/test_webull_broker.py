"""WebullBroker over a scripted transport: error mapping, one-send rule, budget."""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal as D
from typing import Any

import pytest

from tickr.broker.base import (
    Broker,
    BrokerCapabilities,
    BrokerError,
    OrderNotFound,
    OutcomeUnknown,
    RateLimited,
    Refused,
    ReplaceAck,
)
from tickr.broker.budget import BudgetExhausted, RequestBudget, RouteLimit
from tickr.broker.webull import (
    GATE_CLOSED,
    BrokerReadFailed,
    MalformedResponse,
    Route,
    TransportFailure,
    WebullBroker,
    WireResponse,
    build_order_body,
    to_decimal,
)
from tickr.config import GateResult
from tickr.types import (
    ComboRole,
    OrderRequest,
    OrderType,
    Side,
    TimeInForce,
    TradingSession,
)

MAX_CID = 32
CAPABILITIES = BrokerCapabilities("Webull", MAX_CID, D("0.01"), True)
OWN = "ACCOUNT-UNDER-TEST"


class ScriptedTransport:
    def __init__(self, *responses: WireResponse | Exception) -> None:
        self.responses: deque[WireResponse | Exception] = deque(responses)
        self.sent: list[tuple[Route, dict[str, Any]]] = []

    def send(self, route: Route, params: dict[str, Any]) -> WireResponse:
        self.sent.append((route, dict(params)))
        item = self.responses.popleft()
        if isinstance(item, Exception):
            raise item
        return item

    def is_own_account(self, account_id: str) -> bool:
        return account_id == OWN


DEFAULT_LIMIT = RouteLimit(30, 60, 60)


OPEN_GATE = GateResult(True, "test: open")
PREFIXES = ("ap-", "probe-")


# Wall clock of the scripted broker: after the close of the recorded trade day (2026-11-16).
WALL = datetime(2026, 11, 16, 21, 30, tzinfo=UTC)


def broker(*responses, limit=DEFAULT_LIMIT, max_pages=3, fill_pages=3, gate=OPEN_GATE,
           wall=WALL):
    transport = ScriptedTransport(*responses)
    budget = RequestBudget(limit, clock=lambda: 0.0)
    b = WebullBroker(transport, budget, max_pages, CAPABILITIES, PREFIXES, lambda _protective: gate,
                     history_max_pages=max_pages, history_fill_max_pages=fill_pages,
                     cash_activities_max_pages=max_pages, wall=lambda: wall)
    return b, transport, budget


def err(status: int, code: str, message: str = "") -> WireResponse:
    return WireResponse(status, {"error_code": code, "message": message})


def limit_buy(cid="ap-1", qty="1", price="10.01") -> OrderRequest:
    return OrderRequest(cid, "AAPL", Side.BUY, OrderType.LIMIT, D(qty), TimeInForce.DAY,
                        TradingSession.REGULAR, limit_price=D(price))


NON_TRADING = err(417, "OPENAPI_CAN_NOT_TRADING_FOR_NON_TRADING_HOURS", "non trading hours")
NOT_PRESENT = err(417, "OPENAPI_PARAM_ERR", "Order not present")
THROTTLED = err(429, "TOO_MANY_REQUESTS")


def test_satisfies_protocol():
    b: Broker = broker()[0]
    assert b


# -- place ------------------------------------------------------------------------------------


def test_place_ack():
    b, t, _ = broker(WireResponse(200, {"client_order_id": "ap-1", "order_id": "X9"}))
    ack = b.place(limit_buy())
    assert (ack.client_order_id, ack.broker_order_id) == ("ap-1", "X9")
    route, params = t.sent[0]
    assert route is Route.PLACE and len(t.sent) == 1
    order = params["new_orders"][0]
    assert order["limit_price"] == "10.01" and order["quantity"] == "1"
    assert "account_id" not in params  # only the SDK transport knows it


@pytest.mark.parametrize(
    "outcome",
    [
        TransportFailure("SDK.HttpError"),
        THROTTLED,
        err(500, "INTERNAL_ERROR"),
        err(417, "OPENAPI_PARAM_ERR", "something else"),
        WireResponse(200, {"order_id": "X9"}),  # ack without our id
        WireResponse(200, {"client_order_id": "ap-OTHER"}),
    ],
)
def test_place_doubt_is_outcome_unknown_and_never_resent(outcome):
    b, t, _ = broker(outcome)
    with pytest.raises(OutcomeUnknown):
        b.place(limit_buy())
    assert len(t.sent) == 1


def stop_only_combo() -> list[tuple[ComboRole, OrderRequest]]:
    stop = OrderRequest("ap-2", "AAPL", Side.SELL, OrderType.STOP_LOSS, D(1), TimeInForce.DAY,
                        TradingSession.REGULAR, stop_price=D("9.81"))
    return [(ComboRole.MASTER, limit_buy()), (ComboRole.STOP_LOSS, stop)]


def test_combo_ack_is_the_combo_ids_shape_of_probe_f8():
    """Probe F8 (2026-11-17): a combo place answers `{client_combo_order_id, combo_order_id}`;
    it names no leg, so the MASTER's broker id is left to Detail."""
    b, t, _ = broker(WireResponse(200, {"client_combo_order_id": "ap-c", "combo_order_id": "C7"}))
    ack = b.place_combo("ap-c", stop_only_combo())
    assert (ack.client_order_id, ack.broker_order_id) == ("ap-1", None)
    route, params = t.sent[0]
    assert route is Route.PLACE and len(t.sent) == 1
    assert params["client_combo_order_id"] == "ap-c"
    assert [o["combo_type"] for o in params["new_orders"]] == ["MASTER", "STOP_LOSS"]


@pytest.mark.parametrize("body", [
    {"client_combo_order_id": "other", "combo_order_id": "C7"},
    {"client_combo_order_id": "ap-c", "combo_order_id": " "},
    {"client_combo_order_id": "ap-c"},
    {"client_combo_order_id": "ap-c", "combo_order_id": "C7", "error_code": "X"},
    {"client_order_id": "ap-1", "order_id": "X9"},
    [],
])
def test_any_other_combo_ack_is_outcome_unknown_and_never_resent(body):
    b, t, _ = broker(WireResponse(200, body))
    with pytest.raises(OutcomeUnknown):
        b.place_combo("ap-c", stop_only_combo())
    assert len(t.sent) == 1


def test_place_non_trading_hours_is_refused():
    b, t, _ = broker(NON_TRADING)
    with pytest.raises(Refused) as exc:
        b.place(limit_buy())
    assert exc.value.code == "OPENAPI_CAN_NOT_TRADING_FOR_NON_TRADING_HOURS"


def test_place_429_pauses_the_route():
    b, t, budget = broker(THROTTLED)
    with pytest.raises(OutcomeUnknown):
        b.place(limit_buy())
    with pytest.raises(BudgetExhausted):
        b.place(limit_buy("ap-2"))
    assert len(t.sent) == 1
    assert budget.usage(Route.PLACE.path).paused_for_seconds > 0


def test_place_refused_by_budget_sends_nothing():
    b, t, _ = broker(limit=RouteLimit(1, 60, 60))
    b._budget.take(Route.PLACE.path)
    with pytest.raises(RateLimited):
        b.place(limit_buy())
    assert t.sent == []


@pytest.mark.parametrize(
    "request_, code",
    [
        (limit_buy(cid="x" * (MAX_CID + 1)), "LOCAL_CLIENT_ORDER_ID"),
        (limit_buy(cid=""), "LOCAL_CLIENT_ORDER_ID"),
        (limit_buy(qty="0"), "LOCAL_QUANTITY"),
        (limit_buy(qty="1.5"), "LOCAL_QUANTITY"),
        (limit_buy(price="0"), "LOCAL_PRICE"),
        (OrderRequest("ap-1", "AAPL", Side.SELL, OrderType.STOP_LOSS, D(1), TimeInForce.DAY,
                      TradingSession.REGULAR), "LOCAL_STOP_PRICE"),
        (OrderRequest("ap-1", "AAPL", Side.SELL, OrderType.MARKET, D(1), TimeInForce.DAY,
                      TradingSession.REGULAR, limit_price=D(1)), "LOCAL_LIMIT_PRICE"),
    ],
)
def test_invalid_requests_refused_locally(request_, code):
    b, t, _ = broker()
    with pytest.raises(Refused) as exc:
        b.place(request_)
    assert exc.value.code == code
    assert t.sent == []


def test_stop_body():
    body = build_order_body(
        OrderRequest("ap-s", "AAPL", Side.SELL, OrderType.STOP_LOSS, D("3"), TimeInForce.DAY,
                     TradingSession.REGULAR, stop_price=D("9.80")),
        MAX_CID,
    )
    assert body["order_type"] == "STOP_LOSS" and body["stop_price"] == "9.80"
    assert "limit_price" not in body
    assert body["combo_type"] == "NORMAL" and body["market"] == "US"


# -- cancel -----------------------------------------------------------------------------------


def test_cancel_ok_and_errors():
    b, t, _ = broker(WireResponse(200, {"client_order_id": "ap-1"}), NOT_PRESENT, NON_TRADING,
                     TransportFailure("SDK.HttpError"), err(500, "INTERNAL_ERROR"))
    b.cancel("ap-1")
    with pytest.raises(OrderNotFound):
        b.cancel("ap-1")
    for _ in range(3):  # no proven cancel refusal: every other answer is resolved by Detail
        with pytest.raises(OutcomeUnknown):
            b.cancel("ap-1")
    assert len(t.sent) == 5


# -- replace (probe F5) -----------------------------------------------------------------------


def test_replace_stop_body_and_ack():
    b, t, budget = broker(WireResponse(200, {"client_order_id": "ap-1", "order_id": "X9"}),
                          WireResponse(200, None))
    assert b.replace_stop_price("ap-1", D(1), D("9.90")) == ReplaceAck("ap-1", "X9")
    route, params = t.sent[0]
    assert route is Route.REPLACE and route.path == "/trading/orders/replace"
    assert params == {"modify_orders": [
        {"client_order_id": "ap-1", "quantity": "1", "stop_price": "9.90"}]}
    assert budget.usage(Route.REPLACE.path).used == 1
    assert b.replace_stop_price("ap-1", D(1), D("9.95")) == ReplaceAck(None, None)


@pytest.mark.parametrize(
    "outcome",
    [
        TransportFailure("SDK.HttpError"),  # timeout after send
        THROTTLED,
        NON_TRADING,  # no replace refusal code is proven
        err(500, "INTERNAL_ERROR"),
        WireResponse(200, {"error_code": "X", "message": "under a success status"}),
    ],
)
def test_replace_doubt_is_outcome_unknown_and_never_resent(outcome):
    b, t, _ = broker(outcome)
    with pytest.raises(OutcomeUnknown):
        b.replace_stop_price("ap-1", D(1), D("9.90"))
    assert len(t.sent) == 1


def test_replace_not_present():
    b, _, _ = broker(NOT_PRESENT)
    with pytest.raises(OrderNotFound):
        b.replace_stop_price("ap-1", D(1), D("9.90"))


@pytest.mark.parametrize("cid, qty, price, code", [
    ("", "1", "9.90", "LOCAL_CLIENT_ORDER_ID"),
    ("x" * (MAX_CID + 1), "1", "9.90", "LOCAL_CLIENT_ORDER_ID"),
    ("ap-1", "1.5", "9.90", "LOCAL_QUANTITY"),
    ("ap-1", "1", "0", "LOCAL_PRICE"),
])
def test_replace_invalid_refused_locally(cid, qty, price, code):
    b, t, _ = broker()
    with pytest.raises(Refused) as exc:
        b.replace_stop_price(cid, D(qty), D(price))
    assert exc.value.code == code and t.sent == []


def test_replace_refused_by_budget_or_gate_sends_nothing():
    b, t, _ = broker(limit=RouteLimit(1, 60, 60))
    b._budget.take(Route.REPLACE.path)
    with pytest.raises(RateLimited):
        b.replace_stop_price("ap-1", D(1), D("9.90"))
    closed, t2, _ = broker(gate=GateResult(False, "closed"))
    with pytest.raises(Refused) as exc:
        closed.replace_stop_price("ap-1", D(1), D("9.90"))
    assert exc.value.code == GATE_CLOSED
    assert t.sent == [] and t2.sent == []


# -- reads ------------------------------------------------------------------------------------


def test_detail_not_present():
    b, _, _ = broker(NOT_PRESENT)
    with pytest.raises(OrderNotFound):
        b.order_detail("ap-404")


@pytest.mark.parametrize(
    "outcome, error",
    [
        (TransportFailure("SDK.HttpError"), BrokerReadFailed),
        (THROTTLED, RateLimited),
        (err(417, "OPENAPI_PARAM_ERR", "bad account"), BrokerReadFailed),
        (err(500, "INTERNAL_ERROR"), BrokerReadFailed),
    ],
)
def test_read_failures_are_typed(outcome, error):
    b, t, _ = broker(outcome)
    with pytest.raises(error):
        b.order_detail("ap-1")
    assert len(t.sent) == 1  # reads are not retried either


def test_a_failed_read_logs_the_brokers_code(caplog):
    b, _, _ = broker(err(403, "ACCOUNT_ACCESS_DENIED", "Invalid account"))
    with pytest.raises(BrokerReadFailed):
        b.positions()
    assert "POSITIONS read failed: http 403 ACCOUNT_ACCESS_DENIED" in caplog.text


def test_open_orders_pages_until_no_key():
    page1 = {"data": [], "pagination_key": "k2"}
    page2 = {"data": []}
    b, t, _ = broker(WireResponse(200, page1), WireResponse(200, page2))
    assert b.open_orders() == []
    assert t.sent[1][1] == {"pagination_key": "k2"}


def test_open_orders_refuses_repeated_cursor():
    page = WireResponse(200, {"data": [], "pagination_key": "k"})
    b, _, _ = broker(page, page, max_pages=3)
    with pytest.raises(BrokerReadFailed) as exc:
        b.open_orders()
    assert exc.value.code == "PAGINATION_REPEATED"


def test_open_orders_refuses_partial_list():
    pages = [WireResponse(200, {"data": [], "pagination_key": f"k{i}"}) for i in range(3)]
    b, _, _ = broker(*pages, max_pages=3)
    with pytest.raises(BrokerReadFailed):
        b.open_orders()


def test_account_present_only_for_own_id():
    b, _, _ = broker(
        WireResponse(200, [{"account_id": "SOMEONE"}, {"account_id": OWN}]),
        WireResponse(200, [{"account_id": "SOMEONE"}]),
    )
    assert b.account().account_present
    assert not b.account().account_present


def test_account_label_is_the_own_rows():
    b, _, _ = broker(
        WireResponse(200, [{"account_id": "SOMEONE", "account_label": "Crypto"},
                           {"account_id": OWN, "account_label": "Individual Margin"}]),
        WireResponse(200, [{"account_id": OWN}]),
    )
    assert b.account().label == "Individual Margin"
    assert b.account().label is None


def test_all_errors_are_broker_errors():
    for cls in (BrokerReadFailed, MalformedResponse, BudgetExhausted):
        assert issubclass(cls, BrokerError)


# -- numbers ----------------------------------------------------------------------------------


@pytest.mark.parametrize("value", [1.5, True, "abc", "", None, "NaN", "Infinity", [1]])
def test_to_decimal_refuses(value):
    with pytest.raises(MalformedResponse):
        to_decimal(value, "x")


def test_to_decimal_accepts():
    assert to_decimal("10.0100", "x") == D("10.01")
    assert to_decimal(3, "x") == D(3)
    assert to_decimal(D("0.0001"), "x") == D("0.0001")


# -- trading gate -----------------------------------------------------------------------------


def test_closed_gate_refuses_trading_requests_and_sends_nothing():
    closed = GateResult(False, "trading is disabled for this environment")
    b, t, budget = broker(WireResponse(200, {"data": []}), gate=closed)
    for call in (lambda: b.place(limit_buy()), lambda: b.cancel("ap-1")):
        with pytest.raises(Refused) as exc:
            call()
        assert exc.value.code == GATE_CLOSED
    assert t.sent == []
    assert budget.usage(Route.PLACE.path).used == 0
    assert b.open_orders() == []  # reads stay allowed


def test_the_gate_is_told_which_sends_only_protect():
    asked = []

    def gate(protective):
        asked.append(protective)
        return GateResult(False, "closed")

    b = WebullBroker(ScriptedTransport(), RequestBudget(DEFAULT_LIMIT, clock=lambda: 0.0), 3,
                     CAPABILITIES, PREFIXES, gate, history_max_pages=3,
                     history_fill_max_pages=3, cash_activities_max_pages=3)
    sell = replace(limit_buy(), side=Side.SELL)
    for call in (lambda: b.place(limit_buy()), lambda: b.place(sell), lambda: b.cancel("ap-1"),
                 lambda: b.replace_stop_price("ap-1", D("1"), D("9")),
                 lambda: b.place_combo("ap-c", [(ComboRole.MASTER, limit_buy())])):
        with pytest.raises(Refused):
            call()
    assert asked == [False, True, True, True, False]


def test_gate_is_asked_on_every_send():
    answers = [OPEN_GATE, GateResult(False, "authorization removed")]
    transport = ScriptedTransport(WireResponse(200, {"client_order_id": "ap-1", "order_id": "X"}))
    b = WebullBroker(transport, RequestBudget(DEFAULT_LIMIT, clock=lambda: 0.0), 3,
                     CAPABILITIES, PREFIXES, lambda _: answers.pop(0), history_max_pages=3,
                     history_fill_max_pages=3, cash_activities_max_pages=3)
    b.place(limit_buy())
    with pytest.raises(Refused):
        b.place(limit_buy("ap-2"))
    assert len(transport.sent) == 1


class RecordingFence:
    """Says what the adapter asked; refuses when told to."""

    def __init__(self, refuse=False):
        self.refuse, self.asked, self.read = refuse, [], []

    @contextmanager
    def admitting(self, kind, client_order_id, request, read):  # noqa: ARG002
        self.asked.append((kind.value, client_order_id))
        if self.refuse:
            raise Refused("live_off")
        yield

    @contextmanager
    def reading(self, client_order_id):
        self.read.append(client_order_id)
        yield []


def test_every_trading_request_passes_the_live_fence_first():
    def sends(b):
        return (lambda: b.place(limit_buy("ap-1")), lambda: b.cancel("ap-1"),
                lambda: b.replace_stop_price("ap-1", D("1"), D("9")))
    b, transport, _ = broker()
    b.fence = RecordingFence(refuse=True)
    for send in sends(b):
        with pytest.raises(Refused):
            send()
    with pytest.raises(Refused, match="LOCAL_COMBO"):
        b.place_combo("c1", [])
    assert transport.sent == []
    assert b.fence.asked == [("place", "ap-1"), ("cancel", "ap-1"), ("amend", "ap-1")]
    b, transport, _ = broker(NOT_PRESENT, NOT_PRESENT, NOT_PRESENT)
    b.fence = RecordingFence()
    for send in sends(b)[1:]:
        with pytest.raises(OrderNotFound):
            send()
    with pytest.raises(OrderNotFound):
        b.order_detail("ap-1")
    assert b.fence.read == ["ap-1"] and len(transport.sent) == 3
