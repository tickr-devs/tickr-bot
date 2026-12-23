"""`WebullBroker`: the Broker protocol over a `Transport` (request budget, exactly-once sends,
typed outcomes), and the instrument reads behind the tradability check."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from tickr.broker.base import (
    AccountBalance,
    AccountChoice,
    AccountSnapshot,
    Acknowledgement,
    BrokerCapabilities,
    BrokerError,
    BrokerFill,
    CashTrade,
    OrderNotFound,
    OutcomeUnknown,
    RateLimited,
    Refused,
    ReplaceAck,
)
from tickr.broker.budget import RequestBudget
from tickr.broker.choice import account_handle
from tickr.broker.webull.wire import (
    ACCOUNT_DENIED_CODE,
    ACCOUNT_FREE_ROUTES,
    BALANCE_CURRENCY,
    CHOSE_CONFIGURED,
    CODE_PARAM_ERROR,
    GATE_CLOSED,
    HISTORY_END_PARAM,
    HISTORY_START_PARAM,
    HTTP_TOO_MANY_REQUESTS,
    INSTRUMENT_CATEGORY,
    MESSAGE_ORDER_NOT_PRESENT,
    PLACE_REFUSAL_CODES,
    TRADED_ACCOUNT_CLASS,
    AccountTransport,
    AdapterConfigError,
    BrokerReadFailed,
    ForeignOrdersUnreadable,
    MalformedResponse,
    Route,
    Transport,
    TransportFailure,
    UnreadableOrder,
    WireResponse,
    _history_time,
    _optional,
    _require,
    _unwrap_list,
    account_rows,
    build_order_body,
    build_replace_stop_body,
    choose_account,
    listed_accounts,
    read_accounts,
    read_acknowledgement,
    read_balance,
    read_cash_trades,
    read_combo_acknowledgement,
    read_fills,
    read_order_detail,
    read_order_rows,
    read_positions,
    read_replace_ack,
)
from tickr.calendar import NEW_YORK, ny_date_of
from tickr.config import GateResult
from tickr.data.base import (
    InstrumentProfile,
    SourceRead,
)
from tickr.types import (
    ComboRole,
    OrderDetail,
    OrderRequest,
    Position,
    Side,
    Tradability,
    TradabilityState,
)

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------------------------
# Broker
# --------------------------------------------------------------------------------------------


def send_once(
    transport: Transport,
    budget: RequestBudget,
    route: Route,
    params: Mapping[str, Any],
    clock: Callable[[], float],
) -> WireResponse:
    """Take budget, send once, handle transport failure and 429. Never retries."""
    budget.take(route.path)  # BudgetExhausted (RateLimited): nothing was sent
    started = clock()
    try:
        response = transport.send(route, params)
    except TransportFailure as failure:
        log.warning("%s %s transport failure %s", route.method, route.path, failure.code)
        if route.mutating:
            raise OutcomeUnknown(f"{route.name}: no response ({failure.code})") from None
        raise BrokerReadFailed(route.name, None, failure.code) from None
    elapsed_ms = (clock() - started) * 1000
    log.info(
        "%s %s -> %s %s (%.0f ms)",
        route.method, route.path, response.status, response.error_code or "", elapsed_ms,
    )
    if response.status == HTTP_TOO_MANY_REQUESTS:
        budget.pause(route.path)
        if route.mutating:
            # Not proven that a throttled POST created nothing: resolve by Detail.
            raise OutcomeUnknown(f"{route.name}: HTTP 429 on a trading request")
        raise RateLimited(f"{route.name}: HTTP 429 {response.error_code or ''}".strip())
    return response


class WebullBroker:
    """`Broker` over a `Transport`, with a per-route request budget."""

    def __init__(
        self,
        transport: Transport,
        budget: RequestBudget,
        open_orders_max_pages: int,
        capabilities: BrokerCapabilities,
        own_client_order_id_prefixes: tuple[str, ...],
        gate: Callable[[bool], GateResult],
        clock: Callable[[], float] = time.monotonic,
        *,
        history_max_pages: int,
        history_fill_max_pages: int,
        cash_activities_max_pages: int,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
        follow_account_class: bool = False,
        account_relist_seconds: float | None = None,
        handle_key: bytes | None = None,
    ) -> None:
        if open_orders_max_pages < 1:
            raise AdapterConfigError("open_orders_max_pages must be at least 1")
        if history_max_pages < 1:
            raise AdapterConfigError("history_max_pages must be at least 1")
        self._history_max_pages = history_max_pages
        if history_fill_max_pages < 1:
            raise AdapterConfigError("history_fill_max_pages must be at least 1")
        self._history_fill_max_pages = history_fill_max_pages
        if cash_activities_max_pages < 1:
            raise AdapterConfigError("cash_activities_max_pages must be at least 1")
        self._cash_activities_max_pages = cash_activities_max_pages
        if not own_client_order_id_prefixes or not all(own_client_order_id_prefixes):
            raise AdapterConfigError("own client order id prefixes must be non-empty")
        self._own_prefixes = own_client_order_id_prefixes
        self._gate = gate
        self._transport = transport
        self._budget = budget
        self._open_orders_max_pages = open_orders_max_pages
        self._capabilities = capabilities
        self._client_order_id_max_length = capabilities.client_order_id_max_length
        self._clock = clock
        self._wall = wall
        if account_relist_seconds is not None and account_relist_seconds <= 0:
            raise AdapterConfigError("account_relist_seconds must be above 0")
        self._follow_class = follow_account_class
        self._relist_seconds = account_relist_seconds
        self._relist_lock = threading.Lock()
        self._relist_at: float | None = None  # None: no re-read until resolve_account ran
        self._chosen_missing = False  # resolve_account: the chosen account was not listed
        # The bot's key of the account handles (broker/choice.py); None: no handles (tools).
        self._handle_key = handle_key

    @property
    def capabilities(self) -> BrokerCapabilities:
        return self._capabilities

    # -- plumbing -------------------------------------------------------------------------

    def _send(self, route: Route, params: Mapping[str, Any]) -> WireResponse:
        return send_once(self._transport, self._budget, route, params, self._clock)

    @staticmethod
    def _order_not_present(response: WireResponse) -> bool:
        return (
            response.error_code == CODE_PARAM_ERROR
            and MESSAGE_ORDER_NOT_PRESENT in response.message.lower()
        )

    def _is_own_order(self, client_order_id: str) -> bool:
        return client_order_id.startswith(self._own_prefixes)

    def _require_gate(self, *, protective: bool) -> None:
        """Hard rule 5: no trading request leaves this adapter unless trading_gate() is open.
        Checked on every place/cancel, before budget is taken or anything is sent. `protective`:
        the send only reduces or protects (the bot is long only, so any sell does)."""
        result = self._gate(protective)
        if not result.open:
            raise Refused(GATE_CLOSED, result.cause)

    def _history_window(self, day: date) -> dict[str, str]:
        """The history query for New York date `day`: its midnight to the next midnight, an
        end in the future while the day runs (probe H2b edges: accepted, and it lists what an
        end at now lists), so no clock skew between us and the broker, nor an exclusive end,
        can leave out an order placed just before the read. A day that has not begun on our
        clock is refused, never read."""
        start = datetime.combine(day, datetime.min.time(), NEW_YORK)
        end = datetime.combine(day + timedelta(days=1), datetime.min.time(), NEW_YORK)
        if self._wall() <= start:
            raise BrokerReadFailed(Route.HISTORY.name, None, "HISTORY_DAY_NOT_BEGUN")
        return {HISTORY_START_PARAM: _history_time(start), HISTORY_END_PARAM: _history_time(end)}

    def _read(self, route: Route, params: Mapping[str, Any]) -> Any:
        response = self._send(route, params)
        if not response.ok:
            # The broker's own code names the cause (the fence names only the error type).
            log.warning("%s read failed: http %s %s", route.name, response.status,
                        response.error_code or "")
            if response.error_code == ACCOUNT_DENIED_CODE and route not in ACCOUNT_FREE_ROUTES:
                self._relist_if_due()  # the next read names the account chosen there
            raise BrokerReadFailed(route.name, response.status, response.error_code)
        return response.body

    # -- the traded account ---------------------------------------------------------------

    def traded_account(self) -> str | None:
        """The account the requests name now, for the trade-events subscription; None when
        the transport cannot say (a recorded one). Never logged or stored."""
        return (self._transport.account_id
                if isinstance(self._transport, AccountTransport) else None)

    @property
    def chosen_missing(self) -> bool:
        """True when the operator's chosen account was not listed at the start
        (`resolve_account`): the requests name the configured account, not the chosen one."""
        return self._chosen_missing

    def account_choices(self) -> list[AccountChoice]:
        """One budgeted read of the App Key's accounts, each named by its handle (a keyed
        digest, never the id), with its label, the last four characters of its number, whether
        the bot can trade it (TRADED_ACCOUNT_CLASS) and whether the requests name it now."""
        transport, key = self._transport, self._handle_key
        if not isinstance(transport, AccountTransport) or key is None:
            raise MalformedResponse("accounts: this adapter names no account handles")
        in_use = transport.account_id
        return [AccountChoice(account_handle(key, row.account_id),
                              row.label or row.account_class, row.number[-4:] or None,
                              row.account_class == TRADED_ACCOUNT_CLASS,
                              row.account_id == in_use)
                for row in account_rows(self._read(Route.ACCOUNTS, {}))]

    def resolve_account(self, chosen: str | None = None) -> None:
        """Read the App Key's account list (budgeted) and name in every request the account
        the operator chose (`chosen`, a handle from `account_choices`), or without a choice the
        one `choose_account` picks.

        With a choice: a list that cannot be read refuses the start (AdapterConfigError: the
        chosen account is not confirmed, and the configured one may be another); a list
        without it keeps the configured account and sets `chosen_missing` (the runtime fences
        entries and asks the operator); the account is never followed by class.

        Without one: a list naming none to trade refuses the start (AdapterConfigError); a
        list that cannot be read keeps the configured account. With `follow_account_class` a
        denied read re-reads it during the run, at most once per `account_relist_seconds`."""
        if not isinstance(self._transport, AccountTransport) or self._relist_seconds is None:
            raise AdapterConfigError("this transport has no account to choose")
        if chosen is not None:
            self._follow_class = False  # the operator's choice is never replaced by class
            self._resolve_chosen(self._transport, chosen)
            return
        with self._relist_lock:
            self._relist_at = self._clock() + self._relist_seconds
            chosen = self._relist(self._transport)
        if chosen is False:
            raise AdapterConfigError(
                "no account to trade: the configured account is not listed for this App Key"
                + (f" and it lists not exactly one {TRADED_ACCOUNT_CLASS} account"
                   if self._follow_class else ""))

    def _resolve_chosen(self, transport: AccountTransport, chosen: str) -> None:
        key = self._handle_key
        if key is None:
            raise AdapterConfigError("this adapter names no account handles")
        with self._relist_lock:
            self._relist_at = self._clock() + float(self._relist_seconds or 0)
            try:
                rows = account_rows(self._read(Route.ACCOUNTS, {}))
            except BrokerError as exc:
                raise AdapterConfigError(
                    f"account list not read ({type(exc).__name__}): the chosen account is not "
                    "confirmed") from None
            found = [r.account_id for r in rows if account_handle(key, r.account_id) == chosen]
            if len(found) != 1:
                self._chosen_missing = True
                log.warning("the chosen account is not listed for this App Key (%d accounts "
                            "listed); entries stay fenced until the operator chooses one",
                            len(rows))
                return
            if found[0] != transport.account_id:
                transport.use_account(found[0])
            log.info("trading the chosen account")

    def _relist(self, transport: AccountTransport) -> bool | None:
        """Read the account list and name the chosen account. True: chosen; False: the list
        names none to trade (the account in use is kept); None: unreadable (kept too)."""
        try:
            listed = listed_accounts(self._read(Route.ACCOUNTS, {}))
        except BrokerError as exc:  # failed, throttled, budget full, malformed
            log.warning("account list not read (%s); keeping the account in use",
                        type(exc).__name__)
            return None
        choice = choose_account(listed, transport.account_id, transport.configured_account,
                                self._follow_class)
        if choice is None:
            log.warning("account list names %d accounts and none to trade; keeping the "
                        "account in use", len(listed))
            return False
        account_id, how = choice
        if account_id != transport.account_id:
            transport.use_account(account_id)
            log.warning("account in use is not listed for this App Key; now trading %s",
                        "the configured account, listed again" if how == CHOSE_CONFIGURED
                        else f"its one {TRADED_ACCOUNT_CLASS} account")
        return True

    def _relist_if_due(self) -> None:
        """After a read refused as ACCOUNT_DENIED_CODE: re-read the account list unless
        following is off, the last read was within `account_relist_seconds`, or another
        thread is reading it (it never waits)."""
        transport = self._transport
        if (not self._follow_class or self._relist_seconds is None
                or not isinstance(transport, AccountTransport)):
            return
        if not self._relist_lock.acquire(blocking=False):
            return
        try:
            if self._relist_at is None or self._clock() < self._relist_at:
                return
            self._relist_at = self._clock() + self._relist_seconds
            self._relist(transport)
        finally:
            self._relist_lock.release()

    # -- tradability (backlog T8, read only) ----------------------------------------------

    def tradability(self, symbol: str) -> Tradability:
        """The symbol's profile `status` and its trade instrument's `trade_policy` and
        `forbid_reason`: two reads, each sent once. A symbol with no profile row or several
        (OPENW had two, probe M1) is refused, never resolved by guessing."""
        rows = [p for p in read_profiles(self._read(Route.PROFILES, {
            "symbols": symbol, "category": INSTRUMENT_CATEGORY})).values()
            if p.symbol == symbol]
        if len(rows) != 1:
            raise MalformedResponse(f"profiles: {len(rows)} instruments for {symbol}, need one")
        row = rows[0]
        policy, reason = read_trade_instrument(
            self._read(Route.TRADE_INSTRUMENT, {"instrument_id": row.instrument_id}),
            row.instrument_id)
        return tradability_state(symbol, row.fields.get(PROFILE_STATUS_KEY), policy, reason)

    def can_read_tradability(self) -> bool:
        """Check 7's question for the two reads `tradability` sends (one each route)."""
        return all(self._budget.can_take(route.path) for route in TRADABILITY_ROUTES)

    def tradability_sources(self, symbols: Sequence[str]) -> list[tuple[str, SourceRead]]:
        """Probe T8, read only: the instrument profiles of `symbols` (one request), then the
        trade instrument of every profile row's instrument id, each sent once and kept as
        answered (a refusal is evidence too). Returns (label, read) pairs, the label naming
        the symbols or the instrument. Never used to trade."""
        category = INSTRUMENT_CATEGORY
        joined = ",".join(symbols)
        found: list[tuple[str, SourceRead]] = []

        def read(label: str, name: str, route: Route, params: Mapping[str, Any]) -> Any:
            try:
                response = self._send(route, params)
            except (RateLimited, BrokerReadFailed) as exc:
                found.append((label, SourceRead(name, None, type(exc).__name__, None,
                                                self._wall())))
                return None
            found.append((label, SourceRead(name, response.status, response.error_code,
                                            response.body, self._wall())))
            return response.body if response.ok else None

        body = read(joined, SOURCE_PROFILES, Route.PROFILES,
                    {"symbols": joined, "category": category})
        try:
            rows = _unwrap_list(body, "profiles") if body is not None else []
        except MalformedResponse:
            rows = []
        for row in rows:
            iid = row.get("instrument_id") if isinstance(row, Mapping) else None
            if iid is None:
                continue
            read(f"{row.get('symbol')} {iid}", SOURCE_TRADE_INSTRUMENT, Route.TRADE_INSTRUMENT,
                 {"instrument_id": str(iid)})
        return found

    # -- Broker protocol ------------------------------------------------------------------

    def account(self) -> AccountSnapshot:
        return read_accounts(self._read(Route.ACCOUNTS, {}), self._transport.is_own_account)

    def balance(self) -> AccountBalance:
        return read_balance(
            self._read(Route.BALANCE, {"total_asset_currency": BALANCE_CURRENCY}),
            self._transport.is_own_account)

    def positions(self) -> list[Position]:
        return read_positions(self._read(Route.POSITIONS, {}), self._transport.is_own_account)

    def cash_trades(self, day: date) -> list[CashTrade]:
        """The cash activities' default window (no `start_time`; its format and the window
        are unproven), every page by `pagination_key` (SDK `list_activities`) up to
        `cash_activities_max_pages`, kept to the TRADE rows of `day`; a partial list refuses.
        Display reads only, off the loop thread."""
        trades: list[CashTrade] = []
        params: dict[str, Any] = {}
        seen_keys: set[str] = set()
        for _page in range(self._cash_activities_max_pages):
            body = self._read(Route.CASH_ACTIVITIES, params)
            trades.extend(read_cash_trades(body, self._transport.is_own_account, day))
            next_key = _optional(body, "pagination_key") if isinstance(body, Mapping) else None
            if next_key is None:
                return trades
            if str(next_key) in seen_keys:
                raise BrokerReadFailed(Route.CASH_ACTIVITIES.name, None, "PAGINATION_REPEATED")
            seen_keys.add(str(next_key))
            params = {"pagination_key": str(next_key)}
        raise BrokerReadFailed(Route.CASH_ACTIVITIES.name, None, "PAGE_LIMIT_REACHED")

    def fills_today(self, day: date) -> list[BrokerFill]:
        """The history of `day` (`_history_window`, sent with every page), every page by
        `pagination_key` (SDK `list_order_history`) up to `history_max_pages`, kept to the
        fills of `day`; a partial list refuses. Called off the loop thread for the account
        view, and on it by the operator's sold-by-hand command (`Engine.hand_sale`), once per
        command."""
        fills: list[BrokerFill] = []
        window = self._history_window(day)
        params: dict[str, Any] = dict(window)
        seen_keys: set[str] = set()
        for _page in range(self._history_max_pages):
            body = self._read(Route.HISTORY, params)
            fills.extend(read_fills(body, self._transport.is_own_account, day))
            next_key = _optional(body, "pagination_key") if isinstance(body, Mapping) else None
            if next_key is None:
                return sorted(fills, key=lambda f: f.filled_at or datetime.min.replace(tzinfo=UTC))
            if str(next_key) in seen_keys:
                raise BrokerReadFailed(Route.HISTORY.name, None, "PAGINATION_REPEATED")
            seen_keys.add(str(next_key))
            params = {**window, "pagination_key": str(next_key)}
        raise BrokerReadFailed(Route.HISTORY.name, None, "PAGE_LIMIT_REACHED")

    def order_history(self, wanted: Collection[str]) -> list[OrderDetail]:
        """Today's history (New York date of now, `_history_window`, sent with every page;
        the bot trades intraday, so its working orders were all placed today), page by page
        by `pagination_key` until every id in `wanted` was seen, the last page or
        `history_fill_max_pages` pages; our own rows only (a foreign row we cannot parse is no
        concern here).
        Called by the engine for fills arriving together (`Engine._read_history`)."""
        orders: list[OrderDetail] = []
        missing = set(wanted)
        window = self._history_window(ny_date_of(self._wall()))
        params: dict[str, Any] = dict(window)
        seen_keys: set[str] = set()
        for _page in range(self._history_fill_max_pages):
            body = self._read(Route.HISTORY, params)
            rows, _foreign = read_order_rows(
                body, self._transport.is_own_account, self._is_own_order, "history"
            )
            own = [row for row in rows if self._is_own_order(row.client_order_id)]
            orders.extend(own)
            missing.difference_update(row.client_order_id for row in own)
            next_key = _optional(body, "pagination_key") if isinstance(body, Mapping) else None
            if not missing or next_key is None:
                break
            if str(next_key) in seen_keys:
                raise BrokerReadFailed(Route.HISTORY.name, None, "PAGINATION_REPEATED")
            seen_keys.add(str(next_key))
            params = {**window, "pagination_key": str(next_key)}
        return orders

    def history_page_shapes(self, max_pages: int, day: date | None = None,
                            listed_prefix: str | None = None) -> list[dict[str, Any]]:
        """Probes H2 and H2c, read only: the shape of each order history page, page by page by
        `pagination_key` up to `max_pages`; with `day`, that day's window (`_history_window`)
        goes with every page. Per page: how many combos and order rows it holds, how many rows
        are ours, each row's `place_time_at` in page order, whether a next page is offered and,
        with `listed_prefix`, the client order ids starting with it (the probe's own). No
        other id, no symbol, price or account field is returned. A repeated key refuses."""
        pages: list[dict[str, Any]] = []
        window = {} if day is None else self._history_window(day)
        params: dict[str, Any] = dict(window)
        seen_keys: set[str] = set()
        for _page in range(max_pages):
            body = self._read(Route.HISTORY, params)
            combos = _unwrap_list(body, "history")
            rows = [row for combo in combos if isinstance(combo, Mapping)
                    for row in (combo.get("orders") or []) if isinstance(row, Mapping)]
            next_key = _optional(body, "pagination_key") if isinstance(body, Mapping) else None
            ids = [str(row.get("client_order_id") or "") for row in rows]
            page: dict[str, Any] = {
                "combos": len(combos), "rows": len(rows),
                "own_rows": sum(1 for cid in ids if self._is_own_order(cid)),
                "place_times": [str(row.get("place_time_at") or "") for row in rows],
                "next_page": next_key is not None}
            if listed_prefix is not None:
                page["listed"] = [cid for cid in ids if cid.startswith(listed_prefix)]
            pages.append(page)
            if next_key is None:
                break
            if str(next_key) in seen_keys:
                raise BrokerReadFailed(Route.HISTORY.name, None, "PAGINATION_REPEATED")
            seen_keys.add(str(next_key))
            params = {**window, "pagination_key": str(next_key)}
        return pages

    def open_orders_page_shapes(self, max_pages: int,
                                listed_prefix: str | None = None) -> list[dict[str, Any]]:
        """Probe H2d, read only: the shape of each open-orders page, page by page by
        `pagination_key` up to `max_pages`. Per page: how many combos and order rows it holds,
        how many rows are ours, whether a next page is offered and, with `listed_prefix`, the
        client order ids starting with it (the probe's own). No other id, no symbol, price or
        account field is returned. A repeated key refuses."""
        pages: list[dict[str, Any]] = []
        params: dict[str, Any] = {}
        seen_keys: set[str] = set()
        for _page in range(max_pages):
            body = self._read(Route.OPEN_ORDERS, params)
            combos = _unwrap_list(body, "open_orders")
            rows = [row for combo in combos if isinstance(combo, Mapping)
                    for row in (combo.get("orders") or []) if isinstance(row, Mapping)]
            next_key = _optional(body, "pagination_key") if isinstance(body, Mapping) else None
            ids = [str(row.get("client_order_id") or "") for row in rows]
            page: dict[str, Any] = {
                "combos": len(combos), "rows": len(rows),
                "own_rows": sum(1 for cid in ids if self._is_own_order(cid)),
                "next_page": next_key is not None}
            if listed_prefix is not None:
                page["listed"] = [cid for cid in ids if cid.startswith(listed_prefix)]
            pages.append(page)
            if next_key is None:
                break
            if str(next_key) in seen_keys:
                raise BrokerReadFailed(Route.OPEN_ORDERS.name, None, "PAGINATION_REPEATED")
            seen_keys.add(str(next_key))
            params = {"pagination_key": str(next_key)}
        return pages

    def history_window_shape(self, window: Mapping[str, str]) -> dict[str, Any]:
        """Probe H2b (python -m tickr.probes history-since), read only: one history request
        with the window's query parameters (`start_time`, `end_time`; SDK `list_order_history`,
        formats unproven) and what it answered: HTTP status, error code and message (account
        id scrubbed by the transport), or how many rows (ours among them), the oldest and newest
        `place_time_at` and whether a next page is offered. No id, symbol, price or account
        field is returned."""
        response = self._send(Route.HISTORY, dict(window))
        shape: dict[str, Any] = {"window": dict(window), "status": response.status}
        if not response.ok:
            return {**shape, "error_code": response.error_code, "message": response.message}
        combos = _unwrap_list(response.body, "history")
        rows = [row for combo in combos if isinstance(combo, Mapping)
                for row in (combo.get("orders") or []) if isinstance(row, Mapping)]
        times = sorted(str(row.get("place_time_at") or "") for row in rows)
        next_key = (_optional(response.body, "pagination_key")
                    if isinstance(response.body, Mapping) else None)
        return {**shape, "rows": len(rows),
                "own_rows": sum(1 for row in rows
                                if self._is_own_order(str(row.get("client_order_id") or ""))),
                "oldest": times[0] if times else None, "newest": times[-1] if times else None,
                "next_page": next_key is not None}

    def open_orders(self) -> list[OrderDetail]:
        orders: list[OrderDetail] = []
        unreadable: list[UnreadableOrder] = []
        params: dict[str, Any] = {}
        seen_keys: set[str] = set()
        for _page in range(self._open_orders_max_pages):
            body = self._read(Route.OPEN_ORDERS, params)
            rows, bad = read_order_rows(
                body, self._transport.is_own_account, self._is_own_order, "open_orders"
            )
            orders.extend(rows)
            unreadable.extend(bad)
            next_key = _optional(body, "pagination_key") if isinstance(body, Mapping) else None
            if next_key is None:
                if unreadable:
                    raise ForeignOrdersUnreadable(orders, unreadable)
                return orders
            if str(next_key) in seen_keys:
                raise BrokerReadFailed(Route.OPEN_ORDERS.name, None, "PAGINATION_REPEATED")
            seen_keys.add(str(next_key))
            params = {"pagination_key": str(next_key)}
        # A partial list of open orders is not the broker's truth: refuse.
        raise BrokerReadFailed(Route.OPEN_ORDERS.name, None, "PAGE_LIMIT_REACHED")

    def order_detail(self, client_order_id: str) -> OrderDetail:
        response = self._send(Route.ORDER_DETAIL, {"client_order_id": client_order_id})
        if response.ok:
            return read_order_detail(
                response.body, client_order_id, self._transport.is_own_account
            )
        if self._order_not_present(response):
            raise OrderNotFound(client_order_id)
        raise BrokerReadFailed(Route.ORDER_DETAIL.name, response.status, response.error_code)

    def place(self, request: OrderRequest) -> Acknowledgement:
        self._require_gate(protective=request.side is Side.SELL)
        # Refused before any budget is taken or anything is sent.
        body = build_order_body(request, self._client_order_id_max_length)
        response = self._send(Route.PLACE, {"new_orders": [body]})
        if response.ok:
            try:
                return read_acknowledgement(
                    response.body, request.client_order_id, self._transport.is_own_account
                )
            except MalformedResponse as exc:
                # The broker accepted something; we cannot tell what. Detail decides.
                raise OutcomeUnknown(f"PLACE: unreadable acknowledgement ({exc})") from None
        if response.error_code in PLACE_REFUSAL_CODES:
            raise Refused(response.error_code or "", response.message)
        raise OutcomeUnknown(f"PLACE: HTTP {response.status} {response.error_code or ''}".strip())

    def place_combo(self, combo_id: str,
                    legs: Sequence[tuple[ComboRole, OrderRequest]]) -> Acknowledgement:
        """One combo in one place request (Webull docs: `client_combo_order_id` and one
        `new_orders[]` element per leg, each with its own `client_order_id` and its role as
        `combo_type`). The attached-stop probe is its only caller. The acknowledgement must
        echo the combo id (`read_combo_acknowledgement`, shape from probe F8); any other
        success body is OutcomeUnknown, with its top-level keys named in the evidence."""
        self._require_gate(protective=False)  # its master is an entry
        if not combo_id or len(combo_id) > self._client_order_id_max_length:
            raise Refused("LOCAL_CLIENT_ORDER_ID", "combo id empty or longer than the limit")
        masters = [r for role, r in legs if role is ComboRole.MASTER]
        if len(masters) != 1 or len(legs) < 2:
            raise Refused("LOCAL_COMBO", "a combo is one MASTER and at least one attached leg")
        bodies = [build_order_body(r, self._client_order_id_max_length, role.value)
                  for role, r in legs]
        response = self._send(Route.PLACE, {"client_combo_order_id": combo_id,
                                             "new_orders": bodies})
        if response.ok:
            try:
                return read_combo_acknowledgement(
                    response.body, combo_id, masters[0].client_order_id,
                    self._transport.is_own_account)
            except MalformedResponse as exc:
                keys = sorted(response.body) if isinstance(response.body, Mapping) else []
                raise OutcomeUnknown(
                    f"PLACE combo: unreadable acknowledgement ({exc}); keys {keys}") from None
        if response.error_code in PLACE_REFUSAL_CODES:
            raise Refused(response.error_code or "", response.message)
        raise OutcomeUnknown(
            f"PLACE combo: HTTP {response.status} {response.error_code or ''}".strip())

    def can_place(self, count: int) -> bool:
        return self._budget.can_take(Route.PLACE.path, count)

    def cancel(self, client_order_id: str) -> None:
        self._require_gate(protective=True)
        response = self._send(Route.CANCEL, {"client_order_id": client_order_id})
        if response.ok:
            return
        if self._order_not_present(response):
            raise OrderNotFound(client_order_id)
        # No cancel refusal code is proven yet: anything else is resolved by Detail.
        raise OutcomeUnknown(f"CANCEL: HTTP {response.status} {response.error_code or ''}".strip())

    def replace_stop_price(self, client_order_id: str, quantity: Decimal,
                           stop_price: Decimal) -> ReplaceAck:
        self._require_gate(protective=True)
        body = build_replace_stop_body(client_order_id, quantity, stop_price,
                                       self._client_order_id_max_length)
        response = self._send(Route.REPLACE, {"modify_orders": [body]})
        if response.ok:
            try:
                return read_replace_ack(response.body)
            except MalformedResponse as exc:
                raise OutcomeUnknown(f"REPLACE: unreadable answer ({exc})") from None
        if self._order_not_present(response):
            raise OrderNotFound(client_order_id)
        # No replace refusal code is proven yet (probe F5): Detail decides what happened.
        raise OutcomeUnknown(
            f"REPLACE: HTTP {response.status} {response.error_code or ''}".strip())


# --------------------------------------------------------------------------------------------
# Instrument reads (profiles and trade instrument): tradability only, never market data.
# --------------------------------------------------------------------------------------------

# Security type of an instrument profile row (probe M1, 2026-11-14): COMMON_STOCK, ETF, WARRANT;
# ADRs are COMMON_STOCK. `category` is US_STOCK for all of them and is not the type.
SECURITY_TYPE_KEY = "sub_category"


def _field_text(value: Any) -> str:
    """A provider value as capture text: booleans in their JSON spelling ("true", not
    Python's "True"), everything else as `str` (strings as sent, numbers as written)."""
    if isinstance(value, bool):
        return json.dumps(value)
    return str(value)


def read_profiles(body: Any) -> dict[str, InstrumentProfile]:
    """Instrument profile rows (`{data: [...]}`, probe M1) -> {instrument_id: InstrumentProfile}.

    Identity is the instrument_id: one symbol may return several rows (OPENW returned a stale
    and a current id), and the caller matches the screener row's id, never the first symbol hit.
    A row without `sub_category` has an unknown type (None)."""
    profiles: dict[str, InstrumentProfile] = {}
    for index, item in enumerate(_unwrap_list(body, "profiles")):
        where = f"profiles[{index}]"
        profile = InstrumentProfile(
            instrument_id=str(_require(item, "instrument_id", where)),
            symbol=str(_require(item, "symbol", where)),
            security_type=(None if _optional(item, SECURITY_TYPE_KEY) is None
                           else str(item[SECURITY_TYPE_KEY])),
            fields={str(k): _field_text(v) for k, v in item.items() if v is not None},
        )
        previous = profiles.get(profile.instrument_id)
        if previous is not None:
            # The same instrument twice must agree on what discovery uses; other fields of a
            # repeat are not compared, and the first row is the one captured.
            if (previous.symbol, previous.security_type) != (profile.symbol,
                                                             profile.security_type):
                raise MalformedResponse(f"{where}: instrument {profile.instrument_id} listed "
                                        "twice with different contents")
            continue
        profiles[profile.instrument_id] = profile
    return profiles


# Webull's words for whether an instrument may be traded (backlog T8): `trade_policy` of the
# trade instrument read (SDK `TradePolicy`: ALL, CLOSE_ONLY, DENIED) and the SDK's instrument
# status HALTED. Where HALTED shows (profile `status`, `trade_policy` or neither) is UNPROVEN
# until `tickr probe-tradability` has seen a halted symbol (docs/webull-facts.md).
TRADE_POLICY_ALL = "ALL"
TRADE_POLICY_CLOSE_ONLY = "CLOSE_ONLY"
TRADE_POLICY_DENIED = "DENIED"
INSTRUMENT_HALTED = "HALTED"
# Profile `status` values that allow an entry: OC was seen on every common stock, ETF and ADR
# probed (M1, docs/webull-facts.md); its meaning is not documented.
ENTRY_PROFILE_STATUSES = frozenset({"OC"})
# Profile `status` values known to mean not tradable: none proven yet (NT was seen on a stale
# OPENW row, CO on warrants; both stay unknown, so refused, until the probe says what they mean).
BLOCKED_PROFILE_STATUSES: frozenset[str] = frozenset()


def tradability_state(symbol: str, profile_status: str | None, trade_policy: str | None,
                      forbid_reason: str | None) -> Tradability:
    """Webull's tradability answers -> one TradabilityState. HALTED (as policy or profile
    status), CLOSE_ONLY and DENIED are their own states; a policy other than ALL, ALL with a
    forbid reason, or a profile status in neither list is UNKNOWN (refused, never guessed)."""
    reason = forbid_reason
    if INSTRUMENT_HALTED in (trade_policy, profile_status):
        return Tradability(symbol, TradabilityState.HALTED, reason)
    if trade_policy == TRADE_POLICY_CLOSE_ONLY:
        return Tradability(symbol, TradabilityState.CLOSE_ONLY, reason)
    if trade_policy == TRADE_POLICY_DENIED:
        return Tradability(symbol, TradabilityState.DENIED, reason)
    if trade_policy != TRADE_POLICY_ALL:
        return Tradability(symbol, TradabilityState.UNKNOWN, f"trade_policy {trade_policy!r}")
    if forbid_reason is not None:
        return Tradability(symbol, TradabilityState.UNKNOWN,
                           f"trade_policy ALL with forbid_reason {forbid_reason!r}")
    if profile_status in BLOCKED_PROFILE_STATUSES:
        return Tradability(symbol, TradabilityState.NOT_TRADABLE,
                           f"profile status {profile_status}")
    if profile_status not in ENTRY_PROFILE_STATUSES:
        return Tradability(symbol, TradabilityState.UNKNOWN,
                           f"profile status {profile_status!r}")
    return Tradability(symbol, TradabilityState.OPEN)


# Keys of the trade instrument read (SDK `TradePolicy` docs; the body is UNPROVEN: no answer has
# been recorded yet, `tickr probe-tradability` records the first) and the profile's status.
TRADE_POLICY_KEY = "trade_policy"
FORBID_REASON_KEY = "forbid_reason"
PROFILE_STATUS_KEY = "status"
# The reads `WebullBroker.tradability` sends, one request each, in order.
TRADABILITY_ROUTES = (Route.PROFILES, Route.TRADE_INSTRUMENT)


def read_trade_instrument(body: Any, instrument_id: str) -> tuple[str, str | None]:
    """A trade instrument body -> (trade_policy, forbid_reason or None). Read strictly as the
    SDK names it, an object with `trade_policy`, because no answer has been recorded yet: any
    other shape (a `data` wrapper included), a missing policy, or another instrument's answer is
    refused, never guessed (the entry is then refused as TRADABILITY_UNKNOWN)."""
    where = f"trade instrument {instrument_id}"
    policy = _require(body, TRADE_POLICY_KEY, where)
    named = _optional(body, "instrument_id")
    if named is not None and str(named) != instrument_id:
        raise MalformedResponse(f"{where}: answer names instrument {named}")
    reason = _optional(body, FORBID_REASON_KEY)
    if not isinstance(policy, str) or not (reason is None or isinstance(reason, str)):
        raise MalformedResponse(f"{where}: trade_policy and forbid_reason must be strings")
    return policy, reason


# Names of the tradability probe's reads (`tickr probe-tradability`).
SOURCE_PROFILES = "profiles"
SOURCE_TRADE_INSTRUMENT = "trade-instrument"
