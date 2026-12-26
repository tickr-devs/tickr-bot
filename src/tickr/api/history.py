"""Read-only history for the local API: closed trades from the bot database, captured M1 bars.

The API never writes here. The database is opened read-only (it runs in WAL mode, so a reader
never blocks the bot's writer) and capture files are only read. Everything is per environment:
trades of runs in the configured environment, capture files under its folder.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from bisect import bisect_left
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from tickr.api import contract as api
from tickr.api import reasons
from tickr.api.after import AfterSettings, Closes, trade_after
from tickr.api.causes import safe_cause
from tickr.api.cleanday import JournalFold, clean_days
from tickr.api.journal import JournalDays
from tickr.api.performance import performance
from tickr.api.settled import DayBarsIndex, PastDayBuildFailed
from tickr.archive import existing
from tickr.calendar import (
    NEW_YORK,
    CalendarCause,
    CalendarRefused,
    SessionCalendar,
    ny_date_of,
)
from tickr.config import Config
from tickr.data.capture import (
    BARS_EXTENDED_FILE,
    BARS_FILE,
    DISCOVERY_FILE,
    SCREENER_FILE,
    CapturedBarsDays,
    CaptureError,
)
from tickr.engine.core import (
    OPEN_TRADE_STATES,
    ORDER_HELD,
    ORDER_OBSERVED,
    TRADE_OPENED,
    WINDOW_HANDED_OVER,
    Fence,
    Leg,
    OrderRow,
    ReduceState,
    SendState,
    TradeRow,
    order_from_row,
    trade_from_row,
)
from tickr.observers.log import DecisionLog
from tickr.risk.timers import WindowKind
from tickr.store import IN_LIST_LIMIT, MIGRATIONS, Store, marks
from tickr.types import Bar, OrderState
from tickr.version import recorded

ZERO = Decimal(0)
SYMBOL_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9./-]*$")
_DAY_DIR = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


def _bar_start(bar: Bar) -> datetime:
    return bar.start


class HistoryUnavailable(Exception):
    """History cannot be read right now; the message is the single cause."""


def average_fill_price(orders: list[OrderRow]) -> Decimal | None:
    """Fill-weighted average of the orders' fill prices, each the exact one when recorded
    (`OrderRow.fill_price`)."""
    filled = [(o.filled_quantity, o.fill_price) for o in orders if o.filled_quantity > 0]
    priced = [(quantity, price) for quantity, price in filled if price is not None]
    quantity = sum((q for q, _ in priced), ZERO)
    if quantity == 0:
        return None
    return sum((q * price for q, price in priced), ZERO) / quantity


def recorded_fees(orders: list[OrderRow]) -> Decimal | None:
    """The broker's fees on the orders that filled, as recorded (`OrderRow.fees_usd`); None
    while any of them is not recorded yet (never counted as free)."""
    total = ZERO
    for order in orders:
        if order.filled_quantity > 0:
            if order.fees_usd is None:
                return None
            total += order.fees_usd
    return total


def trade_net(orders: list[OrderRow], gross: Decimal) -> Decimal | None:
    """A closed trade's result after the broker's fees, as the daily loss counts it: the sum
    of its filled orders' settled cash amounts once every one is proven by the account's cash
    activity (the broker's own figure); before that, `gross` (fill prices, exact where
    recorded) less the recorded fees; None while any filled order's fees are not recorded, and
    for a trade with an order the operator resolved (its broker rows never agreed with it)."""
    if any(o.operator_resolved_at is not None for o in orders):
        return None
    filled = [o for o in orders if o.filled_quantity > 0]
    if filled and all(o.net_cash_usd is not None for o in filled):
        return sum((o.net_cash_usd for o in filled if o.net_cash_usd is not None), ZERO)
    fees = recorded_fees(orders)
    return None if fees is None else gross - fees


def total_net(trades: Iterable[api.DayTrade]) -> Decimal | None:
    """The sum of the trades' results after fees; None while any of them is unknown."""
    total = ZERO
    for trade in trades:
        if trade.result_net_usd is None:
            return None
        total += trade.result_net_usd
    return total


# The journal row that confirms a stop: a Detail read (`order-observed`) of one of the trade's
# stop orders showing it working at the broker. The same row `protection-latency` records as
# `stop_verified_at` (runtime/protection.py); the engine calls such a stop "verified".
OBSERVED = ORDER_OBSERVED
# A later unchanged read of a stop still working with nothing filled (journaled at most once per
# `[orders] stop_held_proof_seconds`): extends the window MAE/MFE prove the shares were held.
HELD = ORDER_HELD
INTENT = "order-intent"  # written before an order is sent
_WORKING = (str(OrderState.ACCEPTED), str(OrderState.PARTIALLY_FILLED))


class MalformedJournal(ValueError):
    """A journal row lacks what the metrics read; the message is the cause."""


@dataclass(frozen=True)
class FillTimes:
    """Journal times of one trade. Webull Detail has no fill time and `order-observed` is
    written only when a read shows a change, so every time here is when the journal proves
    something, which may be later than the event itself."""

    first_fill: datetime | None  # first entry read showing filled quantity > 0
    first_fill_quantity: Decimal  # the filled quantity that read showed (0 without one)
    stop_confirmed: datetime | None  # first stop read showing it working, after first_fill
    last_exit_fill: datetime | None  # last sell read (stop or exit) showing more filled
    # Latest moment the journal proves no share had been sold yet: the earliest, over the sell
    # orders that sold shares, of a close's send intent or a stop's last read showing it
    # unfilled (`order-observed` or `order-held`, filled quantity 0 and no earlier read showing
    # a fill). None when a sell order that sold has no such row.
    held_until: datetime | None


def _parsed(row: Any) -> tuple[datetime, dict[str, Any]]:
    try:
        return datetime.fromisoformat(row["at_utc"]), json.loads(row["body"])
    except (ValueError, TypeError) as exc:
        raise MalformedJournal(f"journal row {row['seq']} ({row['kind']} {row['key']}): "
                               f"{type(exc).__name__}") from exc


def _observed(row: Any, body: dict[str, Any]) -> tuple[Decimal, str]:
    try:
        return Decimal(str(body["filled_quantity"])), str(body["state"])
    except (KeyError, ArithmeticError) as exc:
        raise MalformedJournal(f"journal row {row['seq']} ({row['kind']} {row['key']}): "
                               f"{type(exc).__name__}") from exc


def _watched(store: Store, trade: Any) -> bool:
    """A trade the bot protected with its own watched stop: one that began in an extended
    window, the `from` of its first `window-handed-over` row, else its window now (a
    pre-market trade handed to the regular session before its broker stop was seen included).
    A trade that began in the regular session had a broker stop to verify, so a hand-over to
    the post-market never turns its missing broker stop into a watched one."""
    rows = store.query("SELECT seq, at_utc, kind, key, body FROM journal WHERE kind = ? AND "
                       "key = ? ORDER BY seq LIMIT 1", (WINDOW_HANDED_OVER, trade["trade_id"]))
    if not rows:
        return trade["trading_window"] != WindowKind.REGULAR
    first = _parsed(rows[0])[1].get("from")
    if not isinstance(first, str):
        raise MalformedJournal(f"journal row {rows[0]['seq']} ({WINDOW_HANDED_OVER} "
                               f"{trade['trade_id']}): no window it was handed from")
    return first != WindowKind.REGULAR


def fill_times(store: Store, orders: list[OrderRow]) -> FillTimes:
    """Raises MalformedJournal for a row it cannot read; callers show null instead."""
    legs = {o.client_order_id: o.leg for o in orders}
    rows = store.query(
        f"SELECT seq, at_utc, kind, key, body FROM journal WHERE kind IN (?, ?, ?) AND key IN "
        f"({', '.join('?' for _ in legs)}) ORDER BY seq", (OBSERVED, HELD, INTENT, *legs)
    ) if legs else []
    first = stop = last = None
    first_quantity = ZERO
    filled: dict[str, Decimal] = {}
    intent: dict[str, datetime] = {}
    unfilled: dict[str, datetime] = {}  # a stop's last read still showing nothing filled
    for row in rows:
        cid = row["key"]
        at, body = _parsed(row)
        if row["kind"] == INTENT:
            intent.setdefault(cid, at)
            continue
        quantity, state = _observed(row, body)
        if row["kind"] == HELD:
            # Proof only: never a fill, a confirmation or a change. After a read showing a
            # fill it proves nothing about the full quantity.
            if (legs[cid] is Leg.STOP and quantity == 0 and filled.get(cid, ZERO) == 0
                    and state in _WORKING):
                unfilled[cid] = at
            continue
        more = quantity > filled.get(cid, ZERO)
        filled[cid] = quantity
        if legs[cid] is Leg.ENTRY:
            if first is None and quantity > 0:
                first, first_quantity = at, quantity
            continue
        if legs[cid] is Leg.STOP and first is not None and stop is None and state in _WORKING:
            stop = at
        if quantity == 0 and legs[cid] is Leg.STOP:
            unfilled[cid] = at
        if more:
            last = at
    proofs = [unfilled.get(o.client_order_id) if o.leg is Leg.STOP
              else intent.get(o.client_order_id)
              for o in orders if o.leg is not Leg.ENTRY and o.filled_quantity > 0]
    held = None if not proofs or None in proofs else min(p for p in proofs if p is not None)
    return FillTimes(first, first_quantity, stop, last, held)


def _minute(at: datetime) -> datetime:
    return at.replace(second=0, microsecond=0)


def excursions(bars: Sequence[api.BarV1], entry: Decimal, quantity: Decimal,
               exits: Sequence[Decimal], times: FillTimes,
               ) -> tuple[Decimal | None, Decimal | None]:
    """(MAE, MFE) in USD as a lower bound (docs/api.md, "Per-trade metrics"): prices certainly
    traded while shares were held, times a quantity certainly held. Prices: the entry fill
    price, the exit fill prices, and the M1 bars that start after the minute of the first
    entry fill read and end by the minute of `held_until` (none when that is unknown).
    Quantity: the smaller of the first entry fill read's quantity and `quantity` (what was
    sold). The bars of the first fill read's minute and of the last exit fill read's minute
    must be captured, as proof the capture covered the trade: (None, None) without them."""
    start, end = times.first_fill, times.last_exit_fill
    if start is None or end is None or not exits or times.first_fill_quantity <= 0:
        return None, None
    first, last = _minute(start), _minute(end)
    if not {first, last} <= {b.start for b in bars}:
        return None, None
    bound = first if times.held_until is None else _minute(times.held_until)
    inner = [b for b in bars if first < b.start < bound]
    held = min(times.first_fill_quantity, quantity)
    low = min([entry, *exits, *(b.low for b in inner)])
    high = max([entry, *exits, *(b.high for b in inner)])
    return (low - entry) * held, (high - entry) * held


def trade_metrics(store: Store, trade: api.DayTrade,
                  bars: Sequence[api.BarV1] | None) -> api.DayTrade:
    """`trade` with its display metrics (docs/api.md, "Per-trade metrics"); `bars` None
    leaves MAE and MFE null. Raises MalformedJournal. Display only: never on the daily-loss
    or trading path."""
    orders = [order_from_row(o) for o in store.query(
        "SELECT * FROM orders WHERE trade_id = ? ORDER BY rowid", (trade.trade_id,))]
    times = fill_times(store, orders)
    confirmed = (None if times.first_fill is None or times.stop_confirmed is None
                 else api.seconds_between(times.first_fill, times.stop_confirmed))
    mae = mfe = None
    if bars is not None:
        exits = [o.fill_price for o in orders if o.leg is not Leg.ENTRY
                 and o.filled_quantity > 0 and o.fill_price is not None]
        mae, mfe = excursions(bars, trade.entry_price, trade.quantity, exits, times)
    return replace(trade, stop_confirmed_after_seconds=confirmed, mae_usd=mae, mfe_usd=mfe)


# Entry send (docs/api.md, "Entry send"): the engine journals `order-<SendState>` for every
# change of an order's send state: `order-intent` before the send, `order-attempted` just
# before the HTTP call, then the outcome.
_SEND_KINDS = {f"order-{state}": state for state in SendState}
NO_ENTRY = api.EntrySend(None, None, None, None, None, None, None)
NOT_READ = "not read on this path"  # the daily-loss path never reads the journal


def _send_outcome(states: list[SendState]) -> SendState | None:
    """The state the send itself recorded: the row after the first attempt (acknowledged,
    refused or unknown); without an attempt, the row after the intent (absent when recovery
    found it never attempted); with no such row yet, that last state (intent or attempted).
    A later resolution by a broker read (unknown -> acknowledged) does not change it."""
    for anchor in (SendState.ATTEMPTED, SendState.INTENT):
        if anchor in states:
            at = states.index(anchor)
            return states[at + 1] if at + 1 < len(states) else anchor
    return states[-1] if states else None


def trade_strategy(store: Store, trade_id: str) -> api.StrategyId | None:
    """The strategy (name, version, settings version) whose decision opened the trade, from
    its `trade-opened` row; None for a manual trade or one opened before the bot journaled it
    (the settings version alone is None for a trade opened before it was journaled). Raises
    MalformedJournal for a row it cannot read. Display only."""
    rows = store.query("SELECT seq, at_utc, kind, key, body FROM journal WHERE kind = ? AND "
                       "key = ? ORDER BY seq", (TRADE_OPENED, trade_id))
    if len(rows) != 1:
        if rows:
            raise MalformedJournal(f"trade {trade_id} has {len(rows)} {TRADE_OPENED} rows")
        return None
    _, body = _parsed(rows[0])
    name, version = body.get("strategy"), body.get("strategy_version")
    if name is None and version is None:
        return None
    if not isinstance(name, str) or not isinstance(version, str):
        raise MalformedJournal(f"trade {trade_id}: {TRADE_OPENED} strategy {name!r} "
                               f"version {version!r}")
    settings_version = body.get("settings_version")
    if settings_version is not None and not isinstance(settings_version, str):
        raise MalformedJournal(f"trade {trade_id}: {TRADE_OPENED} settings_version "
                               f"{settings_version!r}")
    return api.StrategyId(name, version, settings_version)


DAILY_LOSS_LIMIT = "risk.max_daily_loss_usd"  # its key in a settings version's platform part
DAILY_LOSS_PERCENT = "risk.max_daily_loss_percent"


def recorded_settings(store: Store, settings_version: str) -> dict[str, Any] | None:
    """The values kept with `settings_version` (tickr.settings_version: `platform` and `model`),
    exact numbers included; None when that version is not recorded."""
    rows = store.query("SELECT contents FROM settings_versions WHERE settings_version = ?",
                       (settings_version,))
    if not rows:
        return None
    contents: dict[str, Any] = json.loads(rows[0]["contents"], parse_float=Decimal)
    return contents


def entry_send(store: Store, trade_id: str) -> tuple[api.EntrySend, str | None]:
    """The trade's entry send as journaled, and why any field is null (None when none is).
    Raises MalformedJournal for a row it cannot read. Display only: never on the daily-loss
    or trading path."""
    entries = [order_from_row(o) for o in store.query(
        "SELECT * FROM orders WHERE trade_id = ? AND leg = ? ORDER BY rowid",
        (trade_id, str(Leg.ENTRY)))]
    if len(entries) != 1:
        return NO_ENTRY, f"trade {trade_id} has {len(entries)} entry orders, expected 1"
    cid = entries[0].client_order_id
    kinds = (*_SEND_KINDS, OBSERVED)
    marks = ", ".join("?" for _ in kinds)
    rows = store.query("SELECT seq, at_utc, kind, key, body FROM journal WHERE kind IN "
                       f"({marks}) AND key = ? ORDER BY seq", (*kinds, cid))
    intent = sent = filled = None
    states: list[SendState] = []
    for row in rows:
        at, body = _parsed(row)
        if row["kind"] == OBSERVED:
            quantity, _ = _observed(row, body)
            if filled is None and quantity > 0:
                filled = at
            continue
        state = _SEND_KINDS[row["kind"]]
        states.append(state)
        if state is SendState.INTENT and intent is None:
            intent = at
        elif state is SendState.ATTEMPTED and sent is None:
            sent = at
    outcome = _send_outcome(states)
    causes = [text for missing, text in (
        (intent is None, "no order-intent row"),
        (sent is None, "never attempted: no order-attempted row"),
        (filled is None, "no order-observed row shows the entry filled")) if missing]
    entry = api.EntrySend(cid, intent, sent,
                          None if outcome is None else api.SendOutcome(outcome),
                          api.SendOutcome(states[-1]) if states else None,
                          states.count(SendState.ATTEMPTED), filled)
    return entry, "; ".join(causes) or None


def close_window(day: date) -> tuple[str, str]:
    """A text range of stored UTC times (`Store.stamp()`) that holds every time on New York
    date `day`, a calendar day wider on each side, so the close-time index narrows the read to
    a few days of rows whatever offset a row carries; callers still check the exact date."""
    return (day - timedelta(days=1)).isoformat(), (day + timedelta(days=2)).isoformat()


def orders_of(store: Store, trade_ids: Sequence[str]) -> dict[str, list[OrderRow]]:
    """The orders of these trades in send order, a bounded number of queries however many
    trades (one per `IN_LIST_LIMIT` trades, not one per trade; backlog T17)."""
    found: dict[str, list[OrderRow]] = {}
    for start in range(0, len(trade_ids), IN_LIST_LIMIT):
        part = trade_ids[start:start + IN_LIST_LIMIT]
        for row in store.query(f"SELECT * FROM orders WHERE trade_id IN ({marks(part)}) "
                               "ORDER BY rowid", tuple(part)):
            order = order_from_row(row)
            found.setdefault(order.trade_id, []).append(order)
    return found


def closed_trades(store: Store, environment: str | None = None,
                  closed_on: date | None = None) -> list[api.DayTrade]:
    """Closed trades that had fills, oldest close first, with their gross result.

    `environment` limits them to runs of that environment; None takes every run (the bot's own
    database view). `closed_on` keeps only trades closed that New York date (checked before
    their orders are read, so the bot's per-step call stays cheap). Quantity is what was
    sold; prices are fill-weighted averages."""
    # The code version is the opening run's own record (`runs.code_version`), never re-derived.
    low, high = ("", "~") if closed_on is None else close_window(closed_on)
    if environment is None:
        rows = store.query("SELECT t.*, r.code_version AS run_code_version FROM trades t "
                           "LEFT JOIN runs r ON r.run_id = t.run_id "
                           "WHERE t.closed_at >= ? AND t.closed_at < ? "
                           "ORDER BY t.closed_at, t.trade_id", (low, high))
    else:
        rows = store.query("SELECT t.*, r.code_version AS run_code_version FROM trades t "
                           "JOIN runs r ON r.run_id = t.run_id "
                           "WHERE r.environment = ? AND t.closed_at >= ? AND t.closed_at < ? "
                           "ORDER BY t.closed_at, t.trade_id", (environment, low, high))
    if closed_on is not None:
        rows = [row for row in rows
                if ny_date_of(datetime.fromisoformat(row["closed_at"])) == closed_on]
    by_trade = orders_of(store, [row["trade_id"] for row in rows])
    result = []
    for row in rows:
        orders = by_trade.get(row["trade_id"], [])
        entries = [o for o in orders if o.leg is Leg.ENTRY]
        sells = [o for o in orders if o.leg is not Leg.ENTRY]
        entry_price, exit_price = average_fill_price(entries), average_fill_price(sells)
        quantity = sum((o.filled_quantity for o in sells), ZERO)
        if entry_price is None or exit_price is None or quantity == 0:
            continue  # never filled: not a trade
        stops = [o.stop_price for o in orders if o.leg is Leg.STOP and o.stop_price is not None]
        result.append(api.DayTrade(
            trade_id=row["trade_id"], symbol=row["symbol"], quantity=quantity,
            entry_price=entry_price, exit_price=exit_price,
            opened_at=datetime.fromisoformat(row["opened_at"]),
            closed_at=datetime.fromisoformat(row["closed_at"]),
            exit_reason=row["close_cause"], stop_price=stops[0] if stops else None,
            planned_loss_usd=Decimal(row["planned_loss_usd"]),
            result_gross_usd=(exit_price - entry_price) * quantity,
            result_net_usd=trade_net(orders, (exit_price - entry_price) * quantity),
            # Display metrics are never read here (see `trade_metrics`): this path feeds the
            # daily-loss check and stays as it was.
            stop_confirmed_after_seconds=None, mae_usd=None, mfe_usd=None,
            entry=NO_ENTRY, entry_cause=NOT_READ, prices_after=(), prices_after_cause=NOT_READ,
            overshoot_usd=None, overshoot_r=None, overshoot_cause=NOT_READ, strategy=None,
            code_version=(None if row["run_code_version"] is None
                          else recorded(row["run_code_version"]))))
    return result


# Calendar refusals that answer "no session that date"; any other is "not known".
_NO_SESSION = frozenset({CalendarCause.WEEKEND, CalendarCause.HOLIDAY})


def day_session(calendar: SessionCalendar | None, day: date) -> api.DaySession | None:
    """`day`'s session in the calendar; None when there is no calendar or it cannot answer."""
    if calendar is None:
        return None
    try:
        market = calendar.day(day)
    except CalendarRefused as refused:
        return api.DaySession.NONE if refused.cause in _NO_SESSION else None
    return api.DaySession.HALF if market.half_day else api.DaySession.REGULAR


@dataclass(frozen=True)
class HistoryPaths:
    environment: str
    database: Path
    capture: Path  # <capture_dir>/<environment>
    calendar: Path  # the session calendar's folder (clean-day verdicts)
    reconcile_max_gap_seconds: Decimal  # [orders]: clean-day verdicts
    decisions: Path  # <decisions_dir>/<environment>

    @classmethod
    def from_config(cls, config: Config) -> HistoryPaths:
        data = config.root / config.run.data_dir
        return cls(config.environment_name, config.database,
                   data / config.market_data.capture_dir / config.environment_name,
                   (config.root / config.session.calendar_file).parent,
                   config.orders.reconcile_max_gap_seconds,
                   DecisionLog.from_config(config).directory)


# Fences on one of a closing trade's orders that stop the close from going on by itself.
_STALLED_CLOSE_FENCES = (Fence.CANCEL_UNKNOWN, Fence.CANCEL_FAILED, Fence.CANCEL_NOT_SENT,
                         Fence.DETAIL_UNREADABLE)


def close_of(trade: TradeRow, orders: Sequence[OrderRow],
             fences: dict[str, str],
             scale_outs: Collection[str] = ()) -> api.PositionCloseV1 | None:
    """Where the close of `trade` is: a stuck close first (its fence says why and since when),
    then a closing order working, then a close asked whose stop is still being cancelled (the
    exit path sends the close only once the stop is gone); None while no close is asked or
    stuck. `fences` maps each fence name to when it was set; `scale_outs` names the exit orders
    that were partial sales of the trade and no part of its close (`_scale_outs`)."""
    exits = [o for o in orders if o.leg is Leg.EXIT and o.client_order_id not in scale_outs]
    sold = sum((o.filled_quantity for o in exits), Decimal(0))
    for fence, step in ((Fence.EXIT_REFUSED, api.CloseStep.REFUSED),
                        (Fence.EXIT_NOT_FILLED, api.CloseStep.NOT_FILLED),
                        (Fence.MARKET_CLOSED, api.CloseStep.HELD)):
        set_at = fences.get(f"{fence}:{trade.trade_id}")
        if set_at is not None:
            return api.PositionCloseV1(trade.symbol, step, sold, datetime.fromisoformat(set_at))
    if any(o.live for o in exits):
        return api.PositionCloseV1(trade.symbol, api.CloseStep.SELLING, sold, None)
    # A cancel of one of the trade's orders that the broker never confirmed, or an order whose
    # Detail cannot be read: the close cannot go on by itself, so it is stuck from that fence on
    # instead of lingering at its first step. The stop's comes first: until it is known to be off
    # nothing is sold.
    stalled = [(o.leg is not Leg.STOP, set_at) for o in orders for fence in _STALLED_CLOSE_FENCES
               if (set_at := fences.get(f"{fence}:{o.client_order_id}")) is not None]
    if trade.exit_requested is not None and stalled:
        other, set_at = min(stalled)
        return api.PositionCloseV1(
            trade.symbol, api.CloseStep.NOT_FILLED if other else api.CloseStep.STOP_UNCONFIRMED,
            sold, datetime.fromisoformat(set_at))
    if trade.exit_requested is not None:
        return api.PositionCloseV1(trade.symbol, api.CloseStep.CANCELLING_STOP, sold, None)
    return None


def _scale_outs(store: Store, trade: TradeRow) -> set[str]:
    """The partial sales of `trade` that are no part of its close: one that ended before a close
    was asked (its `reduce-done` row says what it sold), or works while none is. A sale still
    working when a close is asked is taken over by it (`Engine._exit_step`) and counts."""
    if trade.reduce_state is None:
        return set()
    working = trade.reduce_state is ReduceState.SENT and trade.exit_requested is None
    ended = any("sold" in r.body
                for r in store.journal(f"reduce-{ReduceState.DONE}", trade.trade_id))
    if not working and not ended:
        return set()
    return {r.body["client_order_id"]
            for r in store.journal(f"reduce-{ReduceState.SENT}", trade.trade_id)}


class History:
    """Answers GET /days, /days/<date>, /bars and /performance. Thread safe; caches the last
    bars file read. Without `after`, day-v1 trades carry no prices after and no overshoot."""

    def __init__(self, paths: HistoryPaths, after: AfterSettings | None = None,
                 bars: CapturedBarsDays | None = None,
                 bars_index: DayBarsIndex | None = None) -> None:
        self.paths = paths
        self.captured_bars = bars or CapturedBarsDays()  # the server's shared reader
        # A past day's bars by symbol on disk (api/settled.py); None = always the bars file.
        self.bars_index = bars_index
        self.after = after
        self.closes = None if after is None else Closes(after.calendar)
        self._lock = threading.Lock()
        self._session_calendar: SessionCalendar | None = None
        # The clean-day journal fold, extended per request with the new rows only (T17).
        self._fold = JournalFold(paths.environment)
        self._journal_days = JournalDays()
        self._fold_lock = threading.Lock()

    # ------------------------------------------------------------ sources

    def _open(self) -> Store | None:
        """The database read-only, None while none exists; the caller closes it."""
        if not self.paths.database.exists():
            return None
        try:
            store = Store.open_readonly(self.paths.database)
        except sqlite3.Error as exc:
            raise HistoryUnavailable(f"database unreadable ({type(exc).__name__})") from exc
        try:
            version = store.schema_version
        except sqlite3.Error as exc:
            store.close()
            raise HistoryUnavailable(f"database unreadable ({type(exc).__name__})") from exc
        if version != len(MIGRATIONS):
            store.close()
            raise HistoryUnavailable(
                f"database schema v{version}, this API reads v{len(MIGRATIONS)}")
        return store

    def position_closes(self) -> tuple[api.PositionCloseV1, ...]:
        """Every open trade whose close is under way or stuck (`close_of`), oldest first; none
        while the database does not exist."""
        store = self._open()
        if store is None:
            return ()
        try:
            trades = [trade_from_row(r) for r in store.query(
                f"SELECT * FROM trades WHERE state IN ({marks(OPEN_TRADE_STATES)}) "
                "ORDER BY opened_at, trade_id", OPEN_TRADE_STATES)]
            fences = {r["name"]: r["set_at"] for r in store.query(
                "SELECT name, set_at FROM fences")}
            found = []
            for trade in trades:
                orders = [order_from_row(r) for r in store.query(
                    "SELECT * FROM orders WHERE trade_id = ? ORDER BY rowid", (trade.trade_id,))]
                close = close_of(trade, orders, fences, _scale_outs(store, trade))
                if close is not None:
                    found.append(close)
            return tuple(found)
        finally:
            store.close()

    def position_mismatches(self) -> tuple[api.PositionMismatchV1, ...]:
        """Every open trade whose quantity-mismatch fence is on, with the quantities its cause
        names, oldest first; a cause in another shape is left out (the fence itself still
        shows). None while the database does not exist."""
        store = self._open()
        if store is None:
            return ()
        try:
            causes = {r["name"]: r["cause"] for r in store.query(
                "SELECT name, cause FROM fences WHERE name LIKE ?",
                (f"{Fence.QUANTITY_MISMATCH}:%",))}
            found = []
            for row in store.query(
                    f"SELECT trade_id, symbol FROM trades WHERE state IN "
                    f"({marks(OPEN_TRADE_STATES)}) ORDER BY opened_at, trade_id",
                    OPEN_TRADE_STATES):
                name = f"{Fence.QUANTITY_MISMATCH}:{row['trade_id']}"
                if name not in causes:
                    continue
                params = reasons.fence_reason(name, causes[name]).params
                if "held" in params and "expected" in params:
                    found.append(api.PositionMismatchV1(
                        row["symbol"], Decimal(params["expected"]), Decimal(params["held"])))
            return tuple(found)
        finally:
            store.close()

    def entries(self, day: date, today: date) -> tuple[api.FlowStopV1, ...]:
        """Trades of this environment opened on `day` whose entry filled, oldest first, each
        with its stop as the journal proves it (`fill_times`, the same rows as
        `stop_confirmed_after_seconds`): `verified` once seen working; else `pending` while
        the trade is open today, `never_verified` once it is closed or the day is past;
        `watched` instead of both for a trade held outside the regular session, whose stop the
        bot watched (`_watched`); else `refused` instead of both when the broker refused one of
        its stops."""
        store = self._open()
        if store is None:
            return ()
        # `opened_at` is written by Store.stamp() as UTC ISO text, so text order is time order.
        start, end = (datetime.combine(d, time(), NEW_YORK).astimezone(UTC).isoformat()
                      for d in (day, day + timedelta(days=1)))
        try:
            found = []
            for row in store.query(
                    "SELECT t.trade_id, t.symbol, t.opened_at, t.closed_at, t.trading_window "
                    "FROM trades t "
                    "JOIN runs r ON r.run_id = t.run_id WHERE r.environment = ? "
                    "AND t.opened_at >= ? AND t.opened_at < ? ORDER BY t.opened_at, t.trade_id",
                    (self.paths.environment, start, end)):
                if ny_date_of(datetime.fromisoformat(row["opened_at"])) != day:
                    continue  # a row not in Store.stamp() form; never seen, kept as a guard
                orders = [order_from_row(o) for o in store.query(
                    "SELECT * FROM orders WHERE trade_id = ? ORDER BY rowid", (row["trade_id"],))]
                if not any(o.leg is Leg.ENTRY and o.filled_quantity > 0 for o in orders):
                    continue
                closed = (None if row["closed_at"] is None
                          else datetime.fromisoformat(row["closed_at"]))
                try:
                    times = fill_times(store, orders)
                    watched = times.stop_confirmed is None and _watched(store, row)
                except MalformedJournal:
                    found.append(api.FlowStopV1(row["trade_id"], row["symbol"],
                                                api.FlowStopState.UNKNOWN, closed_at=closed))
                    continue
                open_today = day == today and row["closed_at"] is None
                refused = any(o.leg is Leg.STOP and (o.send_state is SendState.REFUSED
                                                      or o.broker_state is OrderState.REJECTED)
                              for o in orders)
                state = (api.FlowStopState.VERIFIED if times.stop_confirmed is not None
                         else api.FlowStopState.WATCHED if watched
                         else api.FlowStopState.REFUSED if refused
                         else api.FlowStopState.PENDING if open_today
                         else api.FlowStopState.NEVER_VERIFIED)
                found.append(api.FlowStopV1(row["trade_id"], row["symbol"], state,
                                            times.first_fill, times.stop_confirmed, closed))
            return tuple(found)
        except sqlite3.Error as exc:
            raise HistoryUnavailable(f"database unreadable ({type(exc).__name__})") from exc
        finally:
            store.close()

    def _read_db(self, metrics_of: tuple[date, date] | None = None,
                 ) -> tuple[list[api.DayTrade], set[date]]:
        """Closed trades and New York dates of bot runs; none while no database exists.
        `metrics_of` (day, today): only the trades closed that day, with their display
        metrics (one day's answer reads that day's trades, not the whole history)."""
        store = self._open()
        if store is None:
            return [], set()
        try:
            trades = closed_trades(store, self.paths.environment,
                                   None if metrics_of is None else metrics_of[0])
            if metrics_of is not None:
                trades = [self._with_metrics(store, t, *metrics_of) for t in trades]
            runs = {ny_date_of(datetime.fromisoformat(r["started_at"])) for r in store.query(
                "SELECT started_at FROM runs WHERE environment = ?", (self.paths.environment,))}
            return trades, runs
        except sqlite3.Error as exc:
            raise HistoryUnavailable(f"database unreadable ({type(exc).__name__})") from exc
        finally:
            store.close()

    def _with_metrics(self, store: Store, trade: api.DayTrade, day: date,
                      today: date) -> api.DayTrade:
        if ny_date_of(trade.closed_at) != day:
            return trade
        # Display only: an unreadable journal row shows null, each part on its own.
        try:
            entry, cause = entry_send(store, trade.trade_id)
        except MalformedJournal as exc:
            entry, cause = NO_ENTRY, f"journal unreadable: {safe_cause(exc)}"
        try:
            strategy = trade_strategy(store, trade.trade_id)
        except MalformedJournal:
            strategy = None
        trade = replace(trade, entry=entry, entry_cause=cause, strategy=strategy)
        bars = self._bars_of(trade.symbol, day, today)
        if self.after is not None and self.closes is not None:
            trade = trade_after(trade, bars, self.closes.close(day, bars), self.after)
        try:
            return trade_metrics(store, trade, bars)
        except MalformedJournal:
            return trade

    def _capture_days(self) -> set[date]:
        if not self.paths.capture.is_dir():
            return set()
        return {date.fromisoformat(p.name) for p in self.paths.capture.iterdir()
                if p.is_dir() and _DAY_DIR.match(p.name)}

    def _bars_file(self, day: date) -> Path | None:
        """The day's captured bars file that keys its index: the regular session's, else the
        pre-market's and post-market's (plain or archived); None when there is neither."""
        folder = self.paths.capture / day.isoformat()
        return existing(folder / BARS_FILE) or existing(folder / BARS_EXTENDED_FILE)

    def _bars_by_symbol(self, day: date, today: date) -> dict[str, tuple[Bar, ...]]:
        """The whole trading day's captured bars (04:00 to 20:00 when the bot ran then)."""
        try:
            # Today's files may be half way through a line the bot is writing.
            found = self.captured_bars.whole_day(self.paths.capture / day.isoformat(),
                                                 open_tail=day == today)
            return {} if found is None else found
        except (CaptureError, OSError) as exc:
            raise HistoryUnavailable(f"capture file unreadable ({type(exc).__name__})") from exc

    def _bars_on(self, day: date, today: date) -> dict[str, tuple[Bar, ...]]:
        """Each symbol's captured bars that start on New York date `day`. A day's capture file
        holds the bars received that day, and the first reads of a session reach back into the
        sessions before it (a read returns the last `[market_data] bars_per_symbol` minutes):
        those belong to their own date, never to this day's chart, trades or symbols. The
        simulations read the whole file (their history); this view does not."""
        first = datetime.combine(day, time(), NEW_YORK)
        after = datetime.combine(day + timedelta(days=1), time(), NEW_YORK)
        on_day: dict[str, tuple[Bar, ...]] = {}
        for symbol, bars in self._bars_by_symbol(day, today).items():
            # Each symbol's bars are in start order (CapturedBarsDays): cut, never scan.
            low = bisect_left(bars, first, key=_bar_start)
            high = bisect_left(bars, after, lo=low, key=_bar_start)
            if high > low:
                on_day[symbol] = bars[low:high]
        return on_day

    def _bars_v1_on(self, day: date, today: date) -> dict[str, list[api.BarV1]]:
        return {symbol: [api.BarV1(b.start, b.open, b.high, b.low, b.close, b.volume)
                         for b in bars] for symbol, bars in self._bars_on(day, today).items()}

    def _index_build(self, day: date, today: date) -> dict[str, list[api.BarV1]]:
        """The bars a past day's index is built from; the shared reader's parse of that day is
        dropped after, since the index on disk answers from then on."""
        try:
            return self._bars_v1_on(day, today)
        finally:
            self.captured_bars.release_past()

    def _indexed(self, day: date, today: date) -> Path | None:
        """The bars file of past `day` when its bars are read through the index; None for
        today (still written), without an index, or without a bars file."""
        if self.bars_index is None or day >= today:
            return None
        return self._bars_file(day)

    def index_bars(self, day: date, today: date) -> None:
        """Index past `day`'s captured bars with the present code, where there are any."""
        path = self._indexed(day, today)
        if path is None or self.bars_index is None:
            return
        try:
            self.bars_index.refresh(day, path, lambda: self._index_build(day, today))
        except PastDayBuildFailed as exc:
            raise HistoryUnavailable(safe_cause(exc)) from exc
        except (OSError, ValueError) as exc:
            raise HistoryUnavailable(f"bars index unreadable ({type(exc).__name__})") from exc

    def _symbols_on(self, day: date, today: date) -> tuple[str, ...]:
        """The symbols with captured bars that start on `day`, sorted."""
        path = self._indexed(day, today)
        if path is None or self.bars_index is None:
            return tuple(sorted(self._bars_on(day, today)))
        try:
            return self.bars_index.symbols(day, path, lambda: self._index_build(day, today))
        except PastDayBuildFailed as exc:
            raise HistoryUnavailable(safe_cause(exc)) from exc
        except (OSError, ValueError) as exc:
            raise HistoryUnavailable(f"bars index unreadable ({type(exc).__name__})") from exc

    def _bars_of(self, symbol: str, day: date, today: date) -> list[api.BarV1]:
        path = self._indexed(day, today)
        if path is None or self.bars_index is None:
            return [api.BarV1(bar.start, bar.open, bar.high, bar.low, bar.close, bar.volume)
                    for bar in self._bars_on(day, today).get(symbol, ())]
        try:
            return self.bars_index.bars(day, path, lambda: self._index_build(day, today), symbol)
        except PastDayBuildFailed as exc:
            raise HistoryUnavailable(safe_cause(exc)) from exc
        except (OSError, ValueError) as exc:
            raise HistoryUnavailable(f"bars index unreadable ({type(exc).__name__})") from exc

    # ------------------------------------------------------------ answers

    @staticmethod
    def _of_day(trades: Iterable[api.DayTrade], day: date) -> list[api.DayTrade]:
        return [t for t in trades if ny_date_of(t.closed_at) == day]

    def _calendar(self) -> SessionCalendar | None:
        """The session calendar, loaded once; None when it cannot be read (no day is clean
        then: the verdict says why)."""
        with self._lock:
            if self._session_calendar is None:
                try:
                    self._session_calendar = SessionCalendar.load(self.paths.calendar)
                except (CalendarRefused, OSError):
                    return None
            return self._session_calendar

    def in_trading_day(self, now: datetime) -> bool:
        """Whether `now` is in the hours the bot runs (pre-market open to extended close);
        False on a weekend or holiday. HistoryUnavailable when the calendar cannot say."""
        calendar = self._calendar()
        if calendar is None:
            raise HistoryUnavailable("session calendar unreadable")
        try:
            return calendar.day_at(now).in_trading_day(now)
        except CalendarRefused as exc:
            if exc.cause in _NO_SESSION:
                return False
            raise HistoryUnavailable(f"session calendar: {safe_cause(exc)}") from exc

    def _clean(self, dates: set[date], today: date) -> dict[date, api.CleanDay]:
        calendar = self._calendar()
        store = self._open()
        try:
            with self._fold_lock:
                return clean_days(store, self.paths.environment, dates, today, calendar,
                                  self.paths.reconcile_max_gap_seconds, self._fold)
        except sqlite3.Error as exc:
            raise HistoryUnavailable(f"database unreadable ({type(exc).__name__})") from exc
        finally:
            if store is not None:
                store.close()

    def _journaled(self) -> frozenset[date]:
        """The New York dates the journal has rows of (what GET /events reads): a run started the
        day before and one whose rows a verdict cannot read count too."""
        store = self._open()
        if store is None:
            return frozenset()
        try:
            with self._fold_lock:
                return self._journal_days.read(store)
        except sqlite3.Error as exc:
            raise HistoryUnavailable(f"database unreadable ({type(exc).__name__})") from exc
        finally:
            store.close()

    def past_days_with_bars(self, today: date) -> list[date]:
        """The New York dates before `today` with captured bars, newest first (a weekend day
        the bot only started on has a capture folder without any)."""
        return [d for d in sorted(self._capture_days(), reverse=True)
                if d < today and self._bars_file(d) is not None]

    def bars_indexed(self, day: date, today: date) -> bool:
        """Whether past `day`'s bars are indexed on disk by the present code."""
        path = self._indexed(day, today)
        return path is not None and self.bars_index is not None and (
            self.bars_index.kept(day, path))

    def _parts(self, day: date, today: date, ran: bool) -> tuple[api.DayPart, ...]:
        """What the bot has of `day`, by the files and rows that exist (nothing is parsed).
        `ran`: the journal holds rows of that date."""
        folder = self.paths.capture / day.isoformat()
        has = {
            api.DayPart.LIVE: day == today,
            api.DayPart.EVENTS: ran,
            api.DayPart.BARS: self._bars_file(day) is not None,
            api.DayPart.SCREENERS: existing(folder / SCREENER_FILE) is not None,
            api.DayPart.SYMBOLS: existing(folder / DISCOVERY_FILE) is not None,
            api.DayPart.DECISIONS: existing(
                DecisionLog(self.paths.decisions).path(day)) is not None}
        return tuple(part for part in api.DayPart if has[part])

    def settings_of(self, settings_version: str) -> dict[str, Any] | None:
        """`recorded_settings` from the bot's database; None while there is none."""
        store = self._open()
        if store is None:
            return None
        try:
            return recorded_settings(store, settings_version)
        except sqlite3.Error as exc:
            raise HistoryUnavailable(f"database unreadable ({type(exc).__name__})") from exc
        finally:
            store.close()

    def _daily_loss_limit(self, of_day: Sequence[api.DayTrade]) -> Decimal | None:
        """`DayV1.max_daily_loss_usd` of the day's closed trades, oldest close first. With a
        percent of equity set too, the limit in force was the smaller of the two, and the equity
        is not recorded: None, never the USD setting alone."""
        version = next((t.strategy.settings_version for t in reversed(of_day)
                        if t.strategy is not None and t.strategy.settings_version is not None),
                       None)
        settings = None if version is None else self.settings_of(version)
        if settings is None or settings["platform"].get(DAILY_LOSS_PERCENT):
            return None
        limit = settings["platform"].get(DAILY_LOSS_LIMIT)
        return None if limit is None else Decimal(limit)

    def days(self, today: date) -> api.DaysV1:
        trades, runs = self._read_db()
        dates = runs | self._capture_days() | {ny_date_of(t.closed_at) for t in trades}
        clean = self._clean(dates, today)
        journaled = self._journaled()
        calendar = self._calendar()
        summaries = []
        for day in sorted(dates, reverse=True):
            of_day = self._of_day(trades, day)
            summaries.append(api.DaySummary(
                day=day, trades=len(of_day),
                wins=sum(1 for t in of_day if t.result_gross_usd > 0),
                losses=sum(1 for t in of_day if t.result_gross_usd < 0),
                result_gross_usd=sum((t.result_gross_usd for t in of_day), ZERO),
                result_net_usd=total_net(of_day),
                has_bars=self._bars_file(day) is not None, clean=clean[day],
                session=day_session(calendar, day),
                parts=self._parts(day, today, day in journaled)))
        return api.DaysV1(environment=self.paths.environment, days=tuple(summaries))

    def day(self, day: date, today: date) -> api.DayV1:
        trades, _ = self._read_db((day, today))
        of_day = self._of_day(trades, day)
        symbols = self._symbols_on(day, today)
        return api.DayV1(environment=self.paths.environment, day=day, trades=tuple(of_day),
                         result_gross_usd=sum((t.result_gross_usd for t in of_day), ZERO),
                         bar_symbols=symbols, result_net_usd=total_net(of_day),
                         max_daily_loss_usd=self._daily_loss_limit(of_day))

    def bars(self, symbol: str, day: date, today: date) -> api.BarsV1:
        bars = self._bars_of(symbol, day, today)
        return api.BarsV1(environment=self.paths.environment, symbol=symbol, day=day,
                          bars=tuple(bars))

    def performance(self, from_day: date, to_day: date, places: int) -> api.PerformanceV1:
        trades, _ = self._read_db()
        return performance(self.paths.environment, from_day, to_day, trades, places)
