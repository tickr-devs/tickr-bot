"""Webull wire vocabulary, the transport boundary, the tolerant response readers and the order
bodies: everything that turns Webull JSON into typed results and back, with no I/O."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from tickr.broker.base import (
    AccountBalance,
    AccountSnapshot,
    Acknowledgement,
    BrokerError,
    BrokerFill,
    CashTrade,
    Refused,
    ReplaceAck,
)
from tickr.broker.status import map_status
from tickr.calendar import ny_date_of
from tickr.types import (
    OrderDetail,
    OrderRequest,
    OrderType,
    Position,
    Side,
    TradingSession,
)

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------------------------
# Protocol constants (Webull wire vocabulary, docs/webull-facts.md). Not tunables.
# --------------------------------------------------------------------------------------------

HTTP_OK_MIN = 200
HTTP_OK_MAX = 299
HTTP_TOO_MANY_REQUESTS = 429

CODE_NON_TRADING_HOURS = "OPENAPI_CAN_NOT_TRADING_FOR_NON_TRADING_HOURS"
CODE_PARAM_ERROR = "OPENAPI_PARAM_ERR"
CODE_INVALID_SYMBOL = "INVALID_SYMBOL"
GATE_CLOSED = "GATE_CLOSED"
MESSAGE_ORDER_NOT_PRESENT = "order not present"
# Webull's `support_trading_session` word for each TradingSession: CORE works in the regular
# session only, ALL in the pre-market, regular and post-market sessions.
SESSION_WORDS = {TradingSession.REGULAR: "CORE", TradingSession.EXTENDED: "ALL"}
# Instrument `category` of the tradability check's profile and trade-instrument reads: Webull's
# protocol value for US-listed stocks (common stocks and ADRs alike).
INSTRUMENT_CATEGORY = "US_STOCK"

# Error codes that prove a place request did NOT create an order (probe evidence only).
PLACE_REFUSAL_CODES = frozenset({CODE_NON_TRADING_HOURS})

# Fixed parts of a US equity order body accepted by the broker (probe 2026-10-12, 2026-11-04).
ORDER_COMBO_TYPE = "NORMAL"
ORDER_ENTRUST_TYPE = "QTY"
ORDER_INSTRUMENT_TYPE = "EQUITY"
ORDER_MARKET = "US"
# Trailing stop trigger, from the SDK v3 sample (probe T, 2026-11-17: accepted with PERCENTAGE).
ORDER_TRIGGER_PRICE_TYPE = "PRICE"

SDK_API_VERSION = "v3"
# The order history's window (probe H2b, 2026-11-17): `start_time` is refused unless
# `end_time` comes with it, and both must be UTC yyyy-MM-dd'T'HH:mm:ss.SSS'Z' (+0000 and epoch
# ms are refused); with both it lists only orders placed inside the window (it filters on the
# placing time), and the end may lie in the future (H2b edges, 2026-11-17).
HISTORY_START_PARAM = "start_time"
HISTORY_END_PARAM = "end_time"
MICROSECONDS_PER_MILLISECOND = 1000
SDK_LOGGER_PREFIX = "webull"
LOGGING_OFF = logging.CRITICAL + 1
SECONDS_PER_MINUTE = 60


class Route(Enum):
    """Webull routes this adapter uses: (HTTP method, path, mutates broker state)."""

    ACCOUNTS = ("GET", "/trading/accounts/list", False)
    BALANCE = ("GET", "/trading/assets/balances/get", False)
    HISTORY = ("GET", "/trading/orders/historical-orders/list", False)
    CASH_ACTIVITIES = ("GET", "/trading/activities/cash-activities/list", False)
    POSITIONS = ("GET", "/trading/assets/positions/list", False)
    OPEN_ORDERS = ("GET", "/trading/orders/open-orders/list", False)
    ORDER_DETAIL = ("GET", "/trading/orders/get", False)
    PLACE = ("POST", "/trading/orders/place", True)
    CANCEL = ("POST", "/trading/orders/cancel", True)
    REPLACE = ("POST", "/trading/orders/replace", True)
    PROFILES = ("GET", "/trading/instruments/stocks/profiles/list", False)
    # One instrument's `trade_policy` and `forbid_reason` (SDK `get_trade_instrument_detail`,
    # query `instrument_id` only, no account id); read only (backlog T8). Its body is UNPROVEN.
    TRADE_INSTRUMENT = ("GET", "/trade/instrument", False)

    @property
    def method(self) -> str:
        return self.value[0]

    @property
    def path(self) -> str:
        return self.value[1]

    @property
    def mutating(self) -> bool:
        return self.value[2]


# The account class the bot trades (account-list `account_class`): when the configured account
# is not listed (a paper account's reset gives it a new id), the one listed account of this
# class is traded instead.
TRADED_ACCOUNT_CLASS = "INDIVIDUAL_MARGIN"
# The error code of a request naming an account the App Key cannot use (HTTP 403): with
# `follow_account_class` on, the adapter then re-reads the account list
# (`WebullBroker._relist_if_due`).
ACCOUNT_DENIED_CODE = "ACCOUNT_ACCESS_DENIED"

# Routes that are not account-scoped: the transport never adds the account id to them.
ACCOUNT_FREE_ROUTES = frozenset({Route.ACCOUNTS, Route.PROFILES, Route.TRADE_INSTRUMENT})


# --------------------------------------------------------------------------------------------
# Errors specific to this adapter (all are BrokerError, so callers can catch the base).
# --------------------------------------------------------------------------------------------


class MalformedResponse(BrokerError):
    """A broker response lacked a required field or had an unparseable value."""


class BrokerReadFailed(BrokerError):
    """A read did not return usable data (transport failure or non-success HTTP status)."""

    def __init__(self, route: str, http_status: int | None, code: str | None) -> None:
        super().__init__(f"{route}: http_status={http_status} code={code}")
        self.route = route
        self.http_status = http_status
        self.code = code


class AdapterConfigError(BrokerError):
    """The adapter cannot be constructed safely (host not allowed, credential absent...)."""


@dataclass(frozen=True)
class UnreadableOrder:
    """A foreign order row outside our vocabulary (e.g. SHORT, TRAILING_STOP_LOSS_LIMIT)."""

    client_order_id: str
    symbol: str
    reason: str


class ForeignOrdersUnreadable(BrokerError):
    """Open orders were read completely, but some foreign rows could not be parsed.

    `orders` holds every readable row (our own included, so protection stays visible);
    `unreadable` lists the rest. The caller must treat them as foreign exposure."""

    def __init__(self, orders: list[OrderDetail], unreadable: list[UnreadableOrder]) -> None:
        super().__init__(f"{len(unreadable)} foreign open order(s) could not be read")
        self.orders = orders
        self.unreadable = unreadable


# --------------------------------------------------------------------------------------------
# Wire boundary
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class WireResponse:
    """HTTP status plus the parsed JSON body (numbers as Decimal). For non-success statuses
    the body is `{"error_code": ..., "message": ...}` as far as the broker supplied them."""

    status: int
    body: Any

    @property
    def ok(self) -> bool:
        return HTTP_OK_MIN <= self.status <= HTTP_OK_MAX

    @property
    def error_code(self) -> str | None:
        if isinstance(self.body, Mapping):
            code = self.body.get("error_code")
            return str(code) if code is not None else None
        return None

    @property
    def message(self) -> str:
        if isinstance(self.body, Mapping):
            return str(self.body.get("message") or "")
        return ""


class TransportFailure(Exception):
    """No HTTP response was received (connect error, timeout, TLS...). The request may or
    may not have reached the broker."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Transport(Protocol):
    def send(self, route: Route, params: Mapping[str, Any]) -> WireResponse:
        """Send one request exactly once. Raise TransportFailure if no response arrived."""
        ...

    def is_own_account(self, account_id: str) -> bool:
        """True if `account_id` is the account the requests name now (the configured one until
        an adapter chooses another). The value is never stored."""
        ...


@runtime_checkable
class AccountTransport(Transport, Protocol):
    """A transport whose account the adapter may choose from the App Key's account list."""

    @property
    def account_id(self) -> str: ...

    @property
    def configured_account(self) -> str: ...

    def use_account(self, account_id: str) -> None: ...


def listed_accounts(body: Any) -> list[tuple[str, str]]:
    """(account id, account class) of every row of an account-list body. A row without an id
    is malformed; a row without a class keeps an empty class (never chosen by class)."""
    listed = []
    for row in _unwrap_list(body, "accounts"):
        if not isinstance(row, Mapping) or not row.get("account_id"):
            raise MalformedResponse("accounts: a row without account_id")
        listed.append((str(row["account_id"]), str(row.get("account_class") or "")))
    return listed


@runtime_checkable
class HandleTransport(Protocol):
    """A transport that names each account by a keyed digest the operator may choose by."""

    def account_handle(self, account_id: str) -> str:
        """A keyed digest of `account_id` (64 lowercase hex), stable while the key is the
        same; never the id."""
        ...


@dataclass(frozen=True)
class ListedAccount:
    """One account-list row as the operator may see it; the id and number stay in repr-less
    fields and never leave the adapter (only the number's last four characters do)."""

    account_id: str = field(repr=False)
    number: str = field(repr=False)
    label: str
    account_class: str


def account_rows(body: Any) -> list[ListedAccount]:
    """Every row of an account-list body with its number, label and class (empty when the row
    has none: never traded by class). A row without an id is malformed."""
    rows = []
    for row in _unwrap_list(body, "accounts"):
        if not isinstance(row, Mapping) or not row.get("account_id"):
            raise MalformedResponse("accounts: a row without account_id")
        rows.append(ListedAccount(str(row["account_id"]), str(row.get("account_number") or ""),
                                  str(row.get("account_label") or ""),
                                  str(row.get("account_class") or "")))
    return rows


# How `choose_account` chose: the account named in the requests now, the configured one, or
# the one listed account of TRADED_ACCOUNT_CLASS.
CHOSE_IN_USE = "in use"
CHOSE_CONFIGURED = "configured"
CHOSE_BY_CLASS = "by class"


def choose_account(listed: Sequence[tuple[str, str]], in_use: str, configured: str,
                   by_class: bool) -> tuple[str, str] | None:
    """(account, how) the App Key trades: the account in use while listed, else the configured
    one while listed, else (only when `by_class`) the one listed account of the traded class.
    None when none of these exists or several accounts of that class are listed: refused,
    never guessed."""
    ids = {account_id for account_id, _ in listed}
    if in_use in ids:
        return in_use, CHOSE_IN_USE
    if configured in ids:
        return configured, CHOSE_CONFIGURED
    of_class = [account_id for account_id, kind in listed if kind == TRADED_ACCOUNT_CLASS]
    if by_class and len(of_class) == 1:
        return of_class[0], CHOSE_BY_CLASS
    return None


def parse_json(raw: bytes | str) -> Any:
    """Parse a broker body. Non-integer numbers become Decimal, never float."""
    return json.loads(raw, parse_float=Decimal)


# --------------------------------------------------------------------------------------------
# Tolerant readers: ignore unknown fields, refuse on missing or malformed required ones.
# --------------------------------------------------------------------------------------------


def _require(obj: Any, key: str, where: str) -> Any:
    if not isinstance(obj, Mapping):
        raise MalformedResponse(f"{where}: expected an object, got {type(obj).__name__}")
    value = obj.get(key)
    if value is None or value == "":
        raise MalformedResponse(f"{where}: missing field {key!r}")
    return value


def _history_time(at: datetime) -> str:
    """An aware instant as the history's window takes it: UTC, milliseconds, a literal Z."""
    utc = at.astimezone(UTC)
    return (utc.strftime("%Y-%m-%dT%H:%M:%S.")
            + f"{utc.microsecond // MICROSECONDS_PER_MILLISECOND:03d}Z")


def _optional(obj: Mapping[str, Any], key: str) -> Any:
    value = obj.get(key)
    return None if value == "" else value


def to_decimal(value: Any, where: str) -> Decimal:
    """Strict Decimal conversion: str, int or Decimal; never float or bool."""
    if isinstance(value, bool) or isinstance(value, float):
        raise MalformedResponse(f"{where}: refusing {type(value).__name__} as a number")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        try:
            result = Decimal(value.strip())
        except InvalidOperation:
            raise MalformedResponse(f"{where}: not a number") from None
    else:
        raise MalformedResponse(f"{where}: unexpected type {type(value).__name__}")
    if not result.is_finite():
        raise MalformedResponse(f"{where}: not a finite number")
    return result


def _decimal_field(obj: Mapping[str, Any], key: str, where: str) -> Decimal:
    return to_decimal(_require(obj, key, where), f"{where}.{key}")


def _optional_decimal(obj: Mapping[str, Any], key: str, where: str) -> Decimal | None:
    value = _optional(obj, key)
    return None if value is None else to_decimal(value, f"{where}.{key}")


def _display_decimal(obj: Mapping[str, Any], key: str, where: str) -> Decimal | None:
    """A number read leniently: None when absent or unreadable. A reader that decides on it
    (the sold-by-hand command on a fill's price) refuses on None."""
    try:
        return _optional_decimal(obj, key, where)
    except MalformedResponse:
        return None


def _enum_field[E: Enum](obj: Mapping[str, Any], key: str, enum: type[E], where: str) -> E:
    raw = str(_require(obj, key, where))
    try:
        return enum(raw)
    except ValueError:
        raise MalformedResponse(f"{where}.{key}: unsupported value {raw!r}") from None


def _unwrap_list(body: Any, where: str) -> list[Any]:
    """Lists arrive either bare or as {"data": [...]}. Anything else is malformed."""
    if isinstance(body, list):
        return body
    if isinstance(body, Mapping) and isinstance(body.get("data"), list):
        return list(body["data"])
    raise MalformedResponse(f"{where}: expected a list or an object with list 'data'")


IsOwnAccount = Callable[[str], bool]


def _check_account(row: Any, is_own: IsOwnAccount, where: str) -> None:
    """Reads are account-scoped; a row that names an account must name ours."""
    if isinstance(row, Mapping) and "account_id" in row and not is_own(str(row["account_id"])):
        raise MalformedResponse(f"{where}: row belongs to another account")


def read_order(item: Any, is_own: IsOwnAccount, where: str) -> OrderDetail:
    """One order row (Detail `orders[]` or open-orders `orders[]`) -> OrderDetail.

    Field names are the recorded ones (tests/fixtures/webull). `filled_quantity` is required:
    an order whose fill we cannot read is one we cannot reason about. Status/quantity
    contradictions map to UNKNOWN (broker/status.py). `filled_price` is recorded on a
    filled row and absent on an unfilled one, so it stays optional; so do `limit_price`
    (recorded on a LIMIT row; read on LIMIT rows only; an unreadable one is None; the
    engine compares a shown one with the order as sent, `Engine._read_conflict`), `stop_price`
    (recorded on the working stop, 2026-11-16) and `order_id`."""
    _check_account(item, is_own, where)
    raw_status = str(_require(item, "status", where)).strip()
    quantity = _decimal_field(item, "total_quantity", where)
    filled = _decimal_field(item, "filled_quantity", where)
    order_type = _enum_field(item, "order_type", OrderType, where)
    # Display only: read on LIMIT rows, the one type it was recorded on (and STOP_LOSS_LIMIT
    # rows, sent only by the F7 probe), and an unreadable value is shown as unknown: nothing
    # decides on it, so it can never make one of our orders unreadable.
    limit_price = _display_decimal(item, "limit_price", where) \
        if order_type in (OrderType.LIMIT, OrderType.STOP_LOSS_LIMIT) else None
    return OrderDetail(
        client_order_id=str(_require(item, "client_order_id", where)),
        symbol=str(_require(item, "symbol", where)),
        side=_enum_field(item, "side", Side, where),
        order_type=order_type,
        quantity=quantity,
        filled_quantity=filled,
        average_fill_price=_optional_decimal(item, "filled_price", where),
        state=map_status(raw_status, quantity, filled),
        raw_status=raw_status,
        stop_price=_optional_decimal(item, "stop_price", where),
        limit_price=limit_price,
        broker_order_id=None if _optional(item, "order_id") is None else str(item["order_id"]),
        fees=_fees(item, where),
        trailing_stop_step=_display_decimal(item, "trailing_stop_step", where)
        if order_type is OrderType.TRAILING_STOP_LOSS else None,
        row_keys=tuple(sorted(str(k) for k in item))
        if order_type is OrderType.TRAILING_STOP_LOSS else None,
    )


DETAIL_NOT_VISIBLE = "DETAIL_NOT_VISIBLE"


def read_order_detail(body: Any, client_order_id: str, is_own: IsOwnAccount) -> OrderDetail:
    """Detail body `{..., "orders": [row]}` -> the one row with our client_order_id.

    An empty `orders` list is not proof that the order was never sent (Detail can lag the
    acknowledgement): it raises BrokerReadFailed(DETAIL_NOT_VISIBLE) so the caller polls."""
    where = "order_detail"
    _check_account(body, is_own, where)
    if not isinstance(body, Mapping) or "orders" not in body:
        raise MalformedResponse(f"{where}: missing field 'orders'")
    orders = body["orders"]
    if orders == []:
        raise BrokerReadFailed(Route.ORDER_DETAIL.name, HTTP_OK_MIN, DETAIL_NOT_VISIBLE)
    if not isinstance(orders, list):
        raise MalformedResponse(f"{where}: 'orders' is not a list")
    matches = [
        o for o in orders if isinstance(o, Mapping) and o.get("client_order_id") == client_order_id
    ]
    if len(matches) != 1:
        raise MalformedResponse(f"{where}: expected one order with our id, found {len(matches)}")
    return read_order(matches[0], is_own, where)


OwnOrder = Callable[[str], bool]


def read_order_rows(
    body: Any, is_own: IsOwnAccount, is_own_order: OwnOrder, where: str
) -> tuple[list[OrderDetail], list[UnreadableOrder]]:
    """Open-orders (and history) page: `{"data": [combo{..., "orders": [row...]}]}`.

    Our own rows (by client_order_id prefix) are strict: one malformed row fails the read.
    A foreign row we cannot parse is returned as `UnreadableOrder` so that one manual order
    of an unsupported side or type never hides our own stop."""
    result: list[OrderDetail] = []
    unreadable: list[UnreadableOrder] = []
    for index, combo in enumerate(_unwrap_list(body, where)):
        here = f"{where}[{index}]"
        _check_account(combo, is_own, here)
        nested = _require(combo, "orders", here)
        if not isinstance(nested, list):
            raise MalformedResponse(f"{here}: 'orders' is not a list")
        for i, row in enumerate(nested):
            row_where = f"{here}.orders[{i}]"
            _check_account(row, is_own, row_where)  # another account's row is never "foreign"
            cid = str(row.get("client_order_id") or "") if isinstance(row, Mapping) else ""
            try:
                result.append(read_order(row, is_own, row_where))
            except MalformedResponse as exc:
                if cid and is_own_order(cid):
                    raise
                symbol = str(row.get("symbol") or "") if isinstance(row, Mapping) else ""
                unreadable.append(UnreadableOrder(cid, symbol, str(exc)))
    return result, unreadable


def read_positions(body: Any, is_own: IsOwnAccount) -> list[Position]:
    """Positions: a bare array (recorded empty and with one long row,
    tests/fixtures/webull/positions_one_long.json). `symbol` and `quantity` are required;
    `cost_price` is the average cost. Last price, market value and P&L are display only:
    absent or unreadable is None, never a refusal."""
    where = "positions"
    result: list[Position] = []
    for index, row in enumerate(_unwrap_list(body, where)):
        here = f"{where}[{index}]"
        _check_account(row, is_own, here)
        result.append(
            Position(
                symbol=str(_require(row, "symbol", here)),
                quantity=_decimal_field(row, "quantity", here),
                average_cost=_optional_decimal(row, "cost_price", here),
                last_price=_display_decimal(row, "last_price", here),
                market_value=_display_decimal(row, "market_value", here),
                unrealized_profit_loss=_display_decimal(row, "unrealized_profit_loss", here),
                day_profit_loss=_display_decimal(row, "day_profit_loss", here),
            )
        )
    return result


def _display_time(row: Mapping[str, Any], key: str) -> datetime | None:
    """An ISO time read leniently (`filled_time_at`): None when unreadable. A reader that
    decides on it (the sold-by-hand command) refuses on None."""
    value = _optional(row, key)
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _fees(row: Mapping[str, Any], where: str) -> Decimal | None:
    """Sum of the row's `fees[].actual_value`; None when the list or a value is unreadable."""
    fees = row.get("fees")
    if not isinstance(fees, list):
        return None
    total = Decimal(0)
    for fee in fees:
        if not isinstance(fee, Mapping):
            return None
        value = _display_decimal(fee, "actual_value", where)
        if value is None:
            return None
        total += value
    return total


# `activity_type` of a trade's settlement in the cash activities (probe 2026-11-16).
CASH_ACTIVITY_TRADE = "TRADE"


def read_cash_trades(body: Any, is_own: IsOwnAccount, day: date) -> list[CashTrade]:
    """Cash activities page `{"data": [row...]}` (recorded 2026-11-16,
    tests/fixtures/webull/cash_activities_trades.json) -> the TRADE rows of New York date
    `day` (`trade_date`). Every field used is required: an exact amount we cannot read is
    no amount."""
    where = "cash_activities"
    result: list[CashTrade] = []
    for index, row in enumerate(_unwrap_list(body, where)):
        here = f"{where}[{index}]"
        _check_account(row, is_own, here)
        if _require(row, "activity_type", here) != CASH_ACTIVITY_TRADE:
            continue
        if str(_require(row, "trade_date", here)) != day.isoformat():
            continue
        at = _display_time(row, "biz_time")
        if at is None:
            raise MalformedResponse(f"{here}: unreadable 'biz_time'")
        result.append(CashTrade(
            symbol=str(_require(row, "symbol", here)),
            side=str(_require(row, "activity_sub_type", here)),
            net_amount=_decimal_field(row, "net_amount", here),
            at=at,
        ))
    return result


def read_fills(body: Any, is_own: IsOwnAccount, day: date) -> list[BrokerFill]:
    """Order history page `{"data": [combo{..., "orders": [row...]}]}` (recorded,
    tests/fixtures/webull/historical_orders_fill_and_stop.json) -> the rows filled on New York
    date `day` (the route's default window is several days, SDK). `symbol`,
    `filled_quantity` and, on a filled row, `filled_time_at` are required (the day of a fill
    whose time is unreadable is unknown); price and fees are display only."""
    where = "history"
    result: list[BrokerFill] = []
    for index, combo in enumerate(_unwrap_list(body, where)):
        here = f"{where}[{index}]"
        _check_account(combo, is_own, here)
        nested = _require(combo, "orders", here)
        if not isinstance(nested, list):
            raise MalformedResponse(f"{here}: 'orders' is not a list")
        for i, row in enumerate(nested):
            row_where = f"{here}.orders[{i}]"
            _check_account(row, is_own, row_where)
            filled = _decimal_field(row, "filled_quantity", row_where)
            if filled <= 0:
                continue
            filled_at = _display_time(row, "filled_time_at")
            if filled_at is None:
                raise MalformedResponse(f"{row_where}: filled row without a readable "
                                        "'filled_time_at'")
            if ny_date_of(filled_at) != day:
                continue
            cid = _optional(row, "client_order_id")
            result.append(BrokerFill(
                client_order_id=None if cid is None else str(cid),
                symbol=str(_require(row, "symbol", row_where)),
                side=str(_optional(row, "side") or ""),
                order_type=str(_optional(row, "order_type") or ""),
                filled_quantity=filled,
                filled_price=_display_decimal(row, "filled_price", row_where),
                filled_at=filled_at,
                fees=_fees(row, row_where),
            ))
    return result


def read_acknowledgement(body: Any, client_order_id: str, is_own: IsOwnAccount) -> Acknowledgement:
    """Place response -> Acknowledgement. Must echo our client_order_id and carry the broker
    order id, with no error envelope. Anything else is not an acknowledgement."""
    where = "place"
    if isinstance(body, Mapping) and "error_code" in body:
        raise MalformedResponse(f"{where}: success status with an error envelope")
    _check_account(body, is_own, where)
    echoed = str(_require(body, "client_order_id", where))
    if echoed != client_order_id:
        raise MalformedResponse(f"{where}: acknowledgement is for another client_order_id")
    order_id = str(_require(body, "order_id", where)).strip()
    if not order_id:
        raise MalformedResponse(f"{where}: empty order_id")
    return Acknowledgement(client_order_id=echoed, broker_order_id=order_id)


def read_combo_acknowledgement(body: Any, combo_id: str, master_client_order_id: str,
                               is_own: IsOwnAccount) -> Acknowledgement:
    """Combo place response -> the MASTER leg's Acknowledgement. The body is
    `{client_combo_order_id, combo_order_id}` (probe F8, 2026-11-17): it must echo our combo id
    and carry the broker's combo id, with no error envelope. It names no leg, so the MASTER's
    broker order id stays None: Detail, by each leg's client_order_id, is the only proof of a
    leg."""
    where = "place combo"
    if isinstance(body, Mapping) and "error_code" in body:
        raise MalformedResponse(f"{where}: success status with an error envelope")
    _check_account(body, is_own, where)
    echoed = str(_require(body, "client_combo_order_id", where))
    if echoed != combo_id:
        raise MalformedResponse(f"{where}: acknowledgement is for another client_combo_order_id")
    if not str(_require(body, "combo_order_id", where)).strip():
        raise MalformedResponse(f"{where}: empty combo_order_id")
    return Acknowledgement(client_order_id=master_client_order_id, broker_order_id=None)


def read_accounts(body: Any, is_own: Callable[[str], bool]) -> AccountSnapshot:
    where = "accounts"
    rows = _unwrap_list(body, where)
    own = [r for r in rows if isinstance(r, Mapping) and is_own(str(r.get("account_id", "")))]
    if len(own) > 1:
        raise MalformedResponse(f"{where}: configured account listed more than once")
    # Being listed for this App Key is what makes trading requests possible; Webull exposes
    # no separate permission flag in this route.
    present = len(own) == 1
    label = _optional(own[0], "account_label") if present else None
    return AccountSnapshot(account_present=present, trading_permitted=present,
                           label=None if label is None else str(label))


# The currency the balance read asks its totals in (`total_asset_currency`), and the currency
# row it reads the buying powers from: the bot trades US stocks in USD.
BALANCE_CURRENCY = "USD"
# `day_trades_left` when the broker sets no limit (probe 2026-11-16).
DAY_TRADES_UNLIMITED = "UNLIMITED"


def read_balance(body: Any, is_own: IsOwnAccount) -> AccountBalance:
    """Balance body (recorded 2026-11-16, tests/fixtures/webull/balance.json): `total_*` sums in
    `total_asset_currency`, and one `account_currency_assets[]` row per currency holding the
    buying powers. Every field we show is required; anything unexpected refuses the read."""
    where = "balance"
    if not isinstance(body, Mapping):
        raise MalformedResponse(f"{where}: expected an object")
    _check_account(body, is_own, where)
    currency = str(_require(body, "total_asset_currency", where))
    if currency != BALANCE_CURRENCY:
        raise MalformedResponse(f"{where}: totals in {currency!r}, not {BALANCE_CURRENCY}")
    rows = _require(body, "account_currency_assets", where)
    if not isinstance(rows, list):
        raise MalformedResponse(f"{where}: 'account_currency_assets' is not a list")
    usd = [r for r in rows if isinstance(r, Mapping) and r.get("currency") == BALANCE_CURRENCY]
    if len(usd) != 1:
        raise MalformedResponse(f"{where}: expected one {BALANCE_CURRENCY} row, found {len(usd)}")
    row, row_where = usd[0], f"{where}.account_currency_assets[{BALANCE_CURRENCY}]"
    calls = body.get("open_margin_calls")
    if not isinstance(calls, list):
        raise MalformedResponse(f"{where}: 'open_margin_calls' is not a list")
    left = str(_require(body, "day_trades_left", where)).strip()
    if left == DAY_TRADES_UNLIMITED:
        trades_left = None
    elif left.isascii() and left.isdigit():
        trades_left = int(left)
    else:
        raise MalformedResponse(f"{where}.day_trades_left: unsupported value {left!r}")
    return AccountBalance(
        net_liquidation=_decimal_field(body, "total_net_liquidation_value", where),
        cash=_decimal_field(body, "total_cash_balance", where),
        market_value=_decimal_field(body, "total_market_value", where),
        unrealized_profit_loss=_decimal_field(body, "total_unrealized_profit_loss", where),
        day_profit_loss=_decimal_field(body, "total_day_profit_loss", where),
        day_buying_power=_decimal_field(row, "day_buying_power", row_where),
        overnight_buying_power=_decimal_field(row, "overnight_buying_power", row_where),
        maintenance_margin=_decimal_field(body, "maintenance_margin", where),
        margin_calls=len(calls),
        day_trades_left=trades_left,
    )


# --------------------------------------------------------------------------------------------
# Order body
# --------------------------------------------------------------------------------------------


def _wire_decimal(value: Decimal) -> str:
    return format(value, "f")


def build_order_body(request: OrderRequest, client_order_id_max_length: int,
                     combo_type: str = ORDER_COMBO_TYPE) -> dict[str, Any]:
    """OrderRequest -> one `new_orders[]` element (`combo_type` NORMAL, or a combo leg's role).
    Raises Refused for requests Webull must never see; the code names the rule, and nothing is
    sent."""
    cid = request.client_order_id
    if not cid or len(cid) > client_order_id_max_length:
        raise Refused("LOCAL_CLIENT_ORDER_ID", "empty or longer than the broker limit")
    q = request.quantity
    if not q.is_finite() or q <= 0 or q != q.to_integral_value():
        raise Refused("LOCAL_QUANTITY", "quantity must be a positive whole number")
    needs_limit = request.order_type in (OrderType.LIMIT, OrderType.STOP_LOSS_LIMIT)
    needs_stop = request.order_type in (OrderType.STOP_LOSS, OrderType.STOP_LOSS_LIMIT)
    trailing = request.order_type is OrderType.TRAILING_STOP_LOSS
    if needs_limit != (request.limit_price is not None):
        raise Refused("LOCAL_LIMIT_PRICE", f"limit_price does not fit {request.order_type}")
    if needs_stop != (request.stop_price is not None):
        raise Refused("LOCAL_STOP_PRICE", f"stop_price does not fit {request.order_type}")
    if trailing != (request.trailing_stop_step is not None):
        raise Refused("LOCAL_TRAILING_STEP",
                      f"trailing_stop_step does not fit {request.order_type}")
    for price in (request.limit_price, request.stop_price, request.trailing_stop_step):
        if price is not None and (not price.is_finite() or price <= 0):
            raise Refused("LOCAL_PRICE", "prices must be positive")
    body: dict[str, Any] = {
        "client_order_id": cid,
        "combo_type": combo_type,
        "entrust_type": ORDER_ENTRUST_TYPE,
        "instrument_type": ORDER_INSTRUMENT_TYPE,
        "market": ORDER_MARKET,
        "order_type": request.order_type.value,
        "quantity": _wire_decimal(q.to_integral_value()),
        "side": request.side.value,
        "support_trading_session": SESSION_WORDS[request.session],
        "symbol": request.symbol,
        "time_in_force": request.time_in_force.value,
    }
    if request.limit_price is not None:
        body["limit_price"] = _wire_decimal(request.limit_price)
    if request.stop_price is not None:
        body["stop_price"] = _wire_decimal(request.stop_price)
    if request.trailing_stop_step is not None:
        # SDK v3 sample (trade_client_v3.py, trailing stop loss), PRICE trigger; the type is
        # the SDK's TrailingType (PERCENTAGE or AMOUNT).
        body["trailing_type"] = request.trailing_type.value
        body["trailing_stop_step"] = _wire_decimal(request.trailing_stop_step)
        body["trigger_price_type"] = ORDER_TRIGGER_PRICE_TYPE
    return body


def build_replace_stop_body(client_order_id: str, quantity: Decimal, stop_price: Decimal,
                            client_order_id_max_length: int) -> dict[str, Any]:
    """One `modify_orders[]` element (SDK v3 samples: the existing `client_order_id` names the
    order, with `quantity` and the new price). Raises Refused for what must never be sent."""
    if not client_order_id or len(client_order_id) > client_order_id_max_length:
        raise Refused("LOCAL_CLIENT_ORDER_ID", "empty or longer than the broker limit")
    if not quantity.is_finite() or quantity <= 0 or quantity != quantity.to_integral_value():
        raise Refused("LOCAL_QUANTITY", "quantity must be a positive whole number")
    if not stop_price.is_finite() or stop_price <= 0:
        raise Refused("LOCAL_PRICE", "prices must be positive")
    return {
        "client_order_id": client_order_id,
        "quantity": _wire_decimal(quantity.to_integral_value()),
        "stop_price": _wire_decimal(stop_price),
    }


def read_replace_ack(body: Any) -> ReplaceAck:
    """Replace success body -> whatever ids it echoes (shape unproven). An error envelope
    under a success status is not an acknowledgement."""
    if isinstance(body, Mapping) and "error_code" in body:
        raise MalformedResponse("replace: success status with an error envelope")
    if not isinstance(body, Mapping):
        return ReplaceAck(None, None)
    cid, oid = _optional(body, "client_order_id"), _optional(body, "order_id")
    return ReplaceAck(None if cid is None else str(cid), None if oid is None else str(oid))
