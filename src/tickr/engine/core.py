"""Trade engine: entry -> protective stop -> exit -> closed, driven by broker reads.

Every send and cancel is written to the store BEFORE the broker call and its outcome after
it (commit-before-effect). An order whose send outcome is unknown is never resent: Detail,
open orders and positions resolve it. State advances only from broker reads; `step()` is
one pass and is safe to call repeatedly or after a crash.

Quantities: `expected` is what broker Detail says we bought and have not sold. Protection
and closing orders are sized on `expected` only, and a closing order is sent only when the
broker position agrees with it. A position larger than `expected` is fenced, never sold or
protected by guesswork.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import ROUND_DOWN, Decimal
from enum import StrEnum
from typing import Any

from tickr.broker.base import (
    Broker,
    BrokerError,
    BrokerFill,
    OrderNotFound,
    RateLimited,
    Refused,
)
from tickr.calendar import CalendarRefused
from tickr.config import Config, GateResult
from tickr.risk import extended_exit, watched_stop
from tickr.risk.ticks import tick
from tickr.risk.timers import WindowKind
from tickr.store import IN_LIST_LIMIT, Store, marks
from tickr.types import (
    OrderDetail,
    OrderRequest,
    OrderState,
    OrderType,
    Position,
    Side,
    TimeInForce,
    TradingSession,
)

ZERO = Decimal(0)
HUNDRED = Decimal(100)  # unit factor: percent to fraction
MINUTE_SECONDS = 60  # unit factor: seconds in a minute
# A bot-watched stop's BREACH or BLIND verdict (`Engine._watch_stop`), journaled with the exit
# request it causes, in one transaction: once per trade.
WATCH_VERDICT = "watched-stop-verdict"
# One row per check of a bot-watched stop that came more than `[session]
# extended_watch_max_gap_seconds` after the one before it: {seconds}. No verdict by itself.
WATCH_GAP = "watched-stop-gap"
# One row per raise of a bot-watched stop (risk.watched_stop.trailed_stop): from, to, the bid
# and the risk distance it trails by (the first row's distance is kept for the trade).
STOP_TRAILED = "watched-stop-trailed"
# A regular trade's broker stop moved by a replace (`Engine._trail_broker`): the intent row
# carries this as its `by`, so a restart finds the replaces still waiting for their Detail.
TRAIL_BY = "trail"
# Rows that settle a trail replace's intent: proven moved, proven unchanged, moot (the order
# ended first) or handed to the operator.
TRAIL_SETTLED = ("replace-confirmed", "replace-not-sent", "replace-moot", "replace-escalated",
                 "replace-not-taken")
# The refusal code of a send our own request budget refused: nothing reached the broker.
RATE_LIMITED = "rate-limited"
# Journal row and send refusal: an extended trade's order held back because its own trading
# window is not the one open now (no window open, or a hand-over not done yet).
OUTSIDE_WINDOW = "outside-window"
NO_WINDOW_OPEN = "no trading window open"  # its cause when no enabled window is open
# Journal row: an extended trade became a trade of the window open now (design v2.1 section 6),
# {from, to, held, stop_price}.
WINDOW_HANDED_OVER = "window-handed-over"
# Journal row: a trade handed to the regular session stopped being bot-watched (a broker stop
# of it was verified, or its exit was asked); the watch is not started again after that.
HANDED_WATCH_ENDED = "handed-watch-ended"
# One exit attempt of an extended trade (`Engine._watched_exit`): its price and what it came
# from, journaled with the order's intent.
EXTENDED_EXIT_PRICE = "extended-exit-price"


class Leg(StrEnum):
    ENTRY = "entry"
    STOP = "stop"
    EXIT = "exit"


class SendState(StrEnum):
    INTENT = "intent"  # written, not yet attempted
    ATTEMPTED = "attempted"  # about to call the broker
    ACKNOWLEDGED = "acknowledged"
    REFUSED = "refused"  # broker or local budget refused: the order was NOT created
    UNKNOWN = "unknown"  # may or may not exist: never resend, resolve by broker reads
    ABSENT = "absent"  # resolved: not in Detail and not in open orders


# The exit cause when a kept stop filled while a partial sale's stops were being released.
STOP_FILLED_DURING_REDUCE = "stop-filled-during-scale-out"


class ReduceState(StrEnum):
    """One partial sale of a trade (`request_reduce`)."""

    REQUESTED = "requested"  # stops for the shares are being released; nothing sold yet
    SENT = "sent"  # the MARKET SELL for the shares was written (and attempted)
    DONE = "done"  # over: filled, or ended unfilled, refused or not possible


class TradeState(StrEnum):
    OPENING = "opening"  # entry working, nothing filled yet
    OPEN = "open"  # some quantity filled; protection maintained
    EXITING = "exiting"  # teardown: cancel entry, then stops, then close what is held
    CLOSED = "closed"


TRADE_OPENED = "trade-opened"  # journal row written with a trade; api/history reads it


class Fence(StrEnum):
    """Reasons that block NEW entries. Never block exits, cancels or protection."""

    STARTUP_RECONCILE = "startup-reconcile"
    BROKER_READ = "broker-read-failed"
    DETAIL_BUDGET = "detail-budget"
    UNKNOWN_ORDER = "unknown-order"
    ORDER_MISSING = "order-missing"
    STATUS_UNKNOWN = "status-unknown"
    UNPROTECTED = "unprotected"
    OVER_PROTECTED = "over-protected"
    UNPROTECTED_TIMEOUT = "unprotected-timeout"
    STOP_REJECTED = "stop-rejected"
    # The broker refused, or never showed working, the stops of `[orders]
    # stops_refused_trades_limit` trades in a row: each further entry would be bought and sold at
    # once. It never clears itself; the operator's
    # entry-stop-off (or clear-fence) does. Apart from ENTRY_STOP, the operator's own pause.
    STOPS_REFUSED = "stops-refused"
    EXIT_REFUSED = "exit-refused"
    CANCEL_UNKNOWN = "cancel-unknown"
    CANCEL_FAILED = "cancel-failed"
    CANCEL_NOT_SENT = "cancel-not-sent"  # cancels kept refused by our request budget
    RESURRECTED = "resurrected"
    FOREIGN_POSITION = "foreign-position"
    FOREIGN_ORDER = "foreign-order"
    QUANTITY_MISMATCH = "quantity-mismatch"
    SHUTTING_DOWN = "shutting-down"
    # Operator command: only the entry-stop-off command clears it. One a close-and-stop set for
    # its closing (CLOSING_HOLD) also ends with the stop.
    ENTRY_STOP = "entry-stop"
    REPLACE_UNRESOLVED = "replace-unresolved"  # a stop replace whose result is not confirmed
    STOP_HELD = "stop-held"  # no stop and no close sent: an untracked SELL may rest at Webull
    EXIT_NOT_FILLED = "exit-not-filled"  # a closing order still not filled after max_exit_seconds
    # A close was due outside the regular session (engine.manual.close_refusal): no MARKET
    # order was sent, the stop stays. While shares are held only the operator clears it, so it
    # never sells at the next open with nobody deciding; the trade's close (its own stop sold
    # the shares) clears it too (CLEARED_BY_CLOSE).
    MARKET_CLOSED = "market-closed"
    # An order's Detail read has kept failing for `[orders] detail_unreadable_seconds`: its
    # state is unknown. While set, the order proves nothing: a stop is not verified protection
    # and an entry or close does not excuse a quantity mismatch. Clears on the next good read.
    DETAIL_UNREADABLE = "detail-unreadable"
    # The watchdog started this run early for a resting entry (runtime/watchdog.py): the run
    # protects, cancels and flattens, but takes no new entry until the broker's reads show no
    # entry working and every position protected (`_settle_fences`).
    WATCHDOG_STARTED = "watchdog-started"
    # The data disk has less than [runtime] min_free_disk_mb free (or its free space is
    # unknown): the bot could not record its orders durably much longer, so no new entry until
    # there is room. Clears itself; protection, exits and the flatten go on.
    DISK_LOW = "disk-low"
    # The operator's chosen broker account was not listed for the key at the start
    # (runtime/service.py): the requests name the configured account, which the operator did
    # not choose. Set or cleared by the runtime at each start; protection, exits and the
    # flatten go on.
    BROKER_ACCOUNT = "broker-account"
    # A new broker account was chosen and the restart that applies it was asked for: no entry
    # on the old account meanwhile. Cleared by the runtime at the next start.
    ACCOUNT_CHANGING = "account-changing"
    # A broker row of one of our orders disagrees with the order as sent (`_read_conflict`):
    # a fill above what we sent (nothing from that row is recorded), a quantity or price
    # changed at the broker, or an order last seen working missing from the open-orders list.
    # While set the order proves nothing: a stop is not protection and an entry or close does
    # not excuse a quantity mismatch. One fence per source, so one read agreeing never clears
    # what the other found: `order-conflict:<order>` from Detail (and the unlisted check, which
    # only Detail can settle), cleared by an agreeing Detail read; `order-conflict:<order>/
    # listed` from a listed open-orders row, cleared by an agreeing listed row. A Detail read
    # showing the order ended clears both.
    ORDER_CONFLICT = "order-conflict"
    # An extended-hours trade's bot-watched stop went blind (no usable book above the stop,
    # or the first check after a start): Webull holds no stop for it, so its exit
    # was asked and no new entry goes out until it is closed (the fence clears then).
    WATCH_BLIND = "watch-blind"
    # The Massive market stream (runtime.massive_feed) has no live connection: no book or trade
    # can arrive for a bot-watched stop or an entry, so no new entry goes out. Clears itself
    # when the stream is connected again.
    MARKET_FEED_DOWN = "market-feed-down"
    # An extended-hours trade's exit is still not filled after `[session]
    # extended_exit_slow_after_attempts` attempts, or an attempt was refused or ended by the
    # broker (a halt, the session's end): it is offered again every slow spacing until flat.
    # Clears when the trade is closed.
    EXTENDED_EXIT_SLOW = "extended-exit-slow"
    # An extended-hours trade holds shares while no enabled trading window is open (after the
    # day's last window closed, before the next one opens): Webull takes no order then, so
    # nothing is sent for it and its exit resumes when a window opens. Clears then, or when
    # the trade is closed.
    HELD_OUTSIDE_SESSIONS = "held-outside-sessions"
    # A working close of the whole trade sells shares whose stop the teardown cancelled on
    # purpose just before it: no new entry goes out until it ends (as for unprotected
    # shares), but it raises no alert; a close not filled in `[orders] max_exit_seconds`
    # alerts as exit-not-filled. Clears when no close of the trade works, or the trade closes.
    CLOSING = "closing"


# How the cause of an entry-stop set by a close-and-stop begins; the command id follows.
CLOSING_HOLD = "close-and-stop "

# Fences that alert at once and that the operator may clear by command. Each also clears itself:
# with its trade's close (CLEARED_BY_CLOSE) or once the broker's reads show nothing is left of it
# (`Engine._settle_fences`), except STOPS_REFUSED, which waits for the operator; all others clear
# when their condition is gone.
OPERATOR_FENCES = frozenset({Fence.STOP_REJECTED, Fence.STOPS_REFUSED,
                             Fence.EXIT_REFUSED, Fence.CANCEL_FAILED,
                             Fence.RESURRECTED, Fence.UNPROTECTED_TIMEOUT,
                             Fence.REPLACE_UNRESOLVED, Fence.EXIT_NOT_FILLED,
                             Fence.MARKET_CLOSED, Fence.WATCHDOG_STARTED})
# Operator fences about one trade's own close that clear themselves once the trade is closed
# (Detail shows every order of it ended and the positions read holds none of it): their alert
# has gone out, and what they wait on (a close that may still sell, shares held past the close
# cutoff) is gone. Left set, one slow fill would block every entry until someone types
# `tickr clear-fence` on the server.
CLEARED_BY_CLOSE = (Fence.EXIT_NOT_FILLED, Fence.MARKET_CLOSED)
# Operator fences about an order the broker refused, kept or may still hold: a close in our
# records alone does not settle them, two open-orders reads after it do (`_settle_fences`).
# EXIT_REFUSED needs no count of its own (as `_failed_stop_row` keeps): the bot sends no further
# close while it is set, so the shares leave only through a working broker stop (the normal risk,
# and a stop the broker took) or by hand, never bought and sold at once. When the stop is refused
# too, STOP_REJECTED has already counted the trade.
_SETTLED_BY_TRADE = frozenset({Fence.STOP_REJECTED, Fence.EXIT_REFUSED,
                               Fence.UNPROTECTED_TIMEOUT})  # keyed by trade
_SETTLED_BY_ORDER = frozenset({Fence.CANCEL_FAILED, Fence.RESURRECTED,
                               Fence.REPLACE_UNRESOLVED})  # keyed by order

# Counter of the trades in a row that got no working stop: the broker refused it after every
# retry, or never showed it working in `[orders] max_unprotected_seconds`.
REFUSED_TRADES = "refused-trades"

_LEG_LETTER = {Leg.ENTRY: "e", Leg.STOP: "s", Leg.EXIT: "x"}
# Key of the broker-read fence a failed open-orders read sets; only a reconcile clears it.
OPEN_ORDERS_READ = "open-orders"
# A Detail read that changed an order's state or filled quantity.
ORDER_OBSERVED = "order-observed"
# A Detail read showing a stop still working with nothing filled, journaled at most once per
# `[orders] stop_held_proof_seconds` when no change was seen: a display-only record of how long
# the shares were provably held (api/history.py, MAE/MFE); nothing in the engine reads it.
ORDER_HELD = "order-held"
# The first failed Detail read of an order after an answered one ({"at": engine clock, "error"}),
# and the first answered read after such failures: how long Detail has been unreadable
# (`detail-unreadable` fence) survives a restart.
DETAIL_FAILED = "detail-read-failed"
DETAIL_ANSWERED = "detail-read-answered"
# The first failed order-history read for fills after an answered one (`Engine._read_history`;
# Detail reads go on), and a history row of a working entry that shows more filled but does not
# match the entry as sent (ignored: Detail decides).
HISTORY_READ_FAILED = "history-read-failed"
HISTORY_ROW_IGNORED = "history-row-ignored"
# A Detail read moved ahead of its turn by a broker trade event naming the order
# (`Engine.wake_detail`): {"event_age_seconds": engine-clock seconds from the event to the read}.
DETAIL_WOKEN = "detail-woken"
# A filled order's exact average fill price, recorded once from the account's cash activity of
# the fill (runtime/account.py, `record_exact_fills`); the body is the evidence it came from.
EXACT_FILL_PRICE = "exact-fill-price"
# A finished order's fees as the broker charged them, recorded once from the order history
# (runtime/account.py, `record_exact_fills`); the body is the evidence it came from.
ORDER_FEES = "order-fees"
# A finished order's settled cash amount (fees included) from the account's cash activity,
# recorded once; the body carries the order rows' provisional amount and the difference.
ORDER_CASH = "order-cash"
# Recorded fees that the cash activity proved wrong, replaced by the proven ones (before,
# after); runtime/watch.py alerts on each such row.
ORDER_FEES_CORRECTED = "order-fees-corrected"
# The broker row behind each new `order-conflict` fence cause, as read (the evidence; the
# order's recorded state and fills are what the last agreeing read showed).
ORDER_CONFLICT_ROW = "order-conflict"
# The `order-conflict` cause of an order last seen working that open orders leave out.
# Key suffix of the `order-conflict` fence a listed open-orders row raised.
LISTED_KEY = "/listed"
# An order no broker read can settle, resolved by the operator (`Engine.resolve_order`): the
# journal row (key: the order; body: the evidence) and the close cause of its trade.
ORDER_RESOLVED = "order-resolved-by-operator"
# Close cause of a trade whose shares the broker's traded account no longer holds and whose
# orders it does not know (`Engine.close_gone`, `tickr close-gone`), such as after a paper
# account's reset gave the account a new id.
GONE_CLOSED = "gone-at-broker-closed-by-operator"
# Shares of a trade sold by hand at the broker (`Engine.hand_sale`, `close_sold_by_hand_row`):
# the journal row of each adopted broker fill (key: its client order id) and the trade's close
# cause.
SOLD_BY_HAND = "sold-by-hand"
# The fences of one order that only a broker read could clear, cleared when it is resolved.
_RESOLVED_FENCES = (Fence.ORDER_MISSING, Fence.STATUS_UNKNOWN, Fence.DETAIL_UNREADABLE,
                    Fence.CANCEL_UNKNOWN, Fence.UNKNOWN_ORDER)
UNLISTED_CAUSE = ("last seen working but not in the broker's open orders: proves nothing "
                  "until its Detail is read")
_LIVE_SEND = (SendState.INTENT, SendState.ATTEMPTED, SendState.ACKNOWLEDGED, SendState.UNKNOWN)
_NOT_TERMINAL = tuple(state for state in OrderState if not state.terminal)
OPEN_TRADE_STATES = tuple(state for state in TradeState if state is not TradeState.CLOSED)
_WORKING = (OrderState.ACCEPTED, OrderState.PARTIALLY_FILLED)
# Cancel states after which a later Detail read decides whether the cancel took.
_CANCEL_AWAITING = ("sent", "unknown", "refused")
# A cancel may be in effect: decided, or sent and not yet shown by Detail not to have taken.
_CANCEL_IN_FLIGHT = ("requested", *_CANCEL_AWAITING)


class EntryRefused(Exception):
    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


@dataclass(frozen=True)
class OrderRow:
    client_order_id: str
    trade_id: str
    leg: Leg
    symbol: str
    side: Side
    order_type: OrderType
    quantity: Decimal
    limit_price: Decimal | None
    stop_price: Decimal | None
    send_state: SendState
    broker_state: OrderState | None
    filled_quantity: Decimal
    average_fill_price: Decimal | None
    cancel_state: str | None
    cancel_attempts: int
    cancel_at: float | None
    absent_reads: int
    last_detail_at: float | None
    # The exact average fill price from the fill's cash activity (None: not known yet or never).
    exact_fill_price: Decimal | None = None
    # The broker's fees on the order (None: not read yet); the daily loss counts them.
    fees_usd: Decimal | None = None
    # The settled cash amount from the fill's cash activity, signed, fees included (None:
    # not proven yet).
    net_cash_usd: Decimal | None = None
    # When the operator resolved this order (`Engine.resolve_order`), UTC ISO; None: never.
    operator_resolved_at: str | None = None

    @property
    def fill_price(self) -> Decimal | None:
        """The average price the order filled at, as results count it: the exact price when
        recorded, else the broker's order row (rounded to cents for sub-dollar prices)."""
        if self.exact_fill_price is not None:
            return self.exact_fill_price
        return self.average_fill_price

    @property
    def live(self) -> bool:
        """Could still create exposure or fill."""
        if self.send_state not in _LIVE_SEND or self.operator_resolved_at is not None:
            return False
        return self.broker_state is None or not self.broker_state.terminal

    @property
    def verified(self) -> bool:
        return self.send_state is SendState.ACKNOWLEDGED and self.broker_state in _WORKING

    @property
    def open_quantity(self) -> Decimal:
        return self.quantity - self.filled_quantity

    @property
    def cancelling(self) -> bool:
        return self.cancel_state in _CANCEL_IN_FLIGHT


@dataclass(frozen=True)
class TradeRow:
    trade_id: str
    symbol: str
    state: TradeState
    entry_quantity: Decimal
    entry_limit_price: Decimal
    stop_price: Decimal
    stop_percent_below_fill: Decimal | None
    entry_low_price: Decimal | None
    entry_rest_until: datetime | None
    planned_loss_usd: Decimal
    exit_requested: str | None
    stop_failures: int
    last_stop_failure_at: float | None
    scale_out_quantity: Decimal | None = None
    reduce_quantity: Decimal | None = None
    reduce_cause: str | None = None
    reduce_state: ReduceState | None = None
    trading_window: WindowKind = WindowKind.REGULAR
    reserved_usd: Decimal | None = None

    @property
    def reservation(self) -> Decimal:
        """What the trade holds against the daily loss ceiling: its planned loss, or for an
        extended-hours trade its whole position value."""
        return self.planned_loss_usd if self.reserved_usd is None else self.reserved_usd

    @property
    def reducing(self) -> bool:
        return self.reduce_state in (ReduceState.REQUESTED, ReduceState.SENT)


def _dec(value: Any) -> Decimal | None:
    return None if value is None else Decimal(value)


def order_from_row(row: Any) -> OrderRow:
    return OrderRow(
        client_order_id=row["client_order_id"], trade_id=row["trade_id"], leg=Leg(row["leg"]),
        symbol=row["symbol"], side=Side(row["side"]), order_type=OrderType(row["order_type"]),
        quantity=Decimal(row["quantity"]), limit_price=_dec(row["limit_price"]),
        stop_price=_dec(row["stop_price"]), send_state=SendState(row["send_state"]),
        broker_state=None if row["broker_state"] is None else OrderState(row["broker_state"]),
        filled_quantity=Decimal(row["filled_quantity"]),
        average_fill_price=_dec(row["average_fill_price"]), cancel_state=row["cancel_state"],
        cancel_attempts=row["cancel_attempts"], cancel_at=row["cancel_at"],
        absent_reads=row["absent_reads"], last_detail_at=row["last_detail_at"],
        exact_fill_price=_dec(row["exact_fill_price"]),
        fees_usd=_dec(row["fees_usd"]),
        net_cash_usd=_dec(row["net_cash_usd"]),
        operator_resolved_at=row["operator_resolved_at"],
    )


def live_orders_in(store: Store) -> list[OrderRow]:
    """The live orders (`OrderRow.live`) of a database, in send order; also for a read-only one."""
    rows = store.query(
        f"SELECT * FROM orders WHERE send_state IN ({marks(_LIVE_SEND)}) "
        f"AND (broker_state IS NULL OR broker_state IN ({marks(_NOT_TERMINAL)})) "
        "AND operator_resolved_at IS NULL ORDER BY rowid", (*_LIVE_SEND, *_NOT_TERMINAL))
    return [order_from_row(r) for r in rows]


def trade_from_row(row: Any) -> TradeRow:
    return TradeRow(
        trade_id=row["trade_id"], symbol=row["symbol"], state=TradeState(row["state"]),
        entry_quantity=Decimal(row["entry_quantity"]),
        entry_limit_price=Decimal(row["entry_limit_price"]),
        stop_price=Decimal(row["stop_price"]),
        stop_percent_below_fill=_dec(row["stop_percent_below_fill"]),
        entry_low_price=_dec(row["entry_low_price"]),
        entry_rest_until=(None if row["entry_rest_until"] is None
                          else datetime.fromisoformat(row["entry_rest_until"])),
        planned_loss_usd=Decimal(row["planned_loss_usd"]),
        exit_requested=row["exit_requested"], stop_failures=row["stop_failures"],
        last_stop_failure_at=row["last_stop_failure_at"],
        scale_out_quantity=_dec(row["scale_out_quantity"]),
        reduce_quantity=_dec(row["reduce_quantity"]), reduce_cause=row["reduce_cause"],
        reduce_state=None if row["reduce_state"] is None else ReduceState(row["reduce_state"]),
        trading_window=WindowKind(row["trading_window"]),
        reserved_usd=_dec(row["reserved_usd"]),
    )


def _detail_priority(row: OrderRow, poll_seconds: float) -> float:
    """Oldest read attempt first, so no order can starve the others; the class only gives a
    bounded head start of up to three poll intervals: unknown sends, then unverified stops,
    then entries and exits, then verified stops and rechecks of orders given up on. (A stop
    whose cancel waits for Detail goes before all of these: `Engine._observe`.)"""
    if row.send_state is SendState.ABSENT:
        boost = 0  # a recheck is a fallback: an unexplained position is usually stale Detail
    elif row.send_state is SendState.UNKNOWN:
        boost = 3
    elif row.leg is Leg.STOP and not row.verified:
        boost = 2
    elif row.leg is not Leg.STOP:
        boost = 1
    else:
        boost = 0
    return (row.last_detail_at or 0.0) - boost * poll_seconds


# The stop pieces one fill observation sizes: its own, and a split at the trade's scale-out
# boundary (`_stop_pieces`). `[orders] max_stops_per_trade` keeps room for one more.
STOPS_PER_FILL = 2
# The most stop places one fill observation sends: its pieces, and one of them told apart from
# an equal live stop by quantity (`_apart_by_quantity`: an even scale-out on a cheap stock
# places q - 1 and 1 for the second half). The place budget reserves this many per entry.
STOP_PLACES_PER_FILL = STOPS_PER_FILL + 1


def _stop_pieces(trade: TradeRow, covered: Decimal, quantity: Decimal) -> list[Decimal]:
    """The stops to place for `quantity` more shares above `covered`: one, or two when the
    trade's planned scale-out boundary falls inside, so that the stops placed first cover
    exactly the scale-out shares (`_stops_to_release` then finds them)."""
    split = trade.scale_out_quantity
    if split is None or trade.reduce_state is not None or not covered < split < covered + quantity:
        return [quantity]
    return [split - covered, covered + quantity - split]


def _stops_to_release(live: list[OrderRow], amount: Decimal) -> list[OrderRow] | None:
    """Stops (placement order) to cancel so that exactly `amount` fewer shares stay covered:
    stops already being cancelled count first; then the earliest stops if their quantities
    add up to exactly the rest, else the latest ones. None when no such set exists: a larger
    release would leave shares unstopped until a later pass (hard rule 2), so none is made."""
    cancelling = [s for s in live if s.cancelling]
    need = amount - sum((s.open_quantity for s in cancelling), ZERO)
    if need == 0:
        return cancelling
    if need < 0:
        return None
    keep = [s for s in live if not s.cancelling]
    for ordered in (keep, keep[::-1]):
        total = ZERO
        for index, stop in enumerate(ordered):
            total += stop.open_quantity
            if total == need:
                return cancelling + ordered[:index + 1]
            if total > need:
                break
    return None


@dataclass(frozen=True)
class BrokerView:
    """What one successful reconcile pass read: open orders, then positions. For reports (day
    end) and for the symbols of foreign orders (`Engine.foreign_symbols`); never used to size
    or send anything."""

    positions: tuple[Position, ...]
    open_orders: tuple[OrderDetail, ...]


class Engine:
    def __init__(self, store: Store, broker: Broker, config: Config, run_id: str,
                 gate: Callable[[], GateResult],
                 clock: Callable[[], float] = time.time,
                 close_refusal: Callable[[], str | None] = lambda: None,
                 watch_quote: Callable[[str], watched_stop.WatchQuote | None] = (
                     lambda _symbol: None),
                 watch_refresh: Callable[[list[str], dict[str, datetime], list[str]], None] = (
                     lambda _symbols, _handed, _books: None),
                 monotonic: Callable[[], float] = time.monotonic,
                 window_now: Callable[[], WindowKind | None] | None = None,
                 market_live: Callable[[], bool] = lambda: True,
                 ) -> None:
        self.store = store
        self.broker = broker
        self.config = config
        self.run_id = run_id
        self.gate = gate
        self.clock = clock
        # Why a closing MARKET order may not be sent now, or None (engine.manual.close_refusal
        # with the session calendar; the default never refuses: tests and tools).
        self.close_refusal = close_refusal
        # The book a bot-watched stop is checked against (an extended-hours trade, Webull takes
        # no stop there, F7), or None; the default has none, so such a watch goes blind.
        self.watch_quote = watch_quote
        # Reads the books `watch_quote` serves for the given symbols; called in every
        # step (the loop's and the drain's) after its positions and order reads, right before
        # the trades are advanced (`_refresh_watch`), for the extended trades' symbols, and for
        # the symbols of trades being handed to the regular session or still watched there, each
        # with the time its hand-over began (their prints are then the regular session's).
        self.watch_refresh = watch_refresh
        # Whether the market stream is connected now (runtime.massive_feed); while it is not,
        # the market-feed-down fence blocks new entries. The default is always connected.
        self.market_live = market_live
        self._settled_before: set[str] = set()  # `_settle_fences`: settled at the last reconcile
        self._handed_since: dict[str, datetime] = {}  # trade id -> its hand-over to REGULAR began
        # The enabled trading window open now (risk.timers.current_window), None outside all
        # of them. Not given: no window guard (tests that do not model the day).
        self.window_now = window_now
        self._outside_noted: dict[str, str] = {}  # trade id -> cause journaled for it
        # Regular trades handed over from an extended window and still bot-watched until a
        # broker stop of theirs is verified (`_watched_until_protected`); rebuilt by `recover`.
        self._watched_until_stop: set[str] = set()
        # Per extended trade: what its watch remembers between checks (risk.watched_stop).
        # Memory only: after a restart the first check counts the outage (`_open_at_start`).
        self._watches: dict[str, watched_stop.WatchState] = {}
        # Seconds that only move forward: watch gaps, the blind clock and exit spacing.
        self.monotonic = monotonic
        # Extended trades open when this process started (`recover`): their first watch check
        # counts the time nobody watched (risk.watched_stop.WatchState.after_outage).
        self._open_at_start: set[str] = set()
        # The regular trades the previous pass of this run passed with the regular session open,
        # and when (monotonic); empty after any pass without it. A hand-over of one to an
        # extended window in the next pass, within `[session] handover_max_unwatched_seconds`,
        # with a stop that protects it, is no outage (`_hand_over`).
        self._regular_seen: tuple[float, frozenset[str]] = (0.0, frozenset())
        self._regular_last: tuple[float, frozenset[str]] = (0.0, frozenset())
        # Per extended trade: the last usable bid seen and its provider time (exit pricing).
        self._last_usable: dict[str, tuple[Decimal, datetime]] = {}
        # Per extended exit order: when it was sent, or first seen after a start (monotonic).
        self._exit_sent: dict[str, float] = {}
        # Per extended exit order the broker ended: when the bot first saw it ended (monotonic).
        self._exit_ended: dict[str, float] = {}
        # Per stop order with a trail replace in flight: (its target, when sent, monotonic). Its
        # Detail showing the target confirms it; past `regular_trail_confirm_seconds` it goes to
        # the operator (`_trail_broker`). Rebuilt from the journal by `recover`.
        self._trailing: dict[str, tuple[Decimal, float]] = {}
        # Per stop order: targets of trail replaces Detail showed not taken. Webull might still
        # apply one late; Detail then showing it is the stop at that price, not a conflict.
        self._trail_late: dict[str, set[Decimal]] = {}
        # Per trade: when its stop was last asked to move (monotonic); and every trail replace
        # sent in the last minute, for `regular_trail_replaces_per_minute`.
        self._trail_last: dict[str, float] = {}
        self._trail_sent: list[float] = []
        self._positions: list[Position] | None = None  # this pass's positions read
        # The latest reconcile's reads; None after a failed read (or when a caller drops it).
        self.broker_view: BrokerView | None = None
        # Per trade held after an unresolved replace (`_replace_blocks`): when the last
        # open-orders read started (engine clock), the trade's live stops then, and how many
        # reads in a row since then showed no untracked SELL. Memory only: a restart holds anew.
        self._held_reads: dict[str, tuple[float, tuple[str, ...], int]] = {}
        # First not-sent cancel of each order since the last one that left (process memory:
        # after a restart the wait starts again, which only delays the alert).
        self._not_sent_since: dict[str, float] = {}
        # First failed Detail read of each order since its last answered one (a cache of the
        # journaled `detail-read-failed` row, see `_failing_since`).
        self._detail_failing_since: dict[str, float] = {}
        # Orders whose latest Detail read in this process was answered. The exit cancels a stop
        # only when it is in here, so after a restart a stop is read once before its cancel.
        self._detail_answered_ids: set[str] = set()
        # Per symbol with an open trade: (held, Detail quantity) as the latest positions read
        # and our records disagreed, and when that disagreement was first seen (engine clock).
        # The symbol's live orders not read since then go to the head of the Detail queue
        # (`_observe`), once each per new disagreement. Memory only.
        self._moved: dict[str, tuple[Decimal, Decimal, float]] = {}
        # Whether this step's open-orders read for new stops answered (`_verify_listed`);
        # while it does not, new stops go to Detail first.
        self._list_answered = False
        # Engine-clock time of the latest order-history read for fills (`_read_history`), and
        # whether the latest one failed (its streak is journaled once). Memory only.
        self._history_read_at: float | None = None
        self._history_failing = False
        # Orders a broker trade event named (`wake_detail`, called from the event thread):
        # client order id -> (wake number, engine-clock time of the latest event). A hint only:
        # it moves the order's Detail read ahead in the queue and nothing else. Memory only.
        self._woken: dict[str, tuple[int, float]] = {}
        self._wakes = 0
        self._woken_lock = threading.Lock()

    @property
    def broker_name(self) -> str:
        """The broker's name as operator texts show it ("close it in the <name> app")."""
        return self.broker.capabilities.name

    # --- fences ----------------------------------------------------------------------------

    def foreign_symbols(self) -> frozenset[str] | None:
        """Symbols of the positions and open orders the bot does not own: positions from their
        fences, orders from every open order of the latest complete reconcile that is not in
        our records (a manual order may carry no client order id, so several share one fence).
        None while a foreign order is fenced but no complete reconcile read is at hand: the
        caller must assume any symbol."""
        names = [name.partition(":") for name in self.fences()]
        symbols = {key for fence, _, key in names if fence == Fence.FOREIGN_POSITION}
        if any(fence == Fence.FOREIGN_ORDER for fence, _, _ in names):
            if self.broker_view is None:
                return None
            ours = self.orders_by_id(o.client_order_id for o in self.broker_view.open_orders
                                     if o.client_order_id)
            foreign = [o for o in self.broker_view.open_orders if o.client_order_id not in ours]
            if not foreign or any(not o.symbol for o in foreign):
                return None
            symbols |= {o.symbol for o in foreign}
        return frozenset(symbols)

    def entry_fences(self, symbol: str | None) -> dict[str, str]:
        """The fences that refuse a new entry in `symbol` (hard rule 1, narrowed so
        that manual trades are ignored). Every fence blocks, except a foreign position
        or order in another known symbol; while a foreign order's symbol is unknown, foreign
        fences block every symbol. `symbol` None asks what blocks an entry in any symbol
        without foreign exposure (the status line). One rule for admission, `open_trade`, the
        working-entry guard and the status."""
        fences = self.fences()
        foreign = self.foreign_symbols()
        if foreign is None or (symbol is not None and symbol in foreign):
            return fences
        return {n: c for n, c in fences.items()
                if n.partition(":")[0] not in (Fence.FOREIGN_POSITION, Fence.FOREIGN_ORDER)}

    def fences(self) -> dict[str, str]:
        return {r["name"]: r["cause"] for r in self.store.query("SELECT name, cause FROM fences")}

    def fence_ages(self) -> dict[str, float]:
        """Seconds each fence has been set, by the engine's clock."""
        now = self.clock()
        return {r["name"]: now - r["set_at_epoch"]
                for r in self.store.query("SELECT name, set_at_epoch FROM fences")}

    def _fence_age(self, name: str) -> float | None:
        rows = self.store.query("SELECT set_at_epoch FROM fences WHERE name = ?", (name,))
        return None if not rows else self.clock() - rows[0][0]

    def _fence_row(self, fence: Fence, key: str, cause: str) -> None:
        """Set a fence inside an already open transaction."""
        name = f"{fence}:{key}" if key else str(fence)
        now = self.clock()
        if self.store.execute(
                "INSERT OR IGNORE INTO fences(name, cause, set_at, set_at_epoch) "
                "VALUES (?, ?, ?, ?)",
                (name, cause, datetime.fromtimestamp(now, UTC).isoformat(), now)):
            self.store.append("fence-set", {"cause": cause}, key=name, run_id=self.run_id)

    def _set_fence(self, fence: Fence, key: str, cause: str) -> None:
        with self.store.transaction():
            self._fence_row(fence, key, cause)

    def _clear_fence(self, fence: Fence, key: str = "") -> None:
        with self.store.transaction():
            self._unfence_row(fence, key)

    def _unfence_row(self, fence: Fence, key: str = "") -> None:
        """Clear a fence inside an already open transaction."""
        name = f"{fence}:{key}" if key else str(fence)
        if self.store.execute("DELETE FROM fences WHERE name = ?", (name,)):
            self.store.append("fence-cleared", {}, key=name, run_id=self.run_id)

    def _has_fence(self, fence: Fence, key: str = "") -> bool:
        name = f"{fence}:{key}" if key else str(fence)
        return bool(self.store.query("SELECT 1 FROM fences WHERE name = ?", (name,)))

    def clear_operator_fence(self, name: str) -> bool:
        """Operator command: clear an operator fence now, before (or, for STOPS_REFUSED,
        because nothing else does) it clears itself."""
        if name.split(":", 1)[0] not in OPERATOR_FENCES:
            return False
        with self.store.transaction():
            return self._operator_unfence_row(name)

    def _operator_unfence_row(self, name: str) -> bool:
        """Inside a transaction: the operator clears this fence. False when it is not set."""
        if not self.store.execute("DELETE FROM fences WHERE name = ?", (name,)):
            return False
        self.store.append("fence-cleared", {"by": "operator"}, key=name, run_id=self.run_id)
        if name == Fence.STOPS_REFUSED:
            self._set_refused_trades(0)
        return True

    # --- trades in a row that got no working stop -----------------------------------------

    def _refused_trades(self) -> int:
        rows = self.store.query("SELECT value FROM counters WHERE name = ?", (REFUSED_TRADES,))
        return rows[0]["value"] if rows else 0

    def _set_refused_trades(self, count: int) -> None:
        self.store.execute("INSERT INTO counters(name, value) VALUES (?, ?) ON CONFLICT(name) "
                           "DO UPDATE SET value = excluded.value", (REFUSED_TRADES, count))

    def _failed_stop_row(self, fence: Fence, trade_id: str, cause: str) -> None:
        """Inside a transaction: this trade got no working stop (`fence`: STOP_REJECTED or
        UNPROTECTED_TIMEOUT). The trade counts once, and the last of `[orders]
        stops_refused_trades_limit` such trades with no accepted stop in between sets the
        stops-refused fence. A trade whose shares the broker does not hold as recorded
        (QUANTITY_MISMATCH: sold by hand) says nothing about the broker's stops: not counted."""
        counted = any(self.store.journal("fence-set", f"{name}:{trade_id}", newest=1)
                      for name in (Fence.STOP_REJECTED, Fence.UNPROTECTED_TIMEOUT))
        self._fence_row(fence, trade_id, cause)
        if counted or self._has_fence(Fence.QUANTITY_MISMATCH, trade_id):
            return
        count = self._refused_trades() + 1
        self._set_refused_trades(count)
        if count >= self.config.orders.stops_refused_trades_limit:
            self._fence_row(Fence.STOPS_REFUSED, "",
                            f"{self.broker_name} refused or never confirmed the stops of {count} "
                            "trades in a row; no new entry until the operator allows entries again")

    def _note_stop_accepted(self, row: OrderRow, state: OrderState) -> None:
        """Inside a transaction: a read shows this stop at the broker for the first time, so the
        broker takes stops and the trades in a row without one start again from none."""
        accepted = (*_WORKING, OrderState.FILLED)
        if (row.leg is Leg.STOP and state in accepted and row.broker_state not in accepted
                and self._refused_trades()):
            self._set_refused_trades(0)

    def resolve_order(self, client_order_id: str) -> str | None:
        """Operator command, bot stopped (`tickr resolve-order`; backlog T19): end an order
        that no broker read will ever settle, and close its trade. None when done, else why
        it was refused (nothing changed).

        Settles only what reads cannot: a fresh Detail read of this order must still be useless
        (a row that cannot be our order, `_read_conflict` hard; an unmapped status; or "not
        found"); each other live order of the trade must be useless the same way or shown
        ended (recorded as Detail shows it); and the broker must show the symbol flat with no
        open order in it, ours or not: the operator closes it in the Webull app first. It runs
        before any loop step (the CLI does not recover first), so it sends nothing, whatever
        fills the trade has recorded. Then each useless order is marked resolved (not live; the
        evidence journaled), the fences only a read could clear are cleared, and the trade
        closes as `order-resolved-by-operator`. Its money is unknown (api.history.trade_net,
        runtime.entries), so the daily loss refuses entries for the rest of that New York day.
        A broker row showing the order working again revives it (`_resurrect`)."""
        row = self.orders_by_id([client_order_id]).get(client_order_id)
        if row is None:
            return f"{client_order_id}: not an order of ours"
        if not row.live:
            return f"{client_order_id}: not live in our records, nothing to resolve"
        trade = self.trade(row.trade_id)
        evidence: dict[str, str] = {}  # orders to resolve: why Detail cannot settle them
        ended: list[tuple[OrderRow, OrderDetail]] = []  # orders Detail shows ended: recorded
        for order in (o for o in self.orders(trade.trade_id) if o.live):
            cid = order.client_order_id
            try:
                detail, useless = self._unsettled_by_detail(order)
            except BrokerError as exc:
                return f"{cid}: Detail read failed ({type(exc).__name__})"
            if useless is not None:
                evidence[cid] = useless
            elif cid != client_order_id and detail is not None and detail.state.terminal:
                ended.append((order, detail))
            else:
                return f"{cid}: Detail describes it; the bot settles it itself (`tickr resume`)"
        try:
            held = sum((p.quantity for p in self.broker.positions() if p.symbol == trade.symbol),
                       ZERO)
            listed = sorted(o.client_order_id for o in self.broker.open_orders()
                            if o.symbol == trade.symbol)
        except BrokerError as exc:
            return f"broker read failed ({type(exc).__name__})"
        if held != 0:
            return (f"the broker holds {held} {trade.symbol}: close it in the "
                    f"{self.broker_name} app first")
        if listed:
            return (f"open orders in {trade.symbol} at the broker ({', '.join(listed)}): "
                    f"cancel them in the {self.broker_name} app first")
        with self.store.transaction():
            for order, detail in ended:
                # Recorded as Detail shows it; that read also settles its read-only fences.
                self._apply_detail(order, detail, resurrected=False)
                for fence in _RESOLVED_FENCES:
                    self._unfence_row(fence, order.client_order_id)
            for cid, why in evidence.items():
                self.store.execute("UPDATE orders SET operator_resolved_at = ? "
                                   "WHERE client_order_id = ?", (self.store.stamp(), cid))
                self.store.append(ORDER_RESOLVED, {"trade_id": trade.trade_id, "evidence": why,
                                                   "symbol": trade.symbol},
                                  key=cid, run_id=self.run_id)
                self._unfence_row(Fence.ORDER_CONFLICT, cid)
                self._unfence_row(Fence.ORDER_CONFLICT, cid + LISTED_KEY)
                for fence in _RESOLVED_FENCES:
                    self._unfence_row(fence, cid)
            # One transaction: a crash never leaves resolved orders on an open trade.
            self._close_row(trade, ORDER_RESOLVED)
        return None

    def hand_sale(self, trade_id: str, day: date) -> list[BrokerFill] | str:
        """Operator command, first half: the broker fills that sold the trade's shares by
        hand, or why they cannot be named (a refusal; nothing is written). Reads only. Refused
        unless the trade is open with a quantity-mismatch fence, none of its
        orders can still act, the broker holds exactly none of the symbol and lists no open
        order in it, and the SELL fills of the symbol in the broker's history of `day` (New
        York) that are not ours, filled after the entry's own fill (both times the broker's),
        add up to exactly what the trade holds by our records (its own exit fills deducted),
        each with an order id, a price, fees and an order type known here. A read that fails
        or is partial refuses; so does an entry not filled on `day` (a sale on an earlier day
        is not read). The caller names one open trade per symbol (`close_sold_by_hand_row`
        then closes it)."""
        if not self.store.query("SELECT 1 FROM trades WHERE trade_id = ?", (trade_id,)):
            return f"{trade_id}: not a trade of ours"
        trade = self.trade(trade_id)
        if trade.state is TradeState.CLOSED:
            return f"{trade_id}: already closed"
        if not self._has_fence(Fence.QUANTITY_MISMATCH, trade_id):
            return (f"{trade.symbol}: the broker's quantity agrees with our records, "
                    "nothing was sold by hand")
        orders = self.orders(trade_id)
        live = sorted(o.client_order_id for o in orders if o.live)
        if live:
            return (f"{trade.symbol}: our orders {', '.join(live)} can still act; cancel them "
                    f"in the {self.broker_name} app or wait until they end")
        expected = self.expected_quantity(orders)
        try:
            held = sum((p.quantity for p in self.broker.positions() if p.symbol == trade.symbol),
                       ZERO)
            listed = sorted(o.client_order_id for o in self.broker.open_orders()
                            if o.symbol == trade.symbol)
            fills = self.broker.fills_today(day)
        except BrokerError as exc:
            return f"broker read failed ({type(exc).__name__})"
        if held != 0:
            return f"the broker still holds {held} {trade.symbol}"
        if listed:
            return (f"open orders in {trade.symbol} at the broker ({', '.join(listed)}): "
                    f"cancel them in the {self.broker_name} app first")
        # The entry's own fill time, as the broker shows it: hand sales are those after it.
        entry_ids = {o.client_order_id for o in orders if o.leg is Leg.ENTRY}
        entry_times = [f.filled_at for f in fills if f.client_order_id in entry_ids]
        if not entry_times or any(t is None for t in entry_times):
            return (f"{trade.symbol}: the entry's fill is not in the {self.broker_name} history "
                    f"of {day}; a sale on another day is not read here")
        bought_at = min(t for t in entry_times if t is not None)
        # Every id we hold a row for, adopted hand sales included, so no fill is used twice.
        ours = set(self.orders_by_id(f.client_order_id for f in fills
                                     if f.client_order_id is not None))
        candidates = [f for f in fills
                      if f.symbol == trade.symbol and f.side.upper() == Side.SELL
                      and (f.client_order_id is None or f.client_order_id not in ours)]
        if any(f.client_order_id is None or f.filled_at is None for f in candidates):
            return (f"{trade.symbol}: a sale in the {self.broker_name} history has no order id "
                    "or no fill time")
        hand = [f for f in candidates if f.filled_at is not None and f.filled_at >= bought_at]
        sold = sum((f.filled_quantity for f in hand), ZERO)
        if sold != expected:
            return (f"{trade.symbol}: the {self.broker_name} history shows {sold} sold by hand "
                    f"since the entry filled, our records hold {expected}")
        ids = [f.client_order_id for f in hand]
        if len(set(ids)) != len(ids):  # one order listed twice: not one fill per row
            return (f"{trade.symbol}: the {self.broker_name} history lists a hand sale's order "
                    "more than once")
        if any(f.filled_price is None or f.fees is None for f in hand):
            return (f"{trade.symbol}: a hand sale's price or fees is unreadable in the "
                    f"{self.broker_name} history")
        if any((f.filled_price is not None and f.filled_price <= 0)
               or (f.fees is not None and f.fees < 0) for f in hand):
            return (f"{trade.symbol}: a hand sale shows a price of zero or below or negative "
                    f"fees in the {self.broker_name} history")
        kinds = {str(t) for t in OrderType}
        odd = sorted({f.order_type for f in hand if f.order_type not in kinds})
        if odd:  # its row could not be read back as one of ours
            return f"{trade.symbol}: a hand sale of an order type not known here ({', '.join(odd)})"
        return hand

    def close_sold_by_hand_row(self, trade_id: str, fills: list[BrokerFill]) -> None:
        """Inside the caller's transaction: adopt the hand sale's fills (`hand_sale`) as the
        trade's exit orders, filled with the broker's figures, and close the trade with cause
        `sold-by-hand`, so its result and the daily loss count the sale."""
        trade = self.trade(trade_id)
        for fill in fills:
            cid = str(fill.client_order_id)  # `hand_sale` admits only fills with an id
            self.store.execute(
                "INSERT INTO orders(client_order_id, trade_id, leg, symbol, side, order_type, "
                "quantity, send_state, broker_state, filled_quantity, average_fill_price, "
                "fees_usd, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (cid, trade_id, Leg.EXIT, trade.symbol, Side.SELL, OrderType(fill.order_type),
                 str(fill.filled_quantity), SendState.ACKNOWLEDGED, OrderState.FILLED,
                 str(fill.filled_quantity), str(fill.filled_price), str(fill.fees),
                 self.store.stamp()))
            self.store.append(SOLD_BY_HAND, {
                "trade_id": trade_id, "symbol": trade.symbol, "quantity": fill.filled_quantity,
                "price": fill.filled_price, "fees_usd": fill.fees,
                "filled_at": None if fill.filled_at is None else fill.filled_at.isoformat(),
                "broker_client_order_id": fill.client_order_id},
                key=cid, run_id=self.run_id)
        # Stops refused only after the shares were gone are explained by the sale: cleared.
        # One set before the broker showed the sale waits for `_settle_fences`.
        since = {r["name"]: r["set_at_epoch"] for r in self.store.query(
            "SELECT name, set_at_epoch FROM fences WHERE name IN (?, ?)",
            (f"{Fence.QUANTITY_MISMATCH}:{trade_id}", f"{Fence.STOP_REJECTED}:{trade_id}"))}
        mismatch = since.get(f"{Fence.QUANTITY_MISMATCH}:{trade_id}")
        rejected = since.get(f"{Fence.STOP_REJECTED}:{trade_id}")
        self._close_row(trade, SOLD_BY_HAND)
        if rejected is not None and mismatch is not None and rejected >= mismatch:
            self._unfence_row(Fence.STOP_REJECTED, trade_id)

    def close_gone(self, trade_id: str) -> str | None:
        """Operator command, bot stopped (`tickr close-gone`): close an open trade whose
        shares the broker's traded account does not hold and whose orders it does not know,
        such as after a paper account's reset gave the account a new id, which leaves neither
        the position nor its history to settle it (`sold-by-hand` needs both). None when done,
        else why it was refused (nothing changed).

        Refused unless the broker shows the symbol flat with no open order in it, ours or not,
        and every live order of the trade is useless to a fresh Detail read the way
        `resolve_order` requires (not found, a row that cannot be ours, an unmapped status);
        one that Detail describes is the bot's to settle. It runs before any loop step, so it
        sends nothing. Each useless order is marked resolved, the fences only a read could
        clear are cleared for it (as `resolve_order` clears them), and the trade closes as
        GONE_CLOSED, which clears the fences `_close_row` clears. If our records show bought
        shares not sold (`expected_quantity` above zero), how they left is not known, so the
        filled entry orders are marked resolved too: the trade's money is then unknown
        (api.history.trade_net, runtime.entries), the daily loss refuses entries for the rest
        of that New York day and, with `[risk] max_weekly_loss_usd` on, the weekly loss for
        the rest of that week. A trade keeps known money only when no order of it is resolved:
        none was live, and our records show its shares sold or its entry never filled.
        Operator fences (a stop the broker refused, a replace or cancel not confirmed, a
        resurrected order) stay until `_settle_fences` finds nothing left of them at the
        broker, or `tickr clear-fence`."""
        if not self.store.query("SELECT 1 FROM trades WHERE trade_id = ?", (trade_id,)):
            return f"{trade_id}: not a trade of ours"
        trade = self.trade(trade_id)
        if trade.state is TradeState.CLOSED:
            return f"{trade_id}: already closed"
        evidence: dict[str, str] = {}
        for order in (o for o in self.orders(trade_id) if o.live):
            try:
                _, useless = self._unsettled_by_detail(order)
            except BrokerError as exc:
                return f"{order.client_order_id}: Detail read failed ({type(exc).__name__})"
            if useless is None:
                return (f"{order.client_order_id}: Detail describes it; the bot settles it "
                        "itself (`tickr resume`)")
            evidence[order.client_order_id] = useless
        orders = self.orders(trade_id)
        try:
            held = sum((p.quantity for p in self.broker.positions() if p.symbol == trade.symbol),
                       ZERO)
            listed = sorted(o.client_order_id for o in self.broker.open_orders()
                            if o.symbol == trade.symbol)
        except BrokerError as exc:
            return f"broker read failed ({type(exc).__name__})"
        if held != 0:
            return (f"the broker holds {held} {trade.symbol}: close it in the "
                    f"{self.broker_name} app first")
        if listed:
            return (f"open orders in {trade.symbol} at the broker ({', '.join(listed)}): "
                    f"cancel them in the {self.broker_name} app first")
        with self.store.transaction():
            self._write_off(trade, orders, evidence)
        return None

    def _write_off(self, trade: TradeRow, orders: list[OrderRow], evidence: dict[str, str]) -> None:
        """Inside an open transaction: end `trade` as GONE_CLOSED and the orders of `evidence`
        (why no read settles each) as resolved; the filled entries too when bought shares were
        never sold in our records, because how they left is not known."""
        unsold = self.expected_quantity(orders)
        if unsold > 0:
            for order in orders:
                if order.leg is Leg.ENTRY and order.filled_quantity > 0:
                    evidence.setdefault(order.client_order_id, (
                        f"{unsold} bought shares the broker's account no longer holds, "
                        "with no sale in our records"))
        for cid, why in evidence.items():
            self.store.execute("UPDATE orders SET operator_resolved_at = ? "
                               "WHERE client_order_id = ?", (self.store.stamp(), cid))
            self.store.append(ORDER_RESOLVED, {"trade_id": trade.trade_id, "evidence": why,
                                               "symbol": trade.symbol},
                              key=cid, run_id=self.run_id)
            self._unfence_row(Fence.ORDER_CONFLICT, cid)
            self._unfence_row(Fence.ORDER_CONFLICT, cid + LISTED_KEY)
            for fence in _RESOLVED_FENCES:
                self._unfence_row(fence, cid)
        if trade.state is not TradeState.CLOSED:
            self._close_row(trade, GONE_CLOSED)

    def write_off_account(self) -> None:
        """Operator command, bot stopped (`tickr give-up-live`): the account of this database is
        read by no key any more, so nothing at the broker can settle its records. Every open
        trade closes and every live order ends as `close_gone` ends them, without a read: the
        trades' money is then unknown. Sends nothing."""
        with self.store.transaction():
            open_now = {t.trade_id for t in self.trades()}
            live = {o.trade_id for o in self.live_orders()}
            for trade_id in sorted(open_now | live):
                orders = self.orders(trade_id)
                self._write_off(self.trade(trade_id), orders, {
                    o.client_order_id: "no key reads its account any more"
                    for o in orders if o.live})

    def _unsettled_by_detail(self, row: OrderRow) -> tuple[OrderDetail | None, str | None]:
        """A fresh Detail read of this order (None: not found) and why it still cannot settle
        the order (None when it describes it: working, or ended as sent). BrokerError other
        than "not found" propagates."""
        try:
            detail = self.broker.order_detail(row.client_order_id)
        except OrderNotFound:
            return None, ("acknowledged order not found by Detail"
                          if row.send_state is SendState.ACKNOWLEDGED
                          else f"{row.send_state} order not found by Detail")
        conflict = self._read_conflict(row, detail)
        if conflict is not None and conflict[0]:
            return detail, conflict[1]
        if detail.state is OrderState.UNKNOWN:
            return detail, f"unmapped status {detail.raw_status!r}"
        return detail, None

    def disk_room(self, cause: str | None) -> None:
        """The runtime's disk check each loop pass: `cause` sets the disk-low fence (once),
        None clears it."""
        if cause is None:
            if self._has_fence(Fence.DISK_LOW):
                self._clear_fence(Fence.DISK_LOW)
        elif not self._has_fence(Fence.DISK_LOW):
            self._set_fence(Fence.DISK_LOW, "", cause)

    def account_fence(self, fence: Fence, cause: str | None) -> None:
        """The runtime's broker-account fences (BROKER_ACCOUNT, ACCOUNT_CHANGING): `cause`
        sets `fence` (once), None clears it."""
        if fence not in (Fence.BROKER_ACCOUNT, Fence.ACCOUNT_CHANGING):
            raise ValueError(f"{fence} is not a broker-account fence")
        if cause is None:
            if self._has_fence(fence):
                self._clear_fence(fence)
        elif not self._has_fence(fence):
            self._set_fence(fence, "", cause)

    def watchdog_started_fence(self, cause: str) -> None:
        """Block new entries after an early watchdog start, until `_settle_fences` clears it."""
        self._set_fence(Fence.WATCHDOG_STARTED, "", cause)

    def entry_stop_row(self, on: bool, cause: str) -> None:
        """Operator entry-stop, inside the caller's transaction (the command is journaled in
        the same one). Survives restarts. One the operator asks for takes over a close-and-stop's
        own (`end_closing_hold` then leaves it). Off allows entries again, so it also clears the
        stops-refused fence, which waits for exactly that; it touches no other fence."""
        if on:
            if not cause.startswith(CLOSING_HOLD):
                self.end_closing_hold()
            self._fence_row(Fence.ENTRY_STOP, "", cause)
            return
        self._operator_unfence_row(str(Fence.ENTRY_STOP))
        self._operator_unfence_row(str(Fence.STOPS_REFUSED))

    def end_closing_hold(self) -> None:
        """Inside the caller's transaction: clear the entry-stop if a close-and-stop set it for
        its closing; one the operator set stays."""
        if any(row["cause"].startswith(CLOSING_HOLD) for row in self.store.query(
                "SELECT cause FROM fences WHERE name = ?", (str(Fence.ENTRY_STOP),))):
            self._unfence_row(Fence.ENTRY_STOP)

    def cancel_entries(self, symbol: str | None = None) -> int:
        """Operator cancel-own-orders: cancel working entry orders only, never stops or exits;
        with `symbol`, only that symbol's. Returns how many entries were asked to cancel."""
        asked = 0
        for trade in self.trades():
            if symbol is not None and trade.symbol != symbol:
                continue
            for order in self.orders(trade.trade_id):
                if order.leg is Leg.ENTRY and order.live:
                    self._cancel(order)
                    asked += 1
        return asked

    def cancel_entry(self, trade_id: str, cause: str) -> bool:
        """Cancel this trade's working entry (never its stops). The cause is journaled once
        per entry order; later calls only repeat the cancel decision, which `_cancel` allows
        again only after Detail showed the order still working. A fill before the cancel
        lands becomes a protected position as usual. True if an entry was working."""
        live = [o for o in self.orders(trade_id) if o.leg is Leg.ENTRY and o.live]
        for order in live:
            if not self.store.journal("entry-cancel", order.client_order_id):
                with self.store.transaction():
                    self.store.append("entry-cancel", {"cause": cause},
                                      key=order.client_order_id, run_id=self.run_id)
            self._cancel(order)
        return bool(live)

    def fence_rows(self) -> list[tuple[str, str, str]]:
        """(name, cause, set_at UTC ISO) of every fence, oldest first."""
        return [(r["name"], r["cause"], r["set_at"]) for r in
                self.store.query("SELECT name, cause, set_at FROM fences ORDER BY set_at_epoch")]

    # --- reads -----------------------------------------------------------------------------

    def trades(self, *, open_only: bool = True) -> list[TradeRow]:
        if not open_only:
            return [trade_from_row(r) for r in self.store.query(
                "SELECT * FROM trades ORDER BY opened_at, trade_id")]
        return [trade_from_row(r) for r in self.store.query(
            f"SELECT * FROM trades WHERE state IN ({marks(OPEN_TRADE_STATES)}) "
            "ORDER BY opened_at, trade_id", OPEN_TRADE_STATES)]

    def trade(self, trade_id: str) -> TradeRow:
        return trade_from_row(
            self.store.query("SELECT * FROM trades WHERE trade_id = ?", (trade_id,))[0])

    def orders(self, trade_id: str | None = None) -> list[OrderRow]:
        if trade_id is None:
            rows = self.store.query("SELECT * FROM orders ORDER BY rowid")
        else:
            rows = self.store.query("SELECT * FROM orders WHERE trade_id = ? ORDER BY rowid",
                                    (trade_id,))
        return [order_from_row(r) for r in rows]

    def live_orders(self) -> list[OrderRow]:
        """Every order that could still create exposure or fill (`OrderRow.live`), in send
        order. The loop's reads go through here, not `orders()`, so a step reads what today's
        work holds open and never the closed history (backlog T17): the states are indexed
        and finished orders are never decoded."""
        return live_orders_in(self.store)

    def orders_by_id(self, client_order_ids: Iterable[str]) -> dict[str, OrderRow]:
        """Our records of these client order ids, whatever their age (a broker row of an
        order we gave up on long ago must still be recognised as ours)."""
        found: dict[str, OrderRow] = {}
        ids = sorted(set(client_order_ids))
        for start in range(0, len(ids), IN_LIST_LIMIT):
            part = ids[start:start + IN_LIST_LIMIT]
            for row in self.store.query(
                    f"SELECT * FROM orders WHERE client_order_id IN ({marks(part)})",
                    tuple(part)):
                order = order_from_row(row)
                found[order.client_order_id] = order
        return found

    def order(self, client_order_id: str) -> OrderRow:
        return order_from_row(self.store.query("SELECT * FROM orders WHERE client_order_id = ?",
                                       (client_order_id,))[0])

    @staticmethod
    def expected_quantity(orders: list[OrderRow]) -> Decimal:
        """What Detail says we bought and have not sold."""
        bought = sum((o.filled_quantity for o in orders if o.leg is Leg.ENTRY), ZERO)
        sold = sum((o.filled_quantity for o in orders if o.leg is not Leg.ENTRY), ZERO)
        return bought - sold

    # --- entry and exit requests -------------------------------------------------------------

    def open_trade(self, symbol: str, quantity: Decimal, limit_price: Decimal,
                   stop_price: Decimal, planned_loss_usd: Decimal,
                   stop_percent_below_fill: Decimal | None = None,
                   entry_low_price: Decimal | None = None,
                   strategy: tuple[str, str] | None = None,
                   rest_until: datetime | None = None,
                   scale_out_quantity: Decimal | None = None,
                   window: WindowKind = WindowKind.REGULAR,
                   reserved_usd: Decimal | None = None,
                   settings_version: str | None = None) -> str:
        """Record and send a LIMIT BUY entry. Refuses (EntryRefused) instead of guessing.

        With `stop_percent_below_fill`, the stop is re-derived from the first observed average
        fill price (rounded down to the cent) before the first stop is placed; `stop_price`
        is the bound computed from the limit and is never loosened. `entry_low_price` is the
        bottom of the strategy's price window, kept so a resting entry can be cancelled once
        the quote leaves the window (`cancel_entry`). `strategy` (name, version) of the decision
        that opened it is journaled for display; None for a manual trade. `rest_until` (aware)
        makes it a resting entry that may wait below the ask until then
        (`runtime.entries.entry_cancel_cause`); it needs `entry_low_price`.
        `scale_out_quantity` (whole, below `quantity`) is the part the strategy plans to sell
        first: stops are placed so that some of them cover exactly that part, and a later
        `request_reduce` of it leaves the rest protected throughout. `window` is the trading
        window admission found. `reserved_usd`: what it reserves against the daily ceiling when
        that is not its planned loss; a PRE or POST trade, which has no broker stop, must give
        its whole position. `settings_version`: the settings version the entry was
        decided under (backlog S3, tickr.settings_version), stored on the trade and journaled."""
        if window is not WindowKind.REGULAR and reserved_usd is None:
            # An extended trade has no broker stop while the bot is down: the whole position
            # is reserved against the daily ceiling, never only its planned loss.
            raise EntryRefused(f"a {window} trade needs its reservation")
        gate = self.gate()
        if not gate.open:
            raise EntryRefused(f"trading gate closed: {gate.cause}")
        fences = self.entry_fences(symbol)
        if fences:
            raise EntryRefused("entries fenced: " + ", ".join(sorted(fences)))
        trades = self.trades()
        if len(trades) >= self.config.risk.max_open_positions:
            raise EntryRefused("open position limit reached")
        if any(t.symbol == symbol for t in trades):
            # One trade per symbol: trades in one symbol would share the broker position that
            # each trade's stop, exit and reconciliation are sized against.
            raise EntryRefused(f"a trade in {symbol} is already open")
        if quantity <= 0 or quantity != quantity.to_integral_value():
            raise EntryRefused("quantity must be a positive whole number")
        if not ZERO < stop_price < limit_price:
            raise EntryRefused("stop must be above zero and below the entry limit")
        if entry_low_price is not None and not stop_price < entry_low_price <= limit_price:
            raise EntryRefused("window bottom must be above the stop and at most the limit")
        if rest_until is not None and (rest_until.tzinfo is None or entry_low_price is None):
            raise EntryRefused("a resting entry needs an aware end time and a window bottom")
        if scale_out_quantity is not None and not (
                ZERO < scale_out_quantity < quantity
                and scale_out_quantity == scale_out_quantity.to_integral_value()):
            raise EntryRefused("scale-out must be a whole number of shares below the quantity")

        with self.store.transaction():
            trade_id = f"t{self.store.next_counter('trade')}"
            self.store.execute(
                "INSERT INTO trades(trade_id, run_id, symbol, state, entry_quantity, "
                "entry_limit_price, stop_price, stop_percent_below_fill, planned_loss_usd, "
                "opened_at, entry_low_price, entry_rest_until, scale_out_quantity, "
                "trading_window, reserved_usd, settings_version) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (trade_id, self.run_id, symbol, TradeState.OPENING, str(quantity),
                 str(limit_price), str(stop_price),
                 None if stop_percent_below_fill is None else str(stop_percent_below_fill),
                 str(planned_loss_usd), self.store.stamp(),
                 None if entry_low_price is None else str(entry_low_price),
                 None if rest_until is None else rest_until.astimezone(UTC).isoformat(),
                 None if scale_out_quantity is None else str(scale_out_quantity),
                 window, None if reserved_usd is None else str(reserved_usd),
                 settings_version))
            self.store.append(TRADE_OPENED, {
                "symbol": symbol, "quantity": quantity, "limit_price": limit_price,
                "stop_price": stop_price, "planned_loss_usd": planned_loss_usd,
                "entry_low_price": entry_low_price,
                **({} if rest_until is None else {"rest_until": rest_until}),
                **({} if scale_out_quantity is None
                   else {"scale_out_quantity": scale_out_quantity}),
                **({} if strategy is None else {"strategy": strategy[0],
                                                "strategy_version": strategy[1]}),
                **({} if settings_version is None
                   else {"settings_version": settings_version}),
                "code_version": self.store.run_code_version(self.run_id)},
                key=trade_id, run_id=self.run_id)
            cid = self._write_intent(trade_id, Leg.ENTRY, symbol, Side.BUY, OrderType.LIMIT,
                                     quantity, limit_price=limit_price)
        self._send(cid)
        return trade_id

    def request_exit(self, trade_id: str, cause: str) -> bool:
        """Ask for an orderly exit. Refused while a closing order of this trade was refused
        (the operator must look first), so a caller can never turn it into a send loop."""
        with self.store.transaction():
            return self.exit_request_row(trade_id, cause)

    def exit_request_row(self, trade_id: str, cause: str) -> bool:
        """`request_exit` inside the caller's transaction (so an operator command and its
        effect are one durable write)."""
        if self.store.query("SELECT 1 FROM fences WHERE name = ?",
                            (f"{Fence.EXIT_REFUSED}:{trade_id}",)):
            return False
        changed = self.store.execute(
            "UPDATE trades SET exit_requested = ? WHERE trade_id = ? AND state != ? "
            "AND exit_requested IS NULL", (cause, trade_id, TradeState.CLOSED))
        if changed:
            self.store.append("exit-requested", {"cause": cause}, key=trade_id,
                              run_id=self.run_id)
        return bool(changed)

    def request_reduce(self, trade_id: str, quantity: Decimal, cause: str) -> bool:
        """Ask to sell `quantity` shares of an open trade at market and keep the rest under
        its stop (a scale-out). One per trade. Refused (False, nothing recorded; the cause is
        `reduce_refusal`) unless the sale is the trade's planned scale-out and its live stops
        cover what Detail says is held, some of them exactly the shares to sell
        (`_stops_to_release`): the other shares then stay stopped throughout. The sale goes
        out once those stops have ended (`_reduce_step`)."""
        with self.store.transaction():
            if self.reduce_refusal(trade_id, quantity) is not None:
                return False
            expected = self.expected_quantity(self.orders(trade_id))
            self.store.execute(
                "UPDATE trades SET reduce_quantity = ?, reduce_cause = ?, reduce_state = ? "
                "WHERE trade_id = ?", (str(quantity), cause, ReduceState.REQUESTED, trade_id))
            self.store.append("reduce-requested", {"quantity": quantity, "cause": cause,
                                                   "held": expected},
                              key=trade_id, run_id=self.run_id)
        return True

    def reduce_refusal(self, trade_id: str, quantity: Decimal) -> str | None:
        """Why `request_reduce(trade_id, quantity)` is refused now, or None if it is taken."""
        trade = self.trade(trade_id)
        orders = self.orders(trade_id)
        expected = self.expected_quantity(orders)
        live = [o for o in orders if o.leg is Leg.STOP and o.live]
        if trade.state is not TradeState.OPEN or trade.exit_requested is not None:
            return f"trade is {trade.state}" + (", exit asked" if trade.exit_requested else "")
        if trade.reduce_state is not None:
            return "a partial sale was already asked for this trade"
        if trade.trading_window is not WindowKind.REGULAR:
            return f"no partial sale in the {trade.trading_window}: it would be a MARKET order"
        if self._has_fence(Fence.EXIT_REFUSED, trade_id):
            return "an earlier close was refused"
        if any(o.live for o in orders if o.leg is Leg.ENTRY):
            return "the entry is still working"
        if trade.scale_out_quantity is None or quantity != trade.scale_out_quantity:
            return f"{quantity} is not the planned scale-out ({trade.scale_out_quantity})"
        if not ZERO < quantity < expected:
            return f"holds {expected}, selling {quantity} would leave nothing"
        covered = sum((s.open_quantity for s in live), ZERO)
        if any(s.cancelling for s in live) or covered != expected:
            return f"live stops cover {covered} of {expected}"
        if _stops_to_release(live, quantity) is None:
            return (f"no live stops cover exactly {quantity}: "
                    f"{' + '.join(str(s.open_quantity) for s in live)}")
        return None

    def _set_reduce(self, trade: TradeRow, state: ReduceState, body: dict[str, Any]) -> None:
        """Inside or outside a transaction: move the trade's partial sale to `state`."""
        self.store.execute("UPDATE trades SET reduce_state = ? WHERE trade_id = ?",
                           (state, trade.trade_id))
        self.store.append(f"reduce-{state}", body, key=trade.trade_id, run_id=self.run_id)

    def _reduce_sales(self, trade: TradeRow, exits: list[OrderRow]) -> list[OrderRow]:
        cids = {r.body["client_order_id"]
                for r in self.store.journal(f"reduce-{ReduceState.SENT}", trade.trade_id)}
        return [e for e in exits if e.client_order_id in cids]

    def _reduce_pending(self, trade: TradeRow, exits: list[OrderRow]) -> Decimal:
        """Shares of an ongoing partial sale not sold yet: they are released from their stop
        on purpose, so protection is not owed for them."""
        if not trade.reducing or trade.reduce_quantity is None:
            return ZERO
        sold = sum((s.filled_quantity for s in self._reduce_sales(trade, exits)), ZERO)
        return max(trade.reduce_quantity - sold, ZERO)

    # --- sending ---------------------------------------------------------------------------

    def _client_order_id(self, trade_id: str, leg: Leg) -> str:
        n = self.store.next_counter(f"orders:{trade_id}")
        cid = (f"{self.config.orders.client_order_id_prefix}{self.run_id[:8]}-"
               f"{trade_id}-{_LEG_LETTER[leg]}{n}")
        if len(cid) > self.broker.capabilities.client_order_id_max_length:
            raise ValueError(f"client_order_id too long: {cid}")
        return cid

    def _write_intent(self, trade_id: str, leg: Leg, symbol: str, side: Side,
                      order_type: OrderType, quantity: Decimal, *,
                      limit_price: Decimal | None = None,
                      stop_price: Decimal | None = None) -> str:
        cid = self._client_order_id(trade_id, leg)
        self.store.execute(
            "INSERT INTO orders(client_order_id, trade_id, leg, symbol, side, order_type, "
            "quantity, limit_price, stop_price, send_state, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (cid, trade_id, leg, symbol, side, order_type, str(quantity),
             None if limit_price is None else str(limit_price),
             None if stop_price is None else str(stop_price), SendState.INTENT, self.store.stamp()))
        self.store.append("order-intent", {
            "trade_id": trade_id, "leg": leg, "symbol": symbol, "side": side,
            "order_type": order_type, "quantity": quantity, "limit_price": limit_price,
            "stop_price": stop_price}, key=cid, run_id=self.run_id)
        return cid

    def _set_send_state(self, cid: str, state: SendState, body: dict[str, Any],
                        *, refusal: str | None = None, broker_order_id: str | None = None) -> None:
        self.store.execute(
            "UPDATE orders SET send_state = ?, refusal = COALESCE(?, refusal), "
            "broker_order_id = COALESCE(?, broker_order_id), updated_at = ? "
            "WHERE client_order_id = ?",
            (state, refusal, broker_order_id, self.store.stamp(), cid))
        self.store.append(f"order-{state}", body, key=cid, run_id=self.run_id)

    def _send(self, cid: str) -> None:
        row = self.order(cid)
        trade = self.trade(row.trade_id)
        outside = self.window_refusal(trade)
        if outside is not None:
            # The last line behind `_outside_window`: nothing reaches Webull for an extended
            # trade outside its own window. Not a broker rejection; it counts nothing.
            with self.store.transaction():
                self._set_send_state(cid, SendState.REFUSED, {"code": OUTSIDE_WINDOW,
                                                              "cause": outside},
                                     refusal=OUTSIDE_WINDOW)
            return
        # The regular session's orders stay CORE; an extended trade's orders work in every
        # session (Webull `ALL`), as admission's window decided (risk.timers.TradingWindow).
        regular = trade.trading_window is WindowKind.REGULAR
        request = OrderRequest(
            client_order_id=cid, symbol=row.symbol, side=row.side, order_type=row.order_type,
            quantity=row.quantity, time_in_force=TimeInForce.DAY,
            session=TradingSession.REGULAR if regular else TradingSession.EXTENDED,
            limit_price=row.limit_price,
            stop_price=row.stop_price)
        with self.store.transaction():
            self._set_send_state(cid, SendState.ATTEMPTED, {})
        try:
            ack = self.broker.place(request)
        except RateLimited:
            # Our request budget refused it: nothing was sent (a 429 on a trading request is
            # OutcomeUnknown in the adapter). Not a broker rejection, so it
            # does not count against stop retries; the next step decides again.
            with self.store.transaction():
                self._set_send_state(cid, SendState.REFUSED, {"code": RATE_LIMITED},
                                     refusal=RATE_LIMITED)
            return
        except Refused as exc:
            with self.store.transaction():
                self._set_send_state(cid, SendState.REFUSED, {"code": exc.code},
                                     refusal=exc.code)
                self._count_rejection(row)
            return
        except Exception as exc:  # OutcomeUnknown and anything unexpected: may exist
            with self.store.transaction():
                self._set_send_state(cid, SendState.UNKNOWN, {"error": type(exc).__name__})
                self._fence_row(Fence.UNKNOWN_ORDER, cid, "send outcome unknown")
            return
        with self.store.transaction():
            self._set_send_state(cid, SendState.ACKNOWLEDGED, {},
                                 broker_order_id=ack.broker_order_id)

    def _count_rejection(self, row: OrderRow, *, spaced: bool = True) -> None:
        """Inside a transaction: the broker refused or rejected a stop or a closing order.
        `spaced=False` counts a stop failure without restarting the retry spacing."""
        if row.leg is Leg.STOP:
            self.store.execute(
                "UPDATE trades SET stop_failures = stop_failures + 1, "
                "last_stop_failure_at = COALESCE(?, last_stop_failure_at) WHERE trade_id = ?",
                (self.clock() if spaced else None, row.trade_id))
        elif row.leg is Leg.EXIT and (self.trade(row.trade_id).trading_window
                                      is not WindowKind.REGULAR):
            # An extended trade's exit goes on after a refusal: the next attempt waits the
            # slow spacing (`_watched_exit`); nothing else would protect the position.
            self.store.append("exit-refused", {"client_order_id": row.client_order_id},
                              key=row.trade_id, run_id=self.run_id)
        elif row.leg is Leg.EXIT:
            if self.trade(row.trade_id).reduce_state is ReduceState.SENT:
                self.store.execute("UPDATE trades SET reduce_state = ? WHERE trade_id = ?",
                                   (ReduceState.DONE, row.trade_id))
                self.store.append(f"reduce-{ReduceState.DONE}",
                                  {"refused": row.client_order_id}, key=row.trade_id,
                                  run_id=self.run_id)
            self.store.execute(
                "UPDATE trades SET state = ?, exit_requested = NULL WHERE trade_id = ?",
                (TradeState.OPEN, row.trade_id))
            self.store.append("exit-refused", {"client_order_id": row.client_order_id},
                              key=row.trade_id, run_id=self.run_id)
            trade = self.trade(row.trade_id)
            if trade.stop_failures > self.config.orders.stop_retry_attempts:
                text = ("closing order refused and the stop was refused after every retry: "
                        f"NO broker stop; close the position in the {self.broker_name} app")
            else:
                text = "closing order refused; the stop is placed again, operator must look"
            self._fence_row(Fence.EXIT_REFUSED, row.trade_id, text)

    def _cancel(self, row: OrderRow) -> None:
        """One cancel decision. A new decision is allowed only after a later Detail read showed
        the order still working (the previous cancel is then known not to have taken)."""
        if row.cancel_state in (*_CANCEL_AWAITING, "requested"):
            return
        cid = row.client_order_id
        if row.cancel_attempts > self.config.orders.cancel_retry_attempts:
            self._set_fence(Fence.CANCEL_FAILED, cid, "order still working after every cancel")
            return
        with self.store.transaction():
            self.store.execute(
                "UPDATE orders SET cancel_state = 'requested', cancel_attempts = "
                "cancel_attempts + 1, cancel_at = ?, updated_at = ? WHERE client_order_id = ?",
                (self.clock(), self.store.stamp(), cid))
            self.store.append("cancel-intent", {"attempt": row.cancel_attempts + 1}, key=cid,
                              run_id=self.run_id)
        try:
            self.broker.cancel(cid)
            outcome = "sent"
        except RateLimited:
            outcome = "not-sent"
        except (Refused, OrderNotFound):
            outcome = "refused"
        except Exception:  # noqa: BLE001 - any transport failure: outcome unknown
            outcome = "unknown"
        with self.store.transaction():
            self.store.execute("UPDATE orders SET cancel_state = ?, updated_at = ? "
                               "WHERE client_order_id = ?", (outcome, self.store.stamp(), cid))
            if outcome == "not-sent":
                # Refused by our request budget before reaching the broker: no cancel was
                # sent, so it does not use up one of the attempts that end in CANCEL_FAILED.
                self.store.execute("UPDATE orders SET cancel_attempts = cancel_attempts - 1 "
                                   "WHERE client_order_id = ?", (cid,))
            self.store.append(f"cancel-{outcome}", {}, key=cid, run_id=self.run_id)
            if outcome in ("unknown", "refused"):
                self._fence_row(Fence.CANCEL_UNKNOWN, cid, f"cancel {outcome}; waiting for Detail")
        self._note_not_sent(cid, outcome == "not-sent")

    def _note_not_sent(self, cid: str, not_sent: bool) -> None:
        """A cancel retried every pass but never sent must not stay silent: past
        `[orders] cancel_not_sent_alert_seconds` the operator is told; cleared once a cancel
        leaves or the order is finished."""
        if not not_sent:
            self._not_sent_since.pop(cid, None)
            self._clear_fence(Fence.CANCEL_NOT_SENT, cid)
            return
        since = self._not_sent_since.setdefault(cid, self.clock())
        waited = self.clock() - since
        if waited >= self.config.orders.cancel_not_sent_alert_seconds:
            self._set_fence(Fence.CANCEL_NOT_SENT, cid,
                            f"no cancel could be sent for {waited:.0f} s (request budget)")

    # --- observation -----------------------------------------------------------------------

    def record_exact_fill_price(self, client_order_id: str, price: Decimal,
                                evidence: dict[str, Any]) -> bool:
        """Record a finished order's exact average fill price with its evidence (one journal
        row), once: a price already recorded is never overwritten. Returns whether it was
        written. Raises ValueError for a price that is not positive."""
        if price <= 0:
            raise ValueError(f"exact fill price {price} is not positive")
        with self.store.transaction():
            written = self.store.execute(
                "UPDATE orders SET exact_fill_price = ? WHERE client_order_id = ? "
                "AND exact_fill_price IS NULL", (str(price), client_order_id))
            if written != 1:
                return False
            self.store.append(EXACT_FILL_PRICE, {"exact_fill_price": price, **evidence},
                              key=client_order_id, run_id=self.run_id)
        return True

    def record_order_cash(self, client_order_id: str, amount: Decimal, fees: Decimal,
                          evidence: dict[str, Any]) -> bool:
        """Record a finished order's settled cash amount, once, and make its recorded fees the
        ones the cash activity proved (`fees`): unrecorded fees are recorded, different ones
        are replaced with an `order-fees-corrected` row (the only change ever made to recorded
        fees). One transaction. Returns whether the amount was written. Raises ValueError for
        negative fees."""
        if fees < 0:
            raise ValueError(f"order fees {fees} are negative")
        with self.store.transaction():
            rows = self.store.query("SELECT fees_usd FROM orders WHERE client_order_id = ? "
                                    "AND net_cash_usd IS NULL", (client_order_id,))
            if len(rows) != 1:
                return False
            self.store.execute("UPDATE orders SET net_cash_usd = ? WHERE client_order_id = ?",
                               (str(amount), client_order_id))
            self.store.append(ORDER_CASH, {"net_cash_usd": amount, "fees_usd": fees,
                                           **evidence}, key=client_order_id, run_id=self.run_id)
            before = _dec(rows[0]["fees_usd"])
            if before != fees:
                self.store.execute("UPDATE orders SET fees_usd = ? WHERE client_order_id = ?",
                                   (str(fees), client_order_id))
                if before is None:
                    self.store.append(ORDER_FEES, {"fees_usd": fees,
                                                   "source": "cash-activities"},
                                      key=client_order_id, run_id=self.run_id)
                else:
                    self.store.append(ORDER_FEES_CORRECTED, {
                        "before": before, "after": fees, "difference": fees - before,
                        "source": "cash-activities"}, key=client_order_id, run_id=self.run_id)
        return True

    def record_order_fees(self, client_order_id: str, fees: Decimal,
                          evidence: dict[str, Any]) -> bool:
        """Record a finished order's fees as the broker charged them, with its evidence (one
        journal row), once: fees already recorded are never overwritten. Returns whether they
        were written. Raises ValueError for negative fees."""
        if fees < 0:
            raise ValueError(f"order fees {fees} are negative")
        with self.store.transaction():
            written = self.store.execute(
                "UPDATE orders SET fees_usd = ? WHERE client_order_id = ? "
                "AND fees_usd IS NULL", (str(fees), client_order_id))
            if written != 1:
                return False
            self.store.append(ORDER_FEES, {"fees_usd": fees, **evidence},
                              key=client_order_id, run_id=self.run_id)
        return True

    def _read_conflict(self, row: OrderRow, detail: OrderDetail) -> tuple[bool, str] | None:
        """How a broker row (Detail or a listed row) of this order disagrees with the order as
        sent, or None. `(True, cause)`: the row cannot describe our order: another symbol,
        side or type, or a filled quantity below zero or above what we sent or above its own
        quantity (hard rule 7: nothing from it is recorded, so no stop or close is ever sized
        on it). `(False, cause)`: the order was changed at the broker: another quantity, or a
        stop or limit price a row step or more away from ours (Detail shows prices rounded to
        the broker's `row_price_step`, Webull's to the cent, docs/webull-facts.md) that is not
        the price an unresolved replace of ours asked for. Its state and fills are recorded
        (they never exceed what we sent), but while it works it proves nothing (`protects`). A
        price the row does not show is not compared."""
        if (detail.symbol != row.symbol or detail.side is not row.side
                or detail.order_type is not row.order_type or detail.filled_quantity < 0
                or detail.filled_quantity > row.quantity
                or detail.filled_quantity > detail.quantity):
            return True, (f"broker shows {detail.filled_quantity} filled of {detail.quantity} "
                          f"{detail.symbol} {detail.side} {detail.order_type}, sent "
                          f"{row.quantity} {row.symbol} {row.side} {row.order_type}: not "
                          f"recorded; shares may be held without a stop: check it in the "
                          f"{self.broker_name} app")
        word, ours, shown = (("stop", row.stop_price, detail.stop_price)
                             if row.stop_price is not None
                             else ("limit", row.limit_price, detail.limit_price))
        moved = (ours is not None and shown is not None
                 and abs(shown - ours) >= self.broker.capabilities.row_price_step
                 and shown not in self._replace_targets(row))
        if not moved and detail.quantity == row.quantity:
            return None
        if ours is None:
            return False, (f"changed at the broker: {detail.quantity} shares, sent "
                           f"{row.quantity}; not counted until it agrees")
        return False, (f"changed at the broker: {detail.quantity} at {word} "
                       f"{shown if moved else ours}, sent {row.quantity} at {word} {ours}; "
                       "not counted until it agrees")

    def _replace_targets(self, row: OrderRow) -> set[Decimal]:
        """The stop prices replaces of this order asked for that Detail may show before we
        count them: a trail replace in flight or shown not taken, and an unresolved replace's
        (`replace_intent`) while its fence is set."""
        if row.leg is not Leg.STOP:
            return set()
        cid = row.client_order_id
        targets = set(self._trail_late.get(cid, ()))
        pending = self._trailing.get(cid)
        if pending is not None:
            targets.add(pending[0])
        if self._has_fence(Fence.REPLACE_UNRESOLVED, cid):
            rows = self.store.journal("replace-intent", cid)
            if rows:
                targets.add(_dec(rows[-1].body["to"]))
        return targets

    def _note_conflict(self, row: OrderRow, detail: OrderDetail,
                       conflict: tuple[bool, str] | None, *, listed: bool = False) -> None:
        """Inside a transaction: set, change or clear this order's `order-conflict` fence of
        this read's source (`listed`: an open-orders row; else Detail) after a read. Each new
        cause journals the row it came from (the evidence). An agreeing read clears only its
        own source's fence; a Detail row showing the order ended clears both, unless the row
        itself cannot be ours."""
        cid = row.client_order_id
        key = cid + LISTED_KEY if listed else cid
        if conflict is None or (not conflict[0] and detail.state.terminal):
            self._unfence_row(Fence.ORDER_CONFLICT, key)
            if not listed and detail.state.terminal:
                # Ended: no listed row will ever show it again to clear its listed fence.
                self._unfence_row(Fence.ORDER_CONFLICT, cid + LISTED_KEY)
            return
        cause = conflict[1]
        name = f"{Fence.ORDER_CONFLICT}:{key}"
        current = self.store.query("SELECT cause FROM fences WHERE name = ?", (name,))
        if current and current[0]["cause"] == cause:
            return
        self._unfence_row(Fence.ORDER_CONFLICT, key)
        self.store.append(ORDER_CONFLICT_ROW, {
            "source": "open-orders" if listed else "detail",
            "cause": cause, "state": detail.state, "raw_status": detail.raw_status,
            "symbol": detail.symbol, "side": detail.side, "order_type": detail.order_type,
            "quantity": detail.quantity, "filled_quantity": detail.filled_quantity,
            "average_fill_price": detail.average_fill_price, "stop_price": detail.stop_price,
            "limit_price": detail.limit_price}, key=cid, run_id=self.run_id)
        self._fence_row(Fence.ORDER_CONFLICT, key, cause)

    def _conflicted(self, row: OrderRow) -> bool:
        """Either source's `order-conflict` fence is set for this order."""
        cid = row.client_order_id
        return (self._has_fence(Fence.ORDER_CONFLICT, cid)
                or self._has_fence(Fence.ORDER_CONFLICT, cid + LISTED_KEY))

    def _unproven(self, row: OrderRow) -> bool:
        """This order's broker state is not known now: its Detail has been unreadable too
        long, or its latest broker row disagreed with the order as sent."""
        return self._detail_lost(row) or self._conflicted(row)

    def protects(self, row: OrderRow) -> bool:
        """A stop counts as broker-side protection: acknowledged, last seen working, and its
        latest broker row readable and agreeing with the stop as sent. One answer for the
        engine's protection fence, the loop's busy check and the operator's screen."""
        return row.leg is Leg.STOP and row.verified and not self._unproven(row)

    def watches_stop(self, trade: TradeRow) -> bool:
        """The bot watches this trade's stop now and can act on it: a trade of an extended
        window (Webull takes no stop that acts there) while its window is open, or one handed
        to the regular session until a broker stop of it is verified
        (`_watched_until_protected`); never while it is exiting (the watch is dropped then). A
        held position outside every window, or one whose close does not fill, is not watched.
        The operator's screen reads it."""
        if trade.state is TradeState.EXITING:
            return False
        if trade.trading_window is not WindowKind.REGULAR:
            return self.window_refusal(trade) is None
        return trade.trade_id in self._watched_until_stop

    def watch_holds(self, trade: TradeRow) -> bool:
        """The bot-watched stop of an extended trade protects it: its window is open and its last
        check saw a usable book with the bid above the stop and no breach is being counted (a
        print at or under the stop counts until a newer one above it). Never a regular trade,
        one handed over included: that one still waits for its broker stop."""
        if trade.trading_window is WindowKind.REGULAR or not self.watches_stop(trade):
            return False
        state = self._watches.get(trade.trade_id)
        return (state is not None and state.last_check is not None
                and state.last_safe == state.last_check and state.breach_checks == 0)

    def _apply_detail(self, row: OrderRow, detail: OrderDetail, *, resurrected: bool) -> None:
        """Inside a transaction: record a Detail read (or a listed row read like one). A row
        that cannot describe our order (`_read_conflict`) proves only that the order exists:
        its state, fills and fees are not recorded."""
        cid = row.client_order_id
        if row.send_state is not SendState.ACKNOWLEDGED:
            self._set_send_state(cid, SendState.ACKNOWLEDGED,
                                 {"resolved_by": "resurrection" if resurrected else "detail"})
        self.store.execute("UPDATE orders SET last_detail_at = ?, absent_reads = 0 "
                           "WHERE client_order_id = ?", (self.clock(), cid))
        conflict = self._read_conflict(row, detail)
        self._note_conflict(row, detail, conflict)
        if conflict is not None and conflict[0]:
            return
        self._settle_trail(row, detail)
        changed = (detail.state != row.broker_state
                   or detail.filled_quantity != row.filled_quantity)
        if changed:
            self.store.execute(
                "UPDATE orders SET broker_state = ?, filled_quantity = ?, "
                "average_fill_price = ?, updated_at = ? WHERE client_order_id = ?",
                (detail.state, str(detail.filled_quantity),
                 None if detail.average_fill_price is None
                 else str(detail.average_fill_price), self.store.stamp(), cid))
            self.store.append(ORDER_OBSERVED, {
                "state": detail.state, "raw_status": detail.raw_status,
                "filled_quantity": detail.filled_quantity,
                "average_fill_price": detail.average_fill_price}, key=cid, run_id=self.run_id)
            if detail.state is OrderState.REJECTED:
                self._count_rejection(row)
            self._note_stop_accepted(row, detail.state)
        elif conflict is None and self._held_proof_due(row, detail):
            self.store.append(ORDER_HELD, {
                "state": detail.state, "raw_status": detail.raw_status,
                "filled_quantity": detail.filled_quantity}, key=cid, run_id=self.run_id)
        if (detail.state.terminal and detail.filled_quantity > 0 and detail.fees is not None
                and detail.fees >= 0 and row.fees_usd is None):
            # The finished order's fees as Detail shows them, once (the daily loss counts
            # them); a Detail without readable fees leaves them to the order history.
            written = self.store.execute(
                "UPDATE orders SET fees_usd = ? WHERE client_order_id = ? AND fees_usd IS NULL",
                (str(detail.fees), cid))
            if written == 1:
                self.store.append(ORDER_FEES, {"fees_usd": detail.fees, "source": "detail",
                                               "filled_quantity": detail.filled_quantity},
                                  key=cid, run_id=self.run_id)
        # A cancel is known not to have taken when a read well after it still shows the
        # order working: a new cancel decision becomes possible.
        if (row.cancel_state in _CANCEL_AWAITING and not detail.state.terminal
                and row.cancel_at is not None
                and self.clock() - row.cancel_at
                >= float(self.config.orders.cancel_retry_spacing_seconds)):
            self.store.execute("UPDATE orders SET cancel_state = 'not-taken' "
                               "WHERE client_order_id = ?", (cid,))
            self.store.append("cancel-not-taken", {}, key=cid, run_id=self.run_id)

    def _held_proof_due(self, row: OrderRow, detail: OrderDetail) -> bool:
        """This unchanged read shows a stop working with nothing filled, and the order's last
        proof row (`order-observed` or `order-held`) is at least the configured interval old.
        Journal times only (the store clock), like the rows it compares."""
        if (row.leg is not Leg.STOP or detail.state not in _WORKING
                or detail.filled_quantity != 0):
            return False
        last = self.store.query(
            "SELECT at_utc FROM journal WHERE kind IN (?, ?) AND key = ? ORDER BY seq DESC "
            "LIMIT 1", (ORDER_OBSERVED, ORDER_HELD, row.client_order_id))
        if not last:
            return True
        since = (datetime.fromisoformat(self.store.stamp())
                 - datetime.fromisoformat(last[0]["at_utc"])).total_seconds()
        return since >= self.config.orders.stop_held_proof_seconds

    def _refresh(self, row: OrderRow, held: dict[str, Decimal] | None) -> None:
        """One Detail read; RateLimited propagates so the caller stops reading this step.
        The attempt time is recorded whatever the outcome, so scheduling rotates."""
        cid = row.client_order_id
        with self.store.transaction():
            self.store.execute("UPDATE orders SET last_detail_at = ? WHERE client_order_id = ?",
                               (self.clock(), cid))
        try:
            detail = self.broker.order_detail(cid)
        except OrderNotFound:
            self._not_found(row, held)
            return
        except RateLimited:
            # Not a failed read: our budget refused it, nothing was asked. The order keeps its
            # place in `_detail_answered_ids` (the budget's cooldown bounds this, and the
            # detail-budget fence blocks entries meanwhile).
            raise
        except BrokerError as exc:
            # Keep the last known state and try again next step, but never silently: a read
            # failing for too long fences (`_detail_failed`).
            self._detail_failed(row, type(exc).__name__)
            return
        self._detail_answered(cid)
        with self.store.transaction():
            self._apply_detail(row, detail, resurrected=False)
        for fence in (Fence.UNKNOWN_ORDER, Fence.ORDER_MISSING):
            self._clear_fence(fence, cid)
        if detail.state is OrderState.UNKNOWN:
            self._set_fence(Fence.STATUS_UNKNOWN, cid, f"unmapped status {detail.raw_status!r}")
        else:
            self._clear_fence(Fence.STATUS_UNKNOWN, cid)
        if detail.state.terminal or self.order(cid).cancel_state == "not-taken":
            self._clear_fence(Fence.CANCEL_UNKNOWN, cid)
        if detail.state.terminal:
            self._note_not_sent(cid, False)

    def _detail_failed(self, row: OrderRow, error: str) -> None:
        """A Detail read of this order failed (not the budget): past
        `[orders] detail_unreadable_seconds` of failures with no answered read in between,
        its state is unknown and entries are fenced; runtime.watch alerts at once. The first
        failure of a streak is journaled with its time, so a restart keeps counting."""
        cid = row.client_order_id
        self._detail_answered_ids.discard(cid)
        since = self._failing_since(cid)
        if since is None:
            since = self.clock()
            self._detail_failing_since[cid] = since
            with self.store.transaction():
                self.store.append(DETAIL_FAILED, {"at": since, "error": error}, key=cid,
                                  run_id=self.run_id)
        waited = self.clock() - since
        if waited < float(self.config.orders.detail_unreadable_seconds):
            return
        if row.leg is Leg.STOP and row.cancel_state in _CANCEL_AWAITING:
            cause = (f"stop cancel sent and its Detail unreadable for {int(waited)} s: the stop "
                     f"may be gone and nothing is sold; check the position in the "
                     f"{self.broker_name} app")
        else:
            cause = (f"Detail unreadable for {int(waited)} s: order state unknown; check it in "
                     f"the {self.broker_name} app")
        self._set_fence(Fence.DETAIL_UNREADABLE, cid, cause)

    def _detail_answered(self, cid: str) -> None:
        """Detail answered for this order (with the order or with "not found")."""
        if cid in self._detail_answered_ids:
            return  # answered before in this process, and no failure since
        if self._failing_since(cid) is not None:
            with self.store.transaction():
                self.store.append(DETAIL_ANSWERED, {}, key=cid, run_id=self.run_id)
        self._detail_failing_since.pop(cid, None)
        self._detail_answered_ids.add(cid)
        self._clear_fence(Fence.DETAIL_UNREADABLE, cid)

    def _failing_since(self, cid: str) -> float | None:
        """Engine-clock time of the first failed Detail read of the current streak, or None
        when the latest read was answered (memory first, then the journal after a restart)."""
        if cid in self._detail_failing_since:
            return self._detail_failing_since[cid]
        if cid in self._detail_answered_ids:
            return None
        rows = self.store.query(
            "SELECT kind, body FROM journal WHERE kind IN (?, ?) AND key = ? "
            "ORDER BY seq DESC LIMIT 1", (DETAIL_FAILED, DETAIL_ANSWERED, cid))
        if not rows or rows[0]["kind"] != DETAIL_FAILED:
            return None
        since = float(json.loads(rows[0]["body"])["at"])
        self._detail_failing_since[cid] = since
        return since

    def _detail_lost(self, row: OrderRow) -> bool:
        """Detail of this order has been unreadable for too long: it proves nothing now."""
        return self._has_fence(Fence.DETAIL_UNREADABLE, row.client_order_id)

    def _not_found(self, row: OrderRow, held: dict[str, Decimal] | None) -> None:
        cid = row.client_order_id
        self._detail_answered(cid)
        if row.send_state is SendState.ACKNOWLEDGED:
            # The broker acknowledged it and now says it does not exist: a conflict.
            self._set_fence(Fence.ORDER_MISSING, cid, "acknowledged order not found by Detail")
            return
        reads = row.absent_reads + 1
        with self.store.transaction():
            self.store.execute("UPDATE orders SET absent_reads = ?, last_detail_at = ? "
                               "WHERE client_order_id = ?", (reads, self.clock(), cid))
        if reads < self.config.orders.unknown_absent_reads or held is None:
            return  # too early, or the positions read failed: absence cannot be decided
        # Detail alone is not enough: also require absence from open orders, and no change
        # of the position that this order would explain: more shares than Detail accounts
        # for (an entry) or fewer (a sell). Giving up on a sell that filled would put a new
        # stop on shares no longer held.
        try:
            open_ids = {o.client_order_id for o in self.broker.open_orders()}
        except BrokerError:
            return
        if cid in open_ids:
            return  # it exists; Detail will catch up
        unexplained = held.get(row.symbol, ZERO) - self._expected_in(row.symbol)
        if (unexplained > 0) if row.side is Side.BUY else (unexplained < 0):
            return
        with self.store.transaction():
            self._set_send_state(cid, SendState.ABSENT, {"reads": reads})
            if row.leg in (Leg.STOP, Leg.EXIT):
                # Proved never created: a failed attempt like a refusal (spec 9), so a stop
                # counts against `stop_retry_attempts`. Counted once: only an UNKNOWN row gets
                # here, and an ABSENT row is rechecked, never resolved again. The spacing is
                # not restarted: proving absence took `unknown_absent_reads` reads already,
                # and the position is unprotected meanwhile.
                self._count_rejection(row, spaced=False)
        self._clear_fence(Fence.UNKNOWN_ORDER, cid)
        # A cancel answered "not found" for an order now proven absent (Detail, open orders,
        # no unexplained position) has nothing left to resolve; Detail never reads it again.
        self._clear_fence(Fence.CANCEL_UNKNOWN, cid)
        self._note_not_sent(cid, False)

    def _expected_in(self, symbol: str) -> Decimal:
        total = ZERO
        for trade in self.trades():
            if trade.symbol == symbol:
                total += self.expected_quantity(self.orders(trade.trade_id))
        return total

    def _resurrect(self, row: OrderRow, detail: OrderDetail | None, why: str) -> None:
        """An order we had given up on exists at the broker: track it again and fence."""
        cid = row.client_order_id
        with self.store.transaction():
            # An order the operator resolved (`resolve_order`) is ours again too.
            self.store.execute("UPDATE orders SET operator_resolved_at = NULL "
                               "WHERE client_order_id = ?", (cid,))
            if detail is not None:
                self._apply_detail(row, detail, resurrected=True)
            else:
                self._set_send_state(cid, SendState.ACKNOWLEDGED, {"resolved_by": "open-orders"})
                self.store.execute("UPDATE orders SET broker_state = NULL "
                                   "WHERE client_order_id = ?", (cid,))
            self.store.execute(
                "UPDATE trades SET state = ?, closed_at = NULL, close_cause = NULL "
                "WHERE trade_id = ? AND state = ?",
                (TradeState.OPEN, row.trade_id, TradeState.CLOSED))
            self.store.append("order-resurrected", {"why": why}, key=cid, run_id=self.run_id)
            self._fence_row(Fence.RESURRECTED, cid, why)

    # --- the loop body ---------------------------------------------------------------------

    def _note_market_feed(self) -> None:
        """Set the market-feed-down fence while the market stream is not connected, clear it
        once it is again (one row each way, not one per pass)."""
        down = self._has_fence(Fence.MARKET_FEED_DOWN)
        if self.market_live():
            if down:
                self._clear_fence(Fence.MARKET_FEED_DOWN)
        elif not down:
            self._set_fence(Fence.MARKET_FEED_DOWN, "", "Massive market stream not connected")

    def step(self) -> None:
        """One pass: read positions, observe orders within budget, advance every trade."""
        self._note_market_feed()
        self._positions = None
        try:
            positions = self.broker.positions()
        except BrokerError as exc:
            self.broker_view = None  # the latest read failed: what the broker holds is unknown
            self._set_fence(Fence.BROKER_READ, "", f"positions read failed: {type(exc).__name__}")
            self._step_blind()
            return
        self._positions = positions
        self._clear_fence(Fence.BROKER_READ)
        held = {p.symbol: p.quantity for p in positions if p.quantity != 0}

        self._observe(held)
        self._refresh_watch()

        open_symbols = set()
        for trade in self.trades():
            open_symbols.add(trade.symbol)
            self._advance(trade, held.get(trade.symbol, ZERO))

        for symbol in held:
            if symbol not in open_symbols:
                self._set_fence(Fence.FOREIGN_POSITION, symbol,
                                "position not opened by this bot")
        for name in self.fences():
            fence, _, symbol = name.partition(":")
            if fence == Fence.FOREIGN_POSITION and (symbol not in held
                                                    or symbol in open_symbols):
                self._clear_fence(Fence.FOREIGN_POSITION, symbol)

    def _refresh_watch(self) -> None:
        """Take the watched symbols' books and prints for this pass, after its broker reads and
        right before the trades are advanced: a read that hangs for its whole timeout must not
        leave the watched stops, or an exit's price, with a book from before it."""
        trades = self.trades()
        to_regular = any(t.trading_window is not WindowKind.REGULAR for t in trades) and (
            self._window_open_now() is WindowKind.REGULAR)
        handing = {t.trade_id for t in trades if t.trade_id in self._watched_until_stop
                   or (to_regular and t.trading_window is not WindowKind.REGULAR)}
        now = datetime.fromtimestamp(self.clock(), UTC)
        self._handed_since = {tid: self._handed_since.get(tid, now) for tid in handing}
        # The watched symbols: extended and handed trades, and every regular trade once an
        # extended window is open (this pass hands it over and checks its watched stop). The
        # other regular trades are named for their book only, so the stream has it before
        # 16:00 (a symbol first subscribed then may see no quote for a while); their prints are
        # not kept.
        open_now = self._window_open_now()
        extended_open = open_now in (WindowKind.PRE, WindowKind.POST)
        # This pass's hand-overs read what the previous pass saw; only a direct change from the
        # regular session between two consecutive passes counts (a pass with no window open
        # leaves nothing for the next one).
        self._regular_seen = self._regular_last
        self._regular_last = (
            (self.monotonic(), frozenset(t.trade_id for t in trades
                                         if t.trading_window is WindowKind.REGULAR))
            if open_now is WindowKind.REGULAR else (0.0, frozenset()))
        watched = [t.symbol for t in trades if t.trading_window is not WindowKind.REGULAR
                   or t.trade_id in self._watched_until_stop or extended_open]
        self.watch_refresh(watched,
                           {t.symbol: self._handed_since[t.trade_id] for t in trades
                            if t.trade_id in handing},
                           sorted({t.symbol for t in trades} - set(watched)))

    def _step_blind(self) -> None:
        """The positions read failed. Detail still says what filled and stops are sized on
        Detail alone, so fills are still observed and protected (hard rule 2). Nothing that
        needs the held quantity happens: no order is declared absent, no trade is closed and
        no closing order is sent."""
        self._observe(None)
        self._refresh_watch()
        for trade in self.trades():
            self._advance(trade, None)

    def wake_detail(self, client_order_id: str) -> None:
        """A broker trade event named this order: its Detail read gets a head start of
        `[orders] event_wake_head_start_seconds` within its `_read_first` rank (`_observe`),
        within `[orders] detail_reads_per_step`. Nothing is sent and nothing is recorded from
        the event: the Detail read stays the truth. Safe to call from any thread; an id that
        is not a live order of ours is dropped on the next step."""
        with self._woken_lock:
            self._wakes += 1
            self._woken[client_order_id] = (self._wakes, self.clock())

    def _woken_now(self) -> dict[str, tuple[int, float]]:
        """The woken orders that are still live orders of ours; the rest are forgotten."""
        live = {o.client_order_id for o in self.live_orders()
                if o.broker_state is None or not o.broker_state.terminal}
        with self._woken_lock:
            for cid in [cid for cid in self._woken if cid not in live]:
                del self._woken[cid]
            return dict(self._woken)

    def _woken_read(self, cid: str, woken: dict[str, tuple[int, float]]) -> None:
        """A woken order was read this step: journaled, and its wake cleared unless a newer
        event named it meanwhile (that one waits for the next read)."""
        number, at = woken[cid]
        with self._woken_lock:
            if self._woken.get(cid, (None, None))[0] == number:
                del self._woken[cid]
        with self.store.transaction():
            self.store.append(DETAIL_WOKEN, {"event_age_seconds": round(self.clock() - at, 3)},
                              key=cid, run_id=self.run_id)

    def _observe(self, held: dict[str, Decimal] | None) -> None:
        """Detail reads within `detail_reads_per_step`, one queue for everything: orders still
        open, and orders we gave up on in a symbol whose position we cannot explain. `held`
        is None when the positions read failed. New stops are verified first, all of them by
        one open-orders read."""
        self._verify_listed()
        due = [o for o in self.live_orders()
               if o.send_state in (SendState.ACKNOWLEDGED, SendState.UNKNOWN)
               and (o.broker_state is None or not o.broker_state.terminal)]
        if held is not None:
            due += self._lost_fill_suspects(held)
            self._note_moved(held)
        poll = float(self.config.orders.detail_poll_seconds)
        # A symbol being closed moves because of our own closes: its other stops are not read
        # ahead of its cancel (they would only delay it).
        closing = {o.symbol for o in self.live_orders() if o.leg is Leg.EXIT}
        cancelling = {row.symbol for row in due
                      if self._awaits_cancel_read(row) and row.symbol not in closing}
        moved = self._read_history(due, held)
        due = [self.order(row.client_order_id) if row.client_order_id in moved else row
               for row in due]
        # A woken order (`wake_detail`) gets a bounded head start within its `_read_first`
        # rank: it counts as read `[orders] event_wake_head_start_seconds` earlier, so an order
        # named before every pass can delay the others by at most that, never starve them.
        woken = self._woken_now()
        head_start = float(self.config.orders.event_wake_head_start_seconds)
        due.sort(key=lambda row: (self._read_first(row, cancelling),
                                  _detail_priority(row, poll)
                                  - (head_start if row.client_order_id in woken else 0.0)))
        for row in due[:self.config.orders.detail_reads_per_step]:
            try:
                if row.send_state is SendState.ABSENT:
                    self._recheck_absent(row)
                else:
                    self._refresh(row, held)
                if row.client_order_id in woken:
                    self._woken_read(row.client_order_id, woken)
            except RateLimited:
                self._set_fence(Fence.DETAIL_BUDGET, "", "Detail reads refused by the budget")
                return
        self._clear_fence(Fence.DETAIL_BUDGET)

    def _read_history(self, due: list[OrderRow], held: dict[str, Decimal] | None) -> set[str]:
        """Entries filling together, seen by one order-history read instead of one Detail read
        each (`[orders] history_fill_poll_seconds`): only while one of our entries is working
        and more orders are due than this step's Detail reads. A history row is the order as
        the broker lists it, shaped like its Detail; it counts only for a working acknowledged
        entry of ours, as sent (symbol, side, quantity), showing more filled than recorded,
        and only when this step's positions read holds at least what the trade would then be
        expected to hold: a history fill never sizes a stop on its own (a row ahead of the
        position waits for a later read, or for Detail). The fill and its average price are
        then recorded (journal row marked "history") and the trade is protected at once.
        Nothing else is taken from it: the order's state, fees, send and cancel bookkeeping
        stay with Detail, which still reads the order in turn and stays the truth: a row can
        never end an order, and a later Detail read showing less moves the fill back (the
        extra stop is then trimmed as for any Detail read). No read without a positions read
        (`held` None). A failed or budget-refused read changes nothing (Detail reads go on);
        its streak is journaled once; one refused by our budget is tried again next step. The
        read is synchronous: a hung request holds the loop until the HTTP read timeout, as a
        Detail read does. With one page of a size and order not recorded yet (H2) it may miss
        some entries; they are left to Detail. Returns the ids of the orders it updated."""
        entries = {o.client_order_id: o for o in due
                   if o.leg is Leg.ENTRY and o.send_state is SendState.ACKNOWLEDGED}
        orders = self.config.orders
        updated: set[str] = set()
        if held is None or not entries or len(due) <= orders.detail_reads_per_step:
            return updated
        now = self.clock()
        if (self._history_read_at is not None
                and now - self._history_read_at < float(orders.history_fill_poll_seconds)):
            return updated
        try:
            rows = self.broker.order_history(set(entries))
        except RateLimited as exc:
            # Our budget refused it (nothing sent; the display shares the route) or a 429
            # paused the route: tried again next step, the budget bounding it.
            self._history_failed(exc)
            return updated
        except BrokerError as exc:
            self._history_read_at = now
            self._history_failed(exc)
            return updated
        self._history_read_at = now
        self._history_failing = False
        for listed in rows:
            row = entries.get(listed.client_order_id)
            if row is None or listed.filled_quantity <= row.filled_quantity:
                continue
            if (listed.symbol != row.symbol or listed.side is not row.side
                    or listed.quantity != row.quantity or listed.filled_quantity > row.quantity
                    or listed.average_fill_price is None):
                with self.store.transaction():
                    self.store.append(HISTORY_ROW_IGNORED, {
                        "symbol": listed.symbol, "side": listed.side,
                        "quantity": listed.quantity, "filled_quantity": listed.filled_quantity,
                        "average_fill_price": listed.average_fill_price},
                        key=row.client_order_id, run_id=self.run_id)
                continue
            expected = (self.expected_quantity(self.orders(row.trade_id))
                        + listed.filled_quantity - row.filled_quantity)
            if held.get(row.symbol, ZERO) < expected:
                continue  # the position does not show it yet: a later read, or Detail
            with self.store.transaction():
                written = self.store.execute(
                    "UPDATE orders SET filled_quantity = ?, average_fill_price = ?, "
                    "updated_at = ? WHERE client_order_id = ? AND filled_quantity = ?",
                    (str(listed.filled_quantity), str(listed.average_fill_price),
                     self.store.stamp(), row.client_order_id, str(row.filled_quantity)))
                if written != 1:
                    continue
                self.store.append(ORDER_OBSERVED, {
                    "state": listed.state, "raw_status": listed.raw_status,
                    "filled_quantity": listed.filled_quantity,
                    "average_fill_price": listed.average_fill_price, "source": "history"},
                    key=row.client_order_id, run_id=self.run_id)
            updated.add(row.client_order_id)
        return updated

    def _history_failed(self, exc: BrokerError) -> None:
        if not self._history_failing:
            self._history_failing = True
            with self.store.transaction():
                self.store.append(HISTORY_READ_FAILED, {"error": type(exc).__name__},
                                  run_id=self.run_id)

    def _verify_listed(self) -> None:
        """Verify every new stop with one open-orders read, so
        fills arriving together do not wait for a Detail read per stop: a stop the list shows
        working, as sent (symbol, side, type, quantity, and the stop price to the cent the list
        rounds it to: `_read_conflict`) and with no more filled than Detail showed, counts as
        verified. Only acknowledged stops never seen
        working and not being cancelled; anything else in the list (a fill, a cancel, a
        different row) and any absence prove nothing and are left to Detail. A failed or
        budget-refused read leaves them to Detail too. The list is read every step while a new
        stop is unverified, so one listed a few polls late costs no Detail read."""
        self._list_answered = False
        new = {o.client_order_id: o for o in self.live_orders()
               if o.leg is Leg.STOP and o.send_state is SendState.ACKNOWLEDGED
               and o.broker_state is None and o.cancel_state is None}
        if not new:
            return
        try:
            rows = self.broker.open_orders()
        except BrokerError:
            return
        self._list_answered = True
        for listed in rows:
            row = new.get(listed.client_order_id)
            if (row is None or listed.state not in _WORKING or listed.symbol != row.symbol
                    or listed.side is not row.side or listed.order_type is not row.order_type
                    or listed.quantity != row.quantity
                    or listed.filled_quantity != row.filled_quantity
                    or self._read_conflict(row, listed) is not None):
                continue
            with self.store.transaction():
                self.store.execute(
                    "UPDATE orders SET broker_state = ?, updated_at = ? "
                    "WHERE client_order_id = ? AND broker_state IS NULL",
                    (listed.state, self.store.stamp(), row.client_order_id))
                # The same observation row a Detail read writes, marked with its source.
                self.store.append(ORDER_OBSERVED, {
                    "state": listed.state, "raw_status": listed.raw_status,
                    "filled_quantity": listed.filled_quantity,
                    "average_fill_price": listed.average_fill_price, "source": "open-orders"},
                    key=row.client_order_id, run_id=self.run_id)
                self._note_stop_accepted(row, listed.state)

    def _note_moved(self, held: dict[str, Decimal]) -> None:
        """Record each open trade's symbol whose broker position differs from what Detail
        says we hold (a fill or a stop-out Detail has not shown yet, usually), keeping the
        time a disagreement was first seen while it stays the same."""
        moved = {}
        for symbol in {t.symbol for t in self.trades()}:
            pair = (held.get(symbol, ZERO), self._expected_in(symbol))
            if pair[0] == pair[1]:
                continue
            last = self._moved.get(symbol)
            moved[symbol] = last if last is not None and last[:2] == pair else (
                *pair, self.clock())
        self._moved = moved

    def _read_first(self, row: OrderRow, cancelling: set[str]) -> int:
        """Where this order's Detail read goes, so the delay from a fill or a stop-out to its
        Detail does not grow with the number of open orders. 0, first: a live stop in a
        symbol whose broker position moved away from Detail, not read since that was first
        seen, when another stop of that symbol waits for its cancel's Detail (`cancelling`):
        a stop-out Detail has not shown yet changes what that cancel's confirmation leads to
        (a kept stop filling while a scale-out's stops are released). 1: an entry that may
        hold a fill without its stops: a live entry in a symbol whose broker position grew
        past what Detail says we hold, not read since that was first seen, or an entry whose
        cancel waits for Detail, not read since that cancel (its read shows its last fills);
        a live order a reconcile found missing from open orders, not read since (once each
        per reconcile: its read decides whether its stop is still there, and entries stay
        blocked until then); and, while the open-orders list cannot be read, a stop never read
        (entries filling in the same poll each get their stops verified before the next entry
        is read, so the first fills are not left waiting behind the last). At most `[risk]
        max_working_entries` entries work at once, so these reads are bounded and the
        fills-together start-time bound holds however many stops wait for their cancel's
        read (a flatten or reduce of many positions) or how many symbols are stopped out in
        the same poll. While the list answers it verifies new stops, however late it shows
        them, and their Detail stays in the common queue (a rejected stop is never listed),
        so the fills' reads are never spent on them. 2: a stop whose cancel waits for Detail,
        not read since that cancel (its position may have no stop until the read confirms
        it, and its close waits for it): behind at most the working entries' reads. 3: the
        other live orders in a moved symbol, not read since the move. 4: the common queue.
        Once each per event: after that read the order is back in the common queue, so a
        lasting disagreement (shares bought by hand) never starves the others. A read stamped
        at the same instant as the event may have come before it (a step reads, then
        cancels): it does not count as the read after it."""
        moved = self._moved.get(row.symbol)
        moved_unread = (moved is not None and row.live
                        and (row.last_detail_at or 0.0) <= moved[2])
        awaits_cancel = self._awaits_cancel_read(row)
        bought = moved_unread and moved is not None and moved[0] > moved[1]
        if row.leg is Leg.ENTRY and (bought or awaits_cancel):
            return 1
        if row.live and self._conflict_unread(row):
            return 1
        if (row.leg is Leg.STOP and row.live and not row.verified and row.last_detail_at is None
                and not self._list_answered):
            return 1
        if awaits_cancel:
            return 2
        if moved_unread:
            return 0 if row.leg is Leg.STOP and row.symbol in cancelling else 3
        return 4

    def _conflict_unread(self, row: OrderRow) -> bool:
        """This order's `order-conflict` fence was set after its latest Detail read (a
        reconcile found it missing from open orders): that read decides whether its stop is
        still there."""
        rows = self.store.query("SELECT set_at_epoch FROM fences WHERE name = ?",
                                (f"{Fence.ORDER_CONFLICT}:{row.client_order_id}",))
        return bool(rows) and (row.last_detail_at or 0.0) < rows[0]["set_at_epoch"]

    @staticmethod
    def _awaits_cancel_read(row: OrderRow) -> bool:
        return (row.leg is not Leg.EXIT and row.cancel_state in _CANCEL_AWAITING
                and row.cancel_at is not None and (row.last_detail_at or 0.0) <= row.cancel_at)

    def _absent_in(self, symbol: str) -> list[OrderRow]:
        """Our orders in `symbol` we gave up on (not in Detail, not in open orders), however
        old: a late fill of any of them may explain the position (indexed by symbol)."""
        return [order_from_row(r) for r in self.store.query(
            "SELECT * FROM orders WHERE symbol = ? AND send_state = ? ORDER BY rowid",
            (symbol, SendState.ABSENT))]

    def _lost_fill_suspects(self, held: dict[str, Decimal]) -> list[OrderRow]:
        """Orders we gave up on whose fill would explain the position: any in a symbol
        holding more than Detail accounts for, and an open trade's sells where it holds
        less."""
        suspects: list[OrderRow] = []
        for symbol, quantity in held.items():
            if quantity <= self._expected_in(symbol):
                continue
            suspects += self._absent_in(symbol)
        for trade in self.trades():
            orders = self.orders(trade.trade_id)
            if held.get(trade.symbol, ZERO) < self._expected_in(trade.symbol):
                suspects += [o for o in orders
                             if o.side is Side.SELL and o.send_state is SendState.ABSENT]
        return suspects

    def _recheck_absent(self, row: OrderRow) -> None:
        """Ask Detail once more about an order we gave up on; a fill there means it existed
        after all. RateLimited propagates like any budgeted read."""
        with self.store.transaction():
            self.store.execute("UPDATE orders SET last_detail_at = ? WHERE client_order_id = ?",
                               (self.clock(), row.client_order_id))
        try:
            detail = self.broker.order_detail(row.client_order_id)
        except RateLimited:
            raise
        except BrokerError:
            return
        self._resurrect(row, detail, "order given up on was found with a fill")

    def _advance(self, trade: TradeRow, held: Decimal | None) -> None:
        """`held` is None when the positions read failed: the trade is not closed, the
        quantity fence is left as it is and no closing order is sent; stops are kept."""
        orders = self.orders(trade.trade_id)
        entry = next(o for o in orders if o.leg is Leg.ENTRY)
        stops = [o for o in orders if o.leg is Leg.STOP]
        exits = [o for o in orders if o.leg is Leg.EXIT]
        expected = self.expected_quantity(orders)
        live = [o for o in orders if o.live]

        if trade.state is TradeState.OPENING and entry.filled_quantity > 0:
            self._set_trade_state(trade, TradeState.OPEN)
            trade = self.trade(trade.trade_id)
        if trade.exit_requested and trade.state is not TradeState.EXITING:
            self._set_trade_state(trade, TradeState.EXITING)
            trade = self.trade(trade.trade_id)

        if not live and expected == 0 and held == 0:
            cause = trade.exit_requested or (
                "stopped-out" if any(o.filled_quantity > 0 for o in stops)
                else "entry-not-filled" if entry.filled_quantity == 0 else "closed")
            self._close(trade, cause)
            return

        # Only entry and exit orders change the quantity on purpose; a resting stop does not.
        # One whose Detail cannot be read explains nothing: the mismatch is fenced, not excused.
        in_flight = any(o.live and not self._unproven(o) for o in (entry, *exits))
        if held is None:
            pass
        elif held == expected or in_flight:
            self._clear_fence(Fence.QUANTITY_MISMATCH, trade.trade_id)
        else:
            self._set_fence(Fence.QUANTITY_MISMATCH, trade.trade_id,
                            f"broker holds {held}, Detail says {expected}")

        if trade.state is TradeState.EXITING and trade.reducing:
            # The teardown takes over: a partial sale still working counts as a close in
            # flight (`_exit_step` sells only what it does not), and the rest is closed.
            with self.store.transaction():
                self._set_reduce(trade, ReduceState.DONE, {"why": "exit requested"})
            trade = self.trade(trade.trade_id)
        target = self._hand_over_target(trade)
        if target is not None:
            self._hand_over(trade, entry, stops, exits, expected, target)
            return
        if trade.trading_window is not WindowKind.REGULAR:
            self._advance_watched(trade, entry, exits, held, expected)
            return
        if trade.state is TradeState.EXITING and not (
                self._has_fence(Fence.SHUTTING_DOWN) and not any(e.live for e in exits)):
            self._exit_step(trade, entry, stops, exits, held, expected)
        elif trade.state is TradeState.OPEN and trade.reducing:
            self._reduce_step(trade, stops, exits, held, expected)
        else:
            # Not exiting, or shutting down mid-teardown with no close working: stop tearing
            # down and keep protection, so a drain deadline never leaves a position unstopped.
            if trade.state is TradeState.EXITING and entry.live:
                self._cancel(entry)
            # A refused close puts the trade back to open while another piece's close may
            # still work: its shares get no stop beside it.
            self._protect(trade, stops, self._unsold(trade, expected))
            self._cap_stops(trade, entry)
            if trade.state is TradeState.OPEN and not trade.exit_requested:
                self._trail_broker(self.trade(trade.trade_id), expected)
        trade = self.trade(trade.trade_id)
        self._watched_until_protected(
            trade, [o for o in self.orders(trade.trade_id) if o.leg is Leg.STOP], expected)
        trade = self.trade(trade.trade_id)
        selling = self._close_selling(trade)
        self._watch_protection(trade, exits, expected - self._reduce_pending(trade, exits)
                               - selling)
        if selling > 0:
            self._set_fence(Fence.CLOSING, trade.trade_id,
                            f"a close sells {selling} of {expected}; no stop while it works")
        else:
            self._clear_fence(Fence.CLOSING, trade.trade_id)

    def _close_selling(self, trade: TradeRow) -> Decimal:
        """Shares a working close of the whole trade still sells: released from their stop on
        purpose (the teardown cancels the stop just before the close), so protection is not
        owed for them, as for a partial sale. A close that does not fill in time is caught by
        `_watch_exit` (exit-not-filled, which alerts) and its shares get a stop again once it
        ends, so the unprotected fence and its alert stay for shares nothing is selling.
        Entries stay blocked while it works (the closing fence)."""
        if trade.reducing:
            return ZERO  # `_reduce_pending` counts the partial sale's shares
        return sum((o.open_quantity for o in self.orders(trade.trade_id)
                    if o.leg is Leg.EXIT and o.live), ZERO)

    def _unsold(self, trade: TradeRow, expected: Decimal) -> Decimal:
        """The held shares no working close sells: what stops may cover. Read from the orders
        now, so a close sent earlier in the same pass counts; a stop and a close for the same
        shares would sell them twice."""
        return max(expected - self._close_selling(trade), ZERO)

    # --- bot-watched stop (extended hours, design v2.1 section 3) ----------------------------

    def _advance_watched(self, trade: TradeRow, entry: OrderRow, exits: list[OrderRow],
                         held: Decimal | None, expected: Decimal) -> None:
        """An extended-hours trade: Webull takes no stop there (F7), so no broker stop is ever
        placed for it and the unprotected clock does not apply; the bot checks its stop price
        itself on every pass (`_watch_stop`) and exits with SELL LIMIT orders priced from the
        market (`_watched_exit`), never a MARKET order."""
        if self._outside_window(trade, expected):
            if trade.state is not TradeState.EXITING:
                self._watch_stop(trade, expected)  # a breach is still seen and requested
            return
        if trade.state is not TradeState.EXITING:
            self._watch_stop(trade, expected)
            return
        self._watches.pop(trade.trade_id, None)
        if entry.live and not self._has_fence(Fence.CANCEL_FAILED, entry.client_order_id):
            self._cancel(entry)
            return
        self._watched_exit(trade, exits, held, expected)

    def _window_open_now(self) -> WindowKind | None:
        """The window clock's answer, None without a clock or on a day not known."""
        if self.window_now is None:
            return None
        try:
            return self.window_now()
        except CalendarRefused:
            return None

    def _hand_over_target(self, trade: TradeRow) -> WindowKind | None:
        """The enabled window open now when it is not the trade's own: 09:30 (PRE to REGULAR),
        16:00 (REGULAR to POST), or the next day's first window for a trade held overnight.
        None without a window clock, outside every window, or on a day not known."""
        if self.window_now is None:
            return None
        try:
            now = self.window_now()
        except CalendarRefused:
            return None
        return None if now is None or now is trade.trading_window else now

    def _hand_over(self, trade: TradeRow, entry: OrderRow, stops: list[OrderRow],
                   exits: list[OrderRow], expected: Decimal, target: WindowKind) -> None:
        """The trade becomes a trade of `target`, the window open now (design v2.1 section
        6). Its working orders (entry, exits, and a regular trade's stops, which do not work
        outside the regular session) are cancelled first, once each; only when Detail shows
        them ended does the trade change window, in one transaction with its journal row.
        Nothing else is sent meanwhile. Its stop is watched from the change on, not from the
        transaction: into an extended window with that window's limits, into the regular session
        with the limits of the window it leaves until a broker stop is verified
        (`_watched_until_protected`). A new window's exit is never priced from the bids seen
        before the change (`_exit_base`). The first check needs a usable book above the stop, as
        after an outage, unless this run's previous pass saw the trade in the open regular
        session at most `[session] handover_max_unwatched_seconds` ago and a stop of it
        protects now (verified working then, not ended since): the broker stop protected it up
        to the regular close, so its blind clock starts here. A pass across 16:00 longer than
        the watch's max gap is no restart; one longer than that bound, or a hand-over after
        passes with no window open, is an outage."""
        tid = trade.trade_id
        watch_window = (target if target is not WindowKind.REGULAR
                        else trade.trading_window if trade.trading_window is not WindowKind.REGULAR
                        else None)
        if watch_window is not None and trade.state is not TradeState.EXITING:
            if tid not in self._watches and target is not WindowKind.REGULAR:
                seen_at, seen = self._regular_seen
                bound = self.config.session.handover_max_unwatched_seconds
                protected = (trade.trading_window is WindowKind.REGULAR and tid in seen
                             and Decimal(str(self.monotonic() - seen_at)) <= bound
                             and any(self.protects(s) for s in stops))
                if not protected:
                    self._open_at_start.add(tid)  # first check: a usable book above the stop
            self._watch_stop(trade, expected, window=watch_window)
            trade = self.trade(tid)
        live = [o for o in (entry, *stops, *exits) if o.live]
        for row in live:
            if not row.cancelling and row.verified:
                self._cancel(row)
        if live:
            return  # a cancel or an unknown send waits for a broker read
        reserved = trade.reserved_usd
        if target is not WindowKind.REGULAR and entry.average_fill_price is not None:
            # No broker stop from here on: the whole position is reserved against the daily
            # ceiling, as for a trade opened in the window; never lowered by a hand-over.
            held_value = expected * entry.average_fill_price
            reserved = held_value if reserved is None else max(reserved, held_value)
        with self.store.transaction():
            self.store.execute("UPDATE trades SET trading_window = ?, reserved_usd = ? "
                               "WHERE trade_id = ?",
                               (target, None if reserved is None else str(reserved), tid))
            self.store.append(WINDOW_HANDED_OVER, {
                "from": trade.trading_window, "to": target, "held": expected,
                "stop_price": trade.stop_price, "reserved_usd": reserved},
                key=tid, run_id=self.run_id)
        self._last_usable.pop(tid, None)
        self._outside_noted.pop(tid, None)
        self._clear_fence(Fence.HELD_OUTSIDE_SESSIONS, tid)
        if target is not WindowKind.REGULAR:
            # The bot-watched stop protects from here and `_watch_protection` no longer runs for
            # this trade: a regular fill whose stop was not verified yet would keep its fence
            # (and refuse every entry) until the trade closes.
            self._clear_fence(Fence.UNPROTECTED, tid)
        if target is WindowKind.REGULAR and trade.trading_window is not WindowKind.REGULAR:
            self._watched_until_stop.add(tid)

    def _watched_until_protected(self, trade: TradeRow, stops: list[OrderRow],
                                 expected: Decimal) -> None:
        """A regular trade handed over from an extended window keeps its bot-watched stop,
        with that window's limits, until a broker stop of it is verified; a BREACH or BLIND
        then asks for its exit, which is the regular close. Once protected or exiting, the
        end is journaled and the watch is never started again (a later replace or resurrect
        leaves it to the regular unprotected clock)."""
        tid = trade.trade_id
        if tid not in self._watched_until_stop:
            return
        if any(self.protects(s) for s in stops) or trade.state is TradeState.EXITING:
            self._watched_until_stop.discard(tid)
            self._watches.pop(tid, None)
            with self.store.transaction():
                self.store.append(HANDED_WATCH_ENDED, {"state": trade.state}, key=tid,
                                  run_id=self.run_id)
            return
        came_from = self.store.journal(WINDOW_HANDED_OVER, tid)[-1].body["from"]
        self._watch_stop(trade, expected, window=WindowKind(came_from))

    def window_refusal(self, trade: TradeRow) -> str | None:
        """Why nothing may be sent for an extended trade now, or None. Only PRE and POST
        trades are guarded: a regular trade's stop and close are never held back here."""
        if self.window_now is None or trade.trading_window is WindowKind.REGULAR:
            return None
        try:
            now = self.window_now()
        except CalendarRefused:
            # The day is not known to be closed: holding a held position's exit back would be
            # the unsafe side, so nothing is held back; Webull refuses what it cannot take.
            return None
        if now is None:
            return NO_WINDOW_OPEN
        if now is not trade.trading_window:
            return f"{trade.trading_window} trade in the {now} window: not handed over"
        return None

    def _outside_window(self, trade: TradeRow, expected: Decimal) -> bool:
        """Whether this pass sends nothing for an extended trade because its window is not the
        one open now. Journaled once per trade and cause; with shares held and no window
        open at all, the `held-outside-sessions` fence is set (cleared once a window is)."""
        tid = trade.trade_id
        cause = self.window_refusal(trade)
        if cause is None:
            self._outside_noted.pop(tid, None)
            if self._has_fence(Fence.HELD_OUTSIDE_SESSIONS, tid):  # also one set before a start
                self._clear_fence(Fence.HELD_OUTSIDE_SESSIONS, tid)
            return False
        if self._outside_noted.get(tid) != cause:
            self._outside_noted[tid] = cause
            with self.store.transaction():
                self.store.append(OUTSIDE_WINDOW, {"cause": cause}, key=tid,
                                  run_id=self.run_id)
        if expected > 0 and cause == NO_WINDOW_OPEN:  # one clock read per pass decides both
            self._set_fence(Fence.HELD_OUTSIDE_SESSIONS, tid, (
                f"{expected} {trade.symbol} held with no session open; {self.broker_name} takes no "
                f"order now"))
        return True

    def _watch_stop(self, trade: TradeRow, expected: Decimal,
                    window: WindowKind | None = None) -> None:
        """One check of an extended trade's stop (risk.watched_stop.watch) once it holds
        shares. Gaps and the blind clock run on the monotonic clock, the quote's age on the
        wall clock. A BREACH or BLIND verdict is journaled only with the exit request it caused,
        in one transaction: acted on once, and the trade is not watched again while exiting."""
        tid = trade.trade_id
        if expected <= 0:
            self._watches.pop(tid, None)  # nothing held yet: nothing to protect
            return
        if not self.store.journal("stop-from-fill", tid):
            trade = self._stop_from_fill(trade, [])  # no broker stop ever: derive it once
        mono = self.monotonic()
        state = self._watches.get(tid) or watched_stop.WatchState(
            started=mono, after_outage=tid in self._open_at_start)
        self._open_at_start.discard(tid)  # only its first check here counts the outage
        lim = watched_stop.watch_limits(window or trade.trading_window, self.config)
        gap = 0.0 if state.last_check is None else mono - state.last_check
        if gap > lim.max_gap_seconds:
            with self.store.transaction():
                self.store.append(WATCH_GAP, {"seconds": round(gap, 3)}, key=tid,
                                  run_id=self.run_id)
        seen = self.watch_quote(trade.symbol)
        now = datetime.fromtimestamp(self.clock(), UTC)
        result = watched_stop.watch(
            trade.stop_price, None if seen is None else seen.quote, now, mono, state, lim,
            # Prints are trades seen, whatever their age: never gated on liveness.
            prints=() if seen is None else seen.prints,
            newest_print=None if seen is None else seen.newest_print,
            stream_down=seen is not None and seen.stream_down)
        self._watches[tid] = result.state
        self._note_usable(tid, result.state)
        if result.verdict is watched_stop.Watch.HOLD:
            if result.state.last_usable == mono and result.state.last_safe == mono:
                self._trail(trade, result.state.last_usable_bid)
            return
        with self.store.transaction():
            if result.verdict is watched_stop.Watch.BLIND:
                self._fence_row(Fence.WATCH_BLIND, tid,
                                f"bot-watched stop of {trade.symbol} blind; exiting")
            if self.exit_request_row(tid, f"watched-stop-{result.verdict}"):
                self.store.append(WATCH_VERDICT, {
                    "verdict": result.verdict, "cause": result.cause,
                    "stop": trade.stop_price, "last_usable_bid": result.state.last_usable_bid,
                    "last_usable_time": result.state.last_usable_time},
                    key=tid, run_id=self.run_id)

    def entry_stop(self, trade: TradeRow) -> Decimal:
        """The stop the trade was entered with: before any trailing raise (`_trail`), so a
        strategy's 1 R (entry less stop) stays the trade's own risk, not the trailed one."""
        raised = self.store.journal(STOP_TRAILED, trade.trade_id)
        return Decimal(str(raised[0].body["from"])) if raised else trade.stop_price

    def _trail(self, trade: TradeRow, bid: Decimal | None) -> None:
        """Raise an extended trade's stop behind a usable bid above it (`[session]
        extended_stop_trails`), by the trade's own risk distance: its average fill less its stop
        at the first raise, kept from then on. Called only on a HOLD whose book was usable and
        above the stop on this very check; a stop never moves down."""
        if (not self.config.session.extended_stop_trails or bid is None
                or trade.trading_window is WindowKind.REGULAR):
            return  # a regular trade's stop is the broker's: never moved under it here
        tid = trade.trade_id
        distance = self._trail_distance(trade)
        if distance is None:
            return
        raised = watched_stop.trailed_stop(trade.stop_price, bid, distance)
        if raised is None:
            return
        with self.store.transaction():
            self.store.execute("UPDATE trades SET stop_price = ? WHERE trade_id = ?",
                               (str(raised), tid))
            self.store.append(STOP_TRAILED, {"from": trade.stop_price, "to": raised,
                                             "bid": bid, "distance": distance},
                              key=tid, run_id=self.run_id)

    def _trail_distance(self, trade: TradeRow) -> Decimal | None:
        """The trade's own risk distance for trailing, the same in every session: the one its
        first raise recorded (a watched-stop raise or a broker-stop trail replace), else its
        average fill less its stop now. None before the entry has an average fill."""
        tid = trade.trade_id
        raised_rows = self.store.journal(STOP_TRAILED, tid)
        if raised_rows:
            return Decimal(str(raised_rows[0].body["distance"]))
        stops = [o.client_order_id for o in self.orders(tid) if o.leg is Leg.STOP]
        firsts = [r for cid in stops for r in self.store.journal("replace-intent", cid)
                  if r.body.get("by") == TRAIL_BY]
        if firsts:
            return Decimal(str(min(firsts, key=lambda r: r.seq).body["distance"]))
        entry = next((o for o in self.orders(tid) if o.leg is Leg.ENTRY), None)
        if entry is None or entry.average_fill_price is None:
            return None
        return entry.average_fill_price - trade.stop_price

    def _trail_broker(self, trade: TradeRow, expected: Decimal) -> None:
        """The regular-session form of `_trail`: move a regular trade's broker STOP_LOSS up to
        the usable Massive bid less the trade's risk distance, by one replace request of the
        working stop (probe F5: Webull edits its stop price in place). Only while the regular
        session is open, the trade holds exactly the shares its one verified working stop
        covers, no fence names the trade or the stop, and no replace of it is in flight; only
        for a raise of at least `regular_trail_min_step_percent`, at most one per trade per
        `regular_trail_min_interval_seconds` and `regular_trail_replaces_per_minute` in all.
        The intent is journaled before the request, the request is sent once (hard rule 3), and
        the stop row and the trade take the new price only once Detail shows it
        (`_settle_trail`). An answer proving the order unchanged ends it; any other answer
        waits for Detail: past `regular_trail_confirm_seconds` a Detail read showing the old
        price ends it as not taken, and past `regular_trail_escalate_seconds` with neither price
        shown it goes to the operator. A request after one not taken is a new decision after a
        broker read, not a resend (hard rule 3). The allowance holds for this in-place price
        edit only: every target is above the old stop and below the bid of its time, stays known
        to the conflict check, and a stop that ends unfilled is fenced at once. It never applies
        to a place or a cancel-then-place."""
        session = self.config.session
        self._escalate_trails()
        if (not session.regular_stop_trails or trade.trading_window is not WindowKind.REGULAR
                or trade.reducing or expected <= 0
                or self._window_open_now() is not WindowKind.REGULAR):
            return
        tid = trade.trade_id
        stops = [o for o in self.orders(tid) if o.leg is Leg.STOP and o.live]
        if len(stops) != 1:
            return
        stop = stops[0]
        cid = stop.client_order_id
        if (not stop.verified or stop.cancel_state is not None or stop.filled_quantity != 0
                or stop.quantity != expected or stop.stop_price is None or cid in self._trailing
                or any(name.endswith(":" + tid) or name.endswith(":" + cid)
                       for name in self.fences())):
            return
        mono = self.monotonic()
        last = self._trail_last.get(tid)
        if last is not None and mono - last < float(session.regular_trail_min_interval_seconds):
            return
        self._trail_sent = [t for t in self._trail_sent if mono - t < MINUTE_SECONDS]
        if len(self._trail_sent) >= session.regular_trail_replaces_per_minute:
            return
        seen = self.watch_quote(trade.symbol)
        if seen is None or seen.stream_down or seen.quote is None:
            return
        now = datetime.fromtimestamp(self.clock(), UTC)
        lim = watched_stop.regular_trail_limits(self.config)
        if watched_stop.book_refusal(seen.quote, now, lim) is not None:
            return
        distance = self._trail_distance(trade)
        if distance is None:
            return
        bid = seen.quote.bid
        target = watched_stop.trailed_stop(stop.stop_price, bid, distance)
        # Detail and the open-orders list show a stop rounded to the broker's row step (Webull:
        # the cent): a target on that step, down, and on another step than the stop shows, so
        # a read tells the two prices apart.
        rows = self.broker.capabilities
        target = None if target is None else target.quantize(rows.row_price_step,
                                                             rounding=ROUND_DOWN)
        if target is None or target <= rows.shown_price(stop.stop_price) or (
                target - stop.stop_price) * HUNDRED < (
                stop.stop_price * session.regular_trail_min_step_percent):
            return
        self._trail_last[tid] = mono
        self._trail_sent.append(mono)
        with self.store.transaction():
            self.store.append("replace-intent", {
                "from": stop.stop_price, "to": target, "quantity": stop.quantity,
                "by": TRAIL_BY, "bid": bid, "distance": distance}, key=cid, run_id=self.run_id)
            self.store.append("replace-attempted", {}, key=cid, run_id=self.run_id)
        self._trailing[cid] = (target, mono)
        try:
            ack = self.broker.replace_stop_price(cid, stop.quantity, target)
        except (RateLimited, Refused) as exc:
            self._trailing.pop(cid, None)
            with self.store.transaction():
                self.store.append("replace-not-sent", {"code": getattr(
                    exc, "code", type(exc).__name__)}, key=cid, run_id=self.run_id)
            return
        except Exception as exc:  # noqa: BLE001 - not found, OutcomeUnknown, anything: Detail decides
            with self.store.transaction():
                self.store.append("replace-unknown", {"error": type(exc).__name__}, key=cid,
                                  run_id=self.run_id)
            return
        with self.store.transaction():
            self.store.append("replace-acknowledged", {
                "client_order_id": ack.client_order_id,
                "broker_order_id": ack.broker_order_id}, key=cid, run_id=self.run_id)

    def _settle_trail(self, row: OrderRow, detail: OrderDetail) -> None:
        """Inside a transaction, on a Detail (or listed) read of a stop with a trail replace in
        flight or shown not taken. The same order working, unfilled, same quantity, at a target
        confirms it (the stop row and the trade take the new price, so a later stop is never
        placed looser). Past `regular_trail_confirm_seconds`, the same order working at its old
        price ends the replace as not taken: the old stop protects, as the broker shows, and a
        later read showing the target still confirms it. The order filled, or ended after our
        own cancel, makes it moot. Ended unfilled with no cancel of ours, Webull may have
        answered with a new order we do not track (the probe's ADOPTED case): the operator
        fence is set at once, so `_replace_blocks` holds every stop and close of the trade until
        open orders prove no such order. Anything else waits."""
        cid = row.client_order_id
        pending = self._trailing.get(cid)
        late = self._trail_late.get(cid, set())
        if pending is None and not late:
            return
        if detail.state.terminal:
            self._trail_late.pop(cid, None)
            if pending is None:
                return
            self._trailing.pop(cid)
            target = pending[0]
            if detail.filled_quantity > 0 or row.cancel_state is not None:
                self.store.append("replace-moot", {"state": detail.state}, key=cid,
                                  run_id=self.run_id)
            else:
                self.store.append("replace-escalated", {"to": target, "state": detail.state},
                                  key=cid, run_id=self.run_id)
                self._fence_row(Fence.REPLACE_UNRESOLVED, cid, (
                    f"stop ended {detail.state} unfilled during a trail replace to {target}; "
                    f"{self.broker_name} may hold a new stop; operator must look"))
            return
        working = (detail.state in (OrderState.ACCEPTED, OrderState.PARTIALLY_FILLED)
                   and detail.filled_quantity == 0 and detail.quantity == row.quantity)
        if not working:
            return
        targets = late | ({pending[0]} if pending is not None else set())
        if detail.stop_price in targets:
            assert detail.stop_price is not None
            shown = detail.stop_price
            self._trailing.pop(cid, None)
            self._trail_late.pop(cid, None)
            self.store.execute("UPDATE orders SET stop_price = ?, updated_at = ? "
                               "WHERE client_order_id = ?",
                               (str(shown), self.store.stamp(), cid))
            self.store.execute("UPDATE trades SET stop_price = ? WHERE trade_id = ?",
                               (str(shown), row.trade_id))
            self.store.append("replace-confirmed", {
                "stop_price": shown, "by": TRAIL_BY,
                "broker_order_id": detail.broker_order_id}, key=cid, run_id=self.run_id)
            return
        # The row of the old price: within a row step of it, whatever way the broker rounds a
        # half step (the targets, whole steps above the one the old stop shows, were matched
        # first).
        if (pending is not None and detail.stop_price is not None and row.stop_price is not None
                and abs(detail.stop_price - row.stop_price)
                < self.broker.capabilities.row_price_step
                and self.monotonic() - pending[1]
                >= float(self.config.session.regular_trail_confirm_seconds)):
            self._trailing.pop(cid)
            self._trail_late.setdefault(cid, set()).add(pending[0])
            self.store.append("replace-not-taken", {"to": pending[0],
                                                    "shown": detail.stop_price},
                              key=cid, run_id=self.run_id)

    def _escalate_trails(self) -> None:
        """A trail replace that no Detail read showed at either price within
        `regular_trail_escalate_seconds` goes to the operator: the replace-unresolved fence
        (entries blocked, alert; `_replace_targets` and `_replace_blocks` then treat it as the
        probe's), nothing resent."""
        limit = float(self.config.session.regular_trail_escalate_seconds)
        mono = self.monotonic()
        for cid, (target, sent) in list(self._trailing.items()):
            if mono - sent < limit:
                continue
            self._trailing.pop(cid)
            with self.store.transaction():
                self.store.append("replace-escalated", {"to": target}, key=cid,
                                  run_id=self.run_id)
                self._fence_row(Fence.REPLACE_UNRESOLVED, cid, (
                    f"stop trail replace to {target} not shown by Detail at either price in "
                    f"{limit:g} s; operator must look"))

    def _note_usable(self, trade_id: str, state: watched_stop.WatchState) -> None:
        if state.last_usable_bid is not None and state.last_usable_time is not None:
            self._last_usable[trade_id] = (state.last_usable_bid, state.last_usable_time)

    def _exit_base(self, trade: TradeRow) -> tuple[Decimal, str, datetime] | None:
        """What an exit attempt is priced from, newest evidence first: the current usable
        book's bid; else the symbol's newest extended trade when it is at most
        `[session] extended_liveness_seconds` old (the book is broken but the symbol trades);
        else the current book's bid when its spread is over the window's ceiling but within
        `[session] extended_exit_max_spread_ratio` (a wide book is no evidence for the stop,
        but its bid is what a buyer pays now: a symbol that trades rarely must not hold its
        exit until a print comes; a stub book wider than that prices nothing); else the last
        usable bid
        this process saw for the trade, else the one its watch verdict
        recorded (their age is journaled with the attempt; one priced too high does not fill,
        and the next attempt prices from whatever is newer). None when there is none: the exit
        holds and tries again on the next pass."""
        seen = self.watch_quote(trade.symbol)
        now = datetime.fromtimestamp(self.clock(), UTC)
        if seen is not None:
            lim = watched_stop.watch_limits(trade.trading_window, self.config)
            if watched_stop.book_refusal(seen.quote, now, lim) is None:
                assert seen.quote is not None
                self._last_usable[trade.trade_id] = (seen.quote.bid, seen.quote.provider_time)
                return seen.quote.bid, "bid", seen.quote.provider_time
            if seen.newest_print is not None:
                price, at = seen.newest_print
                age = Decimal(str((now - at).total_seconds()))
                if (-age <= self.config.risk.max_clock_skew_seconds
                        and age <= self.config.session.extended_liveness_seconds):
                    return price, "last-trade", at
            wide = replace(lim, max_spread_ratio=self.config.session.extended_exit_max_spread_ratio)
            if watched_stop.book_refusal(seen.quote, now, wide) is None:
                assert seen.quote is not None
                return seen.quote.bid, "wide-bid", seen.quote.provider_time
        last = self._last_usable.get(trade.trade_id)
        if last is not None:
            return last[0], "last-usable-bid", last[1]
        handed = self.store.journal(WINDOW_HANDED_OVER, trade.trade_id)
        since = handed[-1].seq if handed else None
        for row in reversed(self.store.journal(WATCH_VERDICT, trade.trade_id)):
            if since is not None and row.seq < since:
                break  # a bid of the window before the hand-over is no price now
            bid, at = row.body.get("last_usable_bid"), row.body.get("last_usable_time")
            if bid is not None and at is not None:
                return Decimal(str(bid)), "verdict-bid", datetime.fromisoformat(str(at))
        return None

    def _exit_waits(self, last: OrderRow, mono: float) -> bool:
        """Whether the next exit attempt waits after `last` ended. Only a cancel the bot asked
        for, confirmed by Detail, is re-offered at once, and a send our own request budget
        refused (nothing reached Webull) goes again on the next pass. Anything else (refused by
        the broker, or REJECTED, CANCELLED or EXPIRED by it: a halt, the session's end) waits
        `[session] extended_exit_slow_seconds` from when the bot first saw it ended."""
        if last.send_state is SendState.REFUSED and self.store.query(
                "SELECT 1 FROM orders WHERE client_order_id = ? AND refusal = ?",
                (last.client_order_id, RATE_LIMITED)):
            return False
        if (last.cancel_state is not None and last.broker_state is OrderState.CANCELLED):
            return False
        ended = self._exit_ended.setdefault(last.client_order_id, mono)
        return mono - ended < float(self.config.session.extended_exit_slow_seconds)

    def _watched_exit(self, trade: TradeRow, exits: list[OrderRow], held: Decimal | None,
                      expected: Decimal) -> None:
        """One SELL LIMIT (session ALL) at a time for what is held, priced by
        risk.extended_exit from the market. An unfilled one is cancelled once its time is up
        and only after Detail shows it ended is the rest offered again, one offset step lower:
        never two at once, never a replace. A refused one waits the slow spacing. There is no
        floor and no end but flat: each attempt is a new decision recorded before its send."""
        tid = trade.trade_id
        session = self.config.session
        live = [e for e in exits if e.live]
        attempts = [e for e in exits if e.order_type is OrderType.LIMIT
                    and e.send_state is not SendState.REFUSED]
        mono = self.monotonic()
        if live:
            row = live[-1]
            if row.cancelling or not row.verified:
                return  # a cancel or an unknown send waits for a broker read; nothing is sent
            sent = self._exit_sent.get(row.client_order_id)
            due = float(extended_exit.spacing_seconds(len(attempts) - 1, session))
            if sent is None:
                self._exit_sent[row.client_order_id] = mono  # after a start: a full period
            elif (mono - sent >= due and row.client_order_id in self._detail_answered_ids):
                self._cancel(row)
            return
        waits = bool(exits) and self._exit_waits(exits[-1], mono)
        slow = len(attempts) >= session.extended_exit_slow_after_attempts
        if waits or slow:
            # The cause is fixed at the first set: say why the exits slowed down.
            why = (f"not filled after {len(attempts)} attempts" if slow
                   else f"refused or ended by {self.broker_name} without a fill")
            self._set_fence(Fence.EXTENDED_EXIT_SLOW, tid, (
                f"exit of {expected} {trade.symbol} {why}; "
                f"offered again every {session.extended_exit_slow_seconds} s until flat"))
        if waits:
            return
        if not self._may_close(trade, held, expected):
            return  # never sell on positions and Detail that disagree; the fence is set
        base = self._exit_base(trade)
        if base is None:
            return  # no usable bid ever seen: hold and look again on the next pass
        bid, source, at = base
        limit = extended_exit.exit_price(bid, len(attempts), session)
        if limit is None:
            return
        with self.store.transaction():
            cid = self._write_intent(tid, Leg.EXIT, trade.symbol, Side.SELL, OrderType.LIMIT,
                                     expected, limit_price=limit)
            self.store.append(EXTENDED_EXIT_PRICE, {
                "client_order_id": cid, "attempt": len(attempts), "base": bid,
                "source": source, "base_time": at,
                "offset_percent": extended_exit.offset_percent(len(attempts), session),
                "limit_price": limit}, key=tid, run_id=self.run_id)
        self._exit_sent[cid] = mono
        self._send(cid)

    def _cap_stops(self, trade: TradeRow, entry: OrderRow) -> None:
        """An entry filling in pieces adds stops with each observation; the session flatten
        cancels them one at a time, so their number is bounded: once the trade holds
        `max_stops_per_trade` minus what one more observation adds, the entry's rest is
        cancelled (journaled), and the fills Detail shows by the read that confirms it still
        get their stop (hard rule 2). Only with several slots: with one, the
        entry keeps filling to its size and the one position's flatten has the whole window."""
        if (not entry.live or entry.cancelling
                or self.config.risk.max_open_positions <= 1):
            return
        stops = [o for o in self.orders(trade.trade_id) if o.leg is Leg.STOP and o.live]
        room = self.config.orders.max_stops_per_trade - STOPS_PER_FILL
        if len(stops) < room:
            return
        with self.store.transaction():
            self.store.append("entry-capped", {"stops": len(stops), "limit":
                                               self.config.orders.max_stops_per_trade},
                              key=trade.trade_id, run_id=self.run_id)
        self._cancel(entry)

    def _reduce_step(self, trade: TradeRow, stops: list[OrderRow], exits: list[OrderRow],
                     held: Decimal | None, expected: Decimal) -> None:
        """One partial sale: release stops covering exactly the shares to sell (the rest stay
        under their stops all along), then one MARKET SELL for them, never resent. Stops are
        released only after this process read their Detail (as for a close); the sale goes
        out only once Detail shows them ended and the broker position agrees with Detail.
        When no set of stops matches exactly any more, nothing is released and the reduce
        ends unsent."""
        assert trade.reduce_quantity is not None
        sales = self._reduce_sales(trade, exits)
        if trade.reduce_state is ReduceState.SENT:
            working = [s for s in sales if s.live]
            if working:
                self._watch_exit(trade, working)
                self._protect(trade, stops,
                              expected - sum((s.open_quantity for s in working), ZERO))
                return
            with self.store.transaction():
                self._set_reduce(trade, ReduceState.DONE, {
                    "sold": sum((s.filled_quantity for s in sales), ZERO)})
            self._protect(trade, stops, expected)
            return
        target = expected - trade.reduce_quantity
        if target <= 0:
            # A kept stop filled while the sale's stops were being released: the price traded
            # through the stop, so the released shares are not stopped again at it (Webull's
            # answer to a sell stop above the market is unproven). They are closed at market
            # by the exit (`_exit_step`); the fact is journaled first.
            with self.store.transaction():
                self._set_reduce(trade, ReduceState.DONE, {
                    "not_sent": f"a kept stop filled; holds {expected}, closing at market"})
                if expected > 0:
                    self.exit_request_row(trade.trade_id, STOP_FILLED_DURING_REDUCE)
            return
        refusal = self.close_refusal()
        if refusal is not None:
            with self.store.transaction():
                self._set_reduce(trade, ReduceState.DONE, {"not_sent": refusal})
            self._protect(trade, stops, expected)
            return
        if not self._may_close(trade, held, expected):
            self._protect(trade, stops, expected)  # wait until positions and Detail agree
            return
        if self._replace_blocks(trade, stops):
            return
        live_stops = [s for s in stops if s.live]
        covered = sum((s.open_quantity for s in live_stops), ZERO)
        if covered > target:
            release = _stops_to_release(live_stops, covered - target)
            if release is None:  # the stops changed (a partial stop fill, say): no exact set
                with self.store.transaction():
                    self._set_reduce(trade, ReduceState.DONE, {
                        "not_sent": f"no live stops cover exactly {covered - target}"})
                self._protect(trade, stops, expected)
                return
            for stop in release:
                if stop.client_order_id in self._detail_answered_ids:
                    self._cancel(stop)
            return  # the sale waits until Detail shows the released stops ended
        with self.store.transaction():
            cid = self._write_intent(trade.trade_id, Leg.EXIT, trade.symbol, Side.SELL,
                                     OrderType.MARKET, trade.reduce_quantity)
            self._set_reduce(trade, ReduceState.SENT, {"client_order_id": cid})
        self._send(cid)
        self._protect(trade, stops, target)

    def _protect(self, trade: TradeRow, stops: list[OrderRow], target: Decimal) -> None:
        """Keep live stops covering `target` (Detail quantity, never the positions read)."""
        covered = sum((s.open_quantity for s in stops if s.live), ZERO)
        if covered > target:
            self._set_fence(Fence.OVER_PROTECTED, trade.trade_id,
                            f"stops cover {covered}, Detail holds {target}")
            self._trim_stops(stops, target)
        else:
            self._clear_fence(Fence.OVER_PROTECTED, trade.trade_id)
        if covered >= target:
            self._clear_fence(Fence.STOP_HELD, trade.trade_id)
            return
        if self._replace_blocks(trade, stops):
            return
        trade = self._stop_from_fill(trade, stops)
        orders = self.config.orders
        if trade.stop_failures > orders.stop_retry_attempts:
            if not self._has_fence(Fence.STOP_REJECTED, trade.trade_id):
                with self.store.transaction():
                    self._failed_stop_row(Fence.STOP_REJECTED, trade.trade_id,
                                          "protective stop refused after retries; exiting")
                self.request_exit(trade.trade_id, "stop-rejected")
            return
        if (trade.last_stop_failure_at is not None and self.clock() - trade.last_stop_failure_at
                < float(orders.stop_retry_spacing_seconds)):
            return
        pieces = _stop_pieces(trade, covered, target - covered)
        while pieces:
            quantity = pieces.pop(0)
            apart = self._apart_by_quantity(trade, quantity, len(pieces))
            if apart:
                pieces[:0] = apart
                quantity = pieces.pop(0)
            with self.store.transaction():
                cid = self._write_intent(trade.trade_id, Leg.STOP, trade.symbol, Side.SELL,
                                         OrderType.STOP_LOSS, quantity,
                                         stop_price=self._distinct_stop_price(
                                             trade.symbol, quantity, trade.stop_price))
            self._send(cid)
            if self.order(cid).send_state is not SendState.ACKNOWLEDGED:
                return  # the next pass decides again (refusal spacing, unknown outcome)

    def _apart_by_quantity(self, trade: TradeRow, quantity: Decimal,
                           pending: int) -> list[Decimal]:
        """A piece that clashes with a live stop of ours (same quantity at the trade's stop
        price) on a stock where one tick is at least `[orders] stop_split_tick_share` of the
        stop distance (entry average fill less stop): placed as `quantity` - 1 and 1 at the
        trade's own stop price instead of a tick higher (#603 review: a tick is a large
        part of a 2 % stop under about 5 USD; Webull accepts the same price with another
        quantity, probe T D1). Only when neither part clashes too and the trade's live stops
        plus the `pending` pieces and both parts stay within `[orders] max_stops_per_trade`
        (the flatten bound counts that cap), less what one more observation adds while the
        entry still works with several slots (`_cap_stops` keeps that room for it); otherwise
        [] and the price moves a tick
        (`_distinct_stop_price`). The parts are placed in this order, so the stops placed first
        still cover exactly the scale-out shares. Journaled when it splits."""
        price = trade.stop_price
        if quantity < 2 or not self._stop_clashes(trade.symbol, quantity, price):
            return []
        orders = self.orders(trade.trade_id)
        entry = next(o for o in orders if o.leg is Leg.ENTRY)
        fill = entry.average_fill_price
        if fill is None or fill <= price:
            return []
        if tick(price) < self.config.orders.stop_split_tick_share * (fill - price):
            return []
        parts = [quantity - 1, Decimal(1)]
        live = sum(1 for o in orders if o.leg is Leg.STOP and o.live)
        # An entry still working may fill once more after `_cap_stops` cancels it: that
        # observation's stops (up to STOPS_PER_FILL) must still fit under the cap.
        room = self.config.orders.max_stops_per_trade - (
            STOPS_PER_FILL if entry.live and self.config.risk.max_open_positions > 1 else 0)
        if (live + pending + len(parts) > room
                or any(self._stop_clashes(trade.symbol, part, price) for part in parts)):
            return []
        with self.store.transaction():
            self.store.append("stop-quantity-split", {
                "stop": price, "quantity": quantity, "parts": parts, "tick": tick(price),
                "distance": fill - price}, key=trade.trade_id, run_id=self.run_id)
        return parts

    def _stop_clashes(self, symbol: str, quantity: Decimal, price: Decimal) -> bool:
        """A live SELL stop of ours in `symbol` with this quantity and stop price exists, and
        the broker refuses a stop identical to a working one (`refuses_identical_stops`), so
        a new one like it would be refused."""
        return self.broker.capabilities.refuses_identical_stops and any(
            o.symbol == symbol and o.leg is Leg.STOP and o.side is Side.SELL
            and o.quantity == quantity and o.stop_price == price for o in self.live_orders())

    def _distinct_stop_price(self, symbol: str, quantity: Decimal, price: Decimal) -> Decimal:
        """`price`, or one valid tick higher per clash, so that the new SELL stop is not
        identical to a live one of ours in `symbol`, when the broker refuses a stop identical
        to a working one (`refuses_identical_stops`; Webull does: same quantity and stop price
        is a duplicate), while a different quantity or price is accepted (docs/webull-facts.md,
        probe T D1). Equal pieces (an even
        scale-out split, equal partial fills) would otherwise be refused and their shares left
        unstopped. Higher is tighter for a long, so the planned loss only shrinks; no live stop
        is cancelled or changed. Journaled when it moves the price."""
        if not self.broker.capabilities.refuses_identical_stops:
            return price
        taken = {o.stop_price for o in self.live_orders()
                 if o.symbol == symbol and o.leg is Leg.STOP and o.side is Side.SELL
                 and o.quantity == quantity}
        distinct = price
        while distinct in taken:
            distinct += tick(distinct)
        if distinct != price:
            self.store.append("stop-price-distinct", {"stop": price, "placed": distinct,
                                                      "quantity": quantity},
                              key=symbol, run_id=self.run_id)
        return distinct

    def _replace_blocks(self, trade: TradeRow, stops: list[OrderRow]) -> bool:
        """A replace of this trade's stop is unresolved, so Webull may hold a new stop we do
        not track. Place no stop and sell nothing (either could sell the same share twice)
        until two reads of open orders in a row, each started after the replace fence and
        with the trade's live stops unchanged in between, show no working SELL in the symbol
        that is not ours. Webull may list the new order a read late, so one clean read is not
        enough. The read is made here, at the decision, at most once per
        `reconcile_interval_seconds` per trade; between reads, and after a failed read, the
        hold stays. It is shown as the `stop-held:<trade>` fence (one row per cause)."""
        tid = trade.trade_id
        fence_ages = [self._fence_age(f"{Fence.REPLACE_UNRESOLVED}:{s.client_order_id}")
                      for s in stops]
        ages = [age for age in fence_ages if age is not None]
        if not ages:
            self._held_reads.pop(tid, None)
            self._clear_fence(Fence.STOP_HELD, tid)
            return False
        started = self.clock()
        fenced_at = started - min(ages)
        live = tuple(sorted(s.client_order_id for s in stops if s.live))
        last = self._held_reads.get(tid)
        if last is not None and (last[0] < fenced_at or last[1] != live):
            last = None  # a read from before the replace, or before our stops changed
        if last is not None and started - last[0] < float(
                self.config.orders.reconcile_interval_seconds):
            self._hold(tid, None)
            return True
        try:
            rows = self.broker.open_orders()
        except BrokerError:
            self._held_reads.pop(tid, None)
            self._hold(tid, None)
            return True
        ours = self.orders_by_id(o.client_order_id for o in rows if o.client_order_id)
        foreign = sorted(o.client_order_id for o in rows
                         if o.symbol == trade.symbol and o.side is Side.SELL
                         and not o.state.terminal and o.client_order_id not in ours)
        if foreign:
            self._held_reads[tid] = (started, live, 0)
            self._hold(tid, f"stop and close held: untracked SELL {', '.join(foreign)} rests "
                            f"in {trade.symbol} after an unresolved replace; resolve it in "
                            f"the {self.broker_name} app")
            return True
        clean = 1 if last is None else last[2] + 1
        if clean < 2:
            self._held_reads[tid] = (started, live, clean)
            self._hold(tid, None)
            return True
        self._held_reads.pop(tid, None)
        self._clear_fence(Fence.STOP_HELD, tid)
        return False

    def _hold(self, trade_id: str, cause: str | None) -> None:
        """Set `stop-held:<trade>`. `cause` None keeps the cause already set, if any; a
        changed cause replaces it (one journal row each)."""
        name = f"{Fence.STOP_HELD}:{trade_id}"
        current = self.fences().get(name)
        if cause is None:
            if current is not None:
                return
            cause = ("stop and close held after an unresolved replace: open orders not yet "
                     f"shown clean twice; check the {self.broker_name} app")
        if current == cause:
            return
        if current is not None:
            self._clear_fence(Fence.STOP_HELD, trade_id)
        self._set_fence(Fence.STOP_HELD, trade_id, cause)

    def _trim_stops(self, stops: list[OrderRow], target: Decimal) -> None:
        """Cancel whole stops that are not needed, largest first, never going below `target`:
        a stop for shares we no longer hold could sell short. Stops already being cancelled
        do not count as kept. An excess no whole stop fits stays fenced (safer than less)."""
        keep = [s for s in stops if s.live and not s.cancelling]
        excess = sum((s.open_quantity for s in keep), ZERO) - target
        for stop in sorted(keep, key=lambda s: s.open_quantity, reverse=True):
            if ZERO < stop.open_quantity <= excess and stop.send_state is SendState.ACKNOWLEDGED:
                self._cancel(stop)
                excess -= stop.open_quantity

    def _stop_from_fill(self, trade: TradeRow, stops: list[OrderRow]) -> TradeRow:
        """Before the first stop: derive it from the observed average fill when the trade asks
        for it (the limit-based price was only the worst case for the planned-loss check)."""
        if trade.stop_percent_below_fill is None or stops:
            return trade
        if self.store.journal(STOP_TRAILED, trade.trade_id):
            return trade  # a trailed stop was derived already and never moves down
        entry = next(o for o in self.orders(trade.trade_id) if o.leg is Leg.ENTRY)
        if entry.average_fill_price is None:
            return trade
        factor = 1 - trade.stop_percent_below_fill / Decimal(100)
        derived = (entry.average_fill_price * factor).quantize(Decimal("0.01"),
                                                                rounding=ROUND_DOWN)
        if not ZERO < derived < entry.average_fill_price or derived == trade.stop_price:
            return trade
        with self.store.transaction():
            self.store.execute("UPDATE trades SET stop_price = ? WHERE trade_id = ?",
                               (str(derived), trade.trade_id))
            self.store.append("stop-from-fill", {"fill": entry.average_fill_price,
                                                 "stop": derived, "bound": trade.stop_price},
                              key=trade.trade_id, run_id=self.run_id)
        return self.trade(trade.trade_id)

    def _watch_protection(self, trade: TradeRow, exits: list[OrderRow],
                          expected: Decimal) -> None:
        """Fence while the held quantity lacks a verified stop; exit if that lasts too long."""
        stops = [o for o in self.orders(trade.trade_id) if o.leg is Leg.STOP]
        verified = sum((s.open_quantity for s in stops if self.protects(s)), ZERO)
        if expected <= 0 or verified >= expected:
            self._clear_fence(Fence.UNPROTECTED, trade.trade_id)
            return
        self._set_fence(Fence.UNPROTECTED, trade.trade_id,
                        f"verified stop covers {verified} of {expected}")
        # Stops last seen working, with no cancel of ours, whose Detail is only unreadable now:
        # they are not proof (the fences above alert), but closing for them would cancel a
        # likely working stop and end the day's entries over a read outage. No exit for them.
        unreadable = sum((s.open_quantity for s in stops if s.verified and not s.cancelling
                          and self._detail_lost(s) and not self._conflicted(s)), ZERO)
        if verified + unreadable >= expected:
            return
        age = self._fence_age(f"{Fence.UNPROTECTED}:{trade.trade_id}") or 0.0
        exiting = trade.state is TradeState.EXITING or any(e.live for e in exits)
        if age >= float(self.config.orders.max_unprotected_seconds) and not exiting:
            # Asked every pass: refused while an earlier close waits for the operator, taken
            # as soon as they clear that fence.
            self.request_exit(trade.trade_id, "unprotected-too-long")
            if not self._has_fence(Fence.UNPROTECTED_TIMEOUT, trade.trade_id):
                # From the exit-refused fence, not from request_exit's answer: that is also
                # False when an exit was already requested earlier in this pass (stop-rejected),
                # and telling the operator to sell by hand then would double the sale.
                refused = self._has_fence(Fence.EXIT_REFUSED, trade.trade_id)
                # A stop whose latest Detail read failed is not cancelled by the exit
                # (`_exit_step`), so the close waits for its Detail: say so, not "exiting".
                unread = any(s.live and self._failing_since(s.client_order_id) is not None
                             for s in stops)
                if refused:
                    text = (f"no verified stop for {int(age)} s and the closing order was "
                            f"refused before: close the position in the {self.broker_name} app")
                elif unread:
                    text = (f"no verified stop for {int(age)} s and a stop's Detail cannot be "
                            "read: that stop is kept, nothing is sold; close the position in "
                            f"the {self.broker_name} app")
                else:
                    text = f"no verified stop for {int(age)} s; exiting"
                with self.store.transaction():
                    self._failed_stop_row(Fence.UNPROTECTED_TIMEOUT, trade.trade_id, text)

    def _exit_step(self, trade: TradeRow, entry: OrderRow, stops: list[OrderRow],
                   exits: list[OrderRow], held: Decimal | None, expected: Decimal) -> None:
        """Teardown in a safe order: entry first (stops keep protecting late fills), then the
        stops, then one closing order for exactly the agreed quantity. Whenever the close
        cannot be sent, protection is restored instead of waiting unprotected."""
        if entry.live and not self._has_fence(Fence.CANCEL_FAILED, entry.client_order_id):
            self._cancel(entry)
            self._protect(trade, stops, self._unsold(trade, expected))
            return
        # An entry still working after every cancel (CANCEL_FAILED, operator alerted) must not
        # keep the filled shares from being closed: they are closed now, and any later fill
        # of that entry is protected and closed by the following passes.
        live_stops = [s for s in stops if s.live]
        live_exits = [e for e in exits if e.live]
        selling = sum((e.open_quantity for e in live_exits), ZERO)
        if live_exits:
            self._watch_exit(trade, live_exits)
            if self._has_fence(Fence.EXIT_NOT_FILLED, trade.trade_id):
                return  # a close waits for the operator
            if not live_stops and expected <= selling:
                return  # everything held is being sold
        elif self._has_fence(Fence.EXIT_NOT_FILLED, trade.trade_id):
            # A close that did not fill in time has ended (cancelled or expired): send no other
            # close until the operator has looked; keep what is held under a stop meanwhile.
            self._protect(trade, stops, max(expected, ZERO))
            return
        if not self._may_close(trade, held, expected, selling):
            # Positions and Detail disagree in a way a sale could get wrong: never sell on
            # that; keep the Detail quantity no close sells yet protected until they agree
            # (the mismatch fence is already set).
            self._protect(trade, stops, max(expected - selling, ZERO))
            return
        if not self._has_fence(Fence.MARKET_CLOSED, trade.trade_id):
            refusal = self.close_refusal()
            if refusal is not None:
                self._set_fence(Fence.MARKET_CLOSED, trade.trade_id, (
                    f"{trade.exit_requested} of {expected} {trade.symbol} not sent: {refusal}; "
                    f"the stop stays. Close the position in the {self.broker_name} app, or "
                    "clear this fence in the next regular session and the bot sends the close"))
        if self._has_fence(Fence.MARKET_CLOSED, trade.trade_id):
            self._protect(trade, stops, expected - selling)  # no MARKET order outside the session
            return
        if self._replace_blocks(trade, stops):
            return  # keep our stops; a sale could add to an untracked stop of the replace
        # Sell what no live stop covers and no working close sells yet: a piece whose stop's
        # cancel Detail has confirmed goes out at once, never after another piece's fill (a
        # stop leaves `live` only when Detail shows it ended). Live stops, working closes and
        # this sale never exceed the agreed quantity.
        uncovered = expected - sum((s.open_quantity for s in live_stops), ZERO) - selling
        if uncovered > 0:
            with self.store.transaction():
                cid = self._write_intent(trade.trade_id, Leg.EXIT, trade.symbol, Side.SELL,
                                         OrderType.MARKET, uncovered)
            self._send(cid)
        if self._cancel_in_flight():
            # One stop at a time, across every trade: the next stop is cancelled only once the
            # previous cancel is confirmed and its shares' close is sent, so shares wait
            # without a stop and a sale for one cancel read, whatever the slots, the stops per
            # trade and the closes' fill delays. A trade not yet started keeps its stops whole;
            # the sale just sent above (a late fill's shares) sells its shares itself, unless it
            # was refused, and then they are stopped again here.
            if not live_exits and not any(s.cancelling for s in stops):
                self._protect(trade, stops, self._unsold(trade, expected))
            return
        for stop in live_stops:
            if self._has_fence(Fence.CANCEL_FAILED, stop.client_order_id):
                # Still working after every cancel (the fence alerts the operator): it keeps
                # covering its shares, and the trade's other stops go on without it.
                continue
            if stop.client_order_id not in self._detail_answered_ids:
                # Spec 9: a cancel only Detail can confirm is sent only after this process's
                # latest Detail read of the stop was answered; while it fails the stop keeps
                # protecting and still counts as covering, so nothing is sold for its shares.
                # A read failing too long sets the detail-unreadable fence, which alerts.
                continue
            self._cancel(stop)
            return

    def _cancel_in_flight(self) -> bool:
        """Whether a stop's cancel waits for Detail (its shares may have no stop until the read
        confirms it and their close is sent). A stop whose Detail reads keep failing (the
        detail-unreadable fence alerts) does not hold the others back."""
        return any(o.leg is Leg.STOP and o.cancelling and not self._detail_lost(o)
                   for o in self.live_orders())

    def _may_close(self, trade: TradeRow, held: Decimal | None, expected: Decimal,
                   selling: Decimal = ZERO) -> bool:
        """Whether a close of this trade's own Detail quantity may be sent.
        Agreement allows it, and so does the broker holding less by no more than
        `selling`, what this trade's working closes still sell (a close may have filled before
        Detail shows it; only the rest is sold). The broker holding MORE than all open trades in the
        symbol account for (shares bought by hand, say) allows it too: only `expected` is
        sold, which is never more than held, and the extra shares are never touched; the
        quantity-mismatch fence stays. Not while an entry in the symbol is still working: the
        extra may be its fill that Detail does not show yet. The broker holding fewer refuses:
        never sell shares that may not be there."""
        if held is None or expected <= 0:
            return False
        if held == expected or expected - selling <= held < expected:
            return True
        if held < self._expected_in(trade.symbol):
            return False
        return not any(o.symbol == trade.symbol and o.leg is Leg.ENTRY
                       for o in self.live_orders())

    def _watch_exit(self, trade: TradeRow, live_exits: list[OrderRow]) -> None:
        """A closing order not filled `max_exit_seconds` after its send attempt (store clock,
        the journaled attempt) gets an operator fence, which alerts. Nothing is resent,
        cancelled or added: a halt or no buyers need the operator's eyes, not another order."""
        if self._has_fence(Fence.EXIT_NOT_FILLED, trade.trade_id):
            return
        now = datetime.fromisoformat(self.store.stamp())
        limit = float(self.config.orders.max_exit_seconds)
        for row in live_exits:
            attempts = self.store.journal(f"order-{SendState.ATTEMPTED}", row.client_order_id)
            if not attempts:
                continue  # never attempted: not at the broker
            age = (now - datetime.fromisoformat(attempts[0].at_utc)).total_seconds()
            if age < limit:
                continue
            self._set_fence(Fence.EXIT_NOT_FILLED, trade.trade_id,
                            f"closing order {row.client_order_id} for {row.quantity} "
                            f"{trade.symbol} not filled after {int(age)} s "
                            f"(filled {row.filled_quantity}, state "
                            f"{row.broker_state or row.send_state}); nothing more is sent: "
                            f"look in the {self.broker_name} app (halt? no buyers?)")
            return

    def _set_trade_state(self, trade: TradeRow, state: TradeState) -> None:
        with self.store.transaction():
            self.store.execute("UPDATE trades SET state = ? WHERE trade_id = ?",
                               (state, trade.trade_id))
            self.store.append("trade-state", {"from": trade.state, "to": state},
                              key=trade.trade_id, run_id=self.run_id)

    def _close(self, trade: TradeRow, cause: str) -> None:
        with self.store.transaction():
            self._close_row(trade, cause)

    def _close_row(self, trade: TradeRow, cause: str) -> None:
        """Close the trade inside an already open transaction."""
        self.store.execute(
            "UPDATE trades SET state = ?, closed_at = ?, close_cause = ? WHERE trade_id = ?",
            (TradeState.CLOSED, self.store.stamp(), cause, trade.trade_id))
        self.store.append("trade-closed", {"cause": cause}, key=trade.trade_id,
                          run_id=self.run_id)
        for fence in (Fence.UNPROTECTED, Fence.QUANTITY_MISMATCH, Fence.OVER_PROTECTED,
                      Fence.STOP_HELD, Fence.WATCH_BLIND, Fence.EXTENDED_EXIT_SLOW,
                      Fence.HELD_OUTSIDE_SESSIONS, Fence.CLOSING, *CLEARED_BY_CLOSE):
            self._unfence_row(fence, trade.trade_id)

    # --- stop replace (probe F5) --------------------------------------------------------------

    def replace_intent(self, stop: OrderRow, stop_price: Decimal, facts: dict[str, Any]) -> None:
        """Durable BEFORE the replace request: the intent, and an operator fence that a
        confirmed result (`replace_confirmed`), the operator, or the settled end of the trade
        (`_settle_fences`) clears, so a crash or an unknown outcome leaves entries blocked while
        a stop at an unknown price may still sell."""
        cid = stop.client_order_id
        with self.store.transaction():
            self.store.append("replace-intent", {"from": stop.stop_price, "to": stop_price,
                                                 "quantity": stop.quantity, **facts},
                              key=cid, run_id=self.run_id)
            self._fence_row(Fence.REPLACE_UNRESOLVED, cid,
                            f"stop replace to {stop_price} not confirmed; operator must look")
        with self.store.transaction():
            self.store.append("replace-attempted", {}, key=cid, run_id=self.run_id)

    def replace_outcome(self, cid: str, outcome: str, body: dict[str, Any],
                        *, unchanged: bool = False) -> None:
        """Record the answer to the replace request. Only an answer proving the order did not
        change (Refused, or the local budget) lifts the fence here."""
        with self.store.transaction():
            self.store.append(f"replace-{outcome}", body, key=cid, run_id=self.run_id)
            if unchanged:
                self._drop_replace_fence(cid, f"replace-{outcome}")

    def replace_confirmed(self, cid: str, stop_price: Decimal, how: dict[str, Any]) -> None:
        """Detail and open orders showed the same order working at the new price; the trade
        takes it too, so a re-placed stop never goes back to the looser price."""
        with self.store.transaction():
            self.store.execute("UPDATE orders SET stop_price = ?, updated_at = ? "
                               "WHERE client_order_id = ?",
                               (str(stop_price), self.store.stamp(), cid))
            self.store.execute("UPDATE trades SET stop_price = ? WHERE trade_id = "
                               "(SELECT trade_id FROM orders WHERE client_order_id = ?)",
                               (str(stop_price), cid))
            self.store.append("replace-confirmed", {"stop_price": stop_price, **how}, key=cid,
                              run_id=self.run_id)
            self._drop_replace_fence(cid, "replace-confirmed")

    def _drop_replace_fence(self, cid: str, by: str) -> None:
        """Inside a transaction."""
        name = f"{Fence.REPLACE_UNRESOLVED}:{cid}"
        if self.store.execute("DELETE FROM fences WHERE name = ?", (name,)):
            self.store.append("fence-cleared", {"by": by}, key=name, run_id=self.run_id)

    def adopt_replacement(self, old: OrderRow, old_detail: OrderDetail,
                          detail: OrderDetail, expected_stop: Decimal) -> None:
        """Webull answered the replace with a NEW order (`old_detail` shows the old one
        terminal): track it as this trade's stop so protection and teardown see it. Its stop
        price is the one shown, or `expected_stop` when the row shows none (journaled as not
        shown). The replace fence stays set."""
        stop_price = expected_stop if detail.stop_price is None else detail.stop_price
        # trades.stop_price is not moved here (unlike `replace_confirmed`): the new price may
        # never have been shown by Webull, so it stays an expectation on this order row only.
        with self.store.transaction():
            self._apply_detail(old, old_detail, resurrected=False)
            self.store.execute(
                "INSERT INTO orders(client_order_id, trade_id, leg, symbol, side, order_type, "
                "quantity, limit_price, stop_price, send_state, broker_state, "
                "filled_quantity, average_fill_price, broker_order_id, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)",
                (detail.client_order_id, old.trade_id, Leg.STOP, detail.symbol, detail.side,
                 detail.order_type, str(detail.quantity),
                 str(stop_price), SendState.ACKNOWLEDGED, detail.state, str(detail.filled_quantity),
                 None if detail.average_fill_price is None else str(detail.average_fill_price),
                 detail.broker_order_id, self.store.stamp()))
            self.store.append("order-adopted", {"replaces": old.client_order_id,
                                                "stop_price": stop_price,
                                                "stop_price_shown": detail.stop_price is not None,
                                                "state": detail.state},
                              key=detail.client_order_id, run_id=self.run_id)

    # --- shutdown --------------------------------------------------------------------------

    def shutdown_pending(self) -> list[str]:
        """One shutdown pass (spec 11): cancel working entries, keep protecting fills, leave
        stops resting. Returns what still blocks a clean stop (empty = done)."""
        with self.store.transaction():
            self._fence_row(Fence.SHUTTING_DOWN, "", "shutdown in progress")
        for trade in self.trades():
            for order in self.orders(trade.trade_id):
                if order.leg is Leg.ENTRY and order.live:
                    self._cancel(order)
        self.step()
        pending = []
        for trade in self.trades():
            orders = self.orders(trade.trade_id)
            if any(o.live and o.leg is not Leg.STOP for o in orders):
                pending.append(f"{trade.trade_id}: entry or exit still working")
            if self._has_fence(Fence.UNPROTECTED, trade.trade_id):
                pending.append(f"{trade.trade_id}: position without a verified stop")
            if (trade.trading_window is not WindowKind.REGULAR
                    and trade.state is not TradeState.OPENING):
                # No broker stop protects it once the process ends: it is exited first.
                self.request_exit(trade.trade_id, "shutdown")
                pending.append(f"{trade.trade_id}: {trade.trading_window} position has no "
                               "broker stop; exiting before the stop")
        return pending

    # --- startup ---------------------------------------------------------------------------

    def recover(self) -> None:
        """Call once at startup before anything else. Fences entries until reconciled."""
        self._open_at_start = {t.trade_id for t in self.trades()
                               if t.trading_window is not WindowKind.REGULAR}
        self._regular_seen = self._regular_last = (0.0, frozenset())  # a start saw none yet
        for t in self.trades():
            handed = self.store.journal(WINDOW_HANDED_OVER, t.trade_id)
            ended = self.store.journal(HANDED_WATCH_ENDED, t.trade_id)
            if (t.trading_window is WindowKind.REGULAR and handed
                    and handed[-1].body["from"] != WindowKind.REGULAR
                    and not (ended and ended[-1].seq > handed[-1].seq)):
                self._watched_until_stop.add(t.trade_id)
                self._open_at_start.add(t.trade_id)  # unwatched meanwhile: as an outage
                self._handed_since[t.trade_id] = datetime.fromisoformat(handed[-1].at_utc)
        self._trailing = {}
        self._trail_late = {}
        mono = self.monotonic()
        marks = ", ".join("?" * (len(TRAIL_SETTLED) + 1))
        for row in self.live_orders():
            if row.leg is not Leg.STOP:
                continue
            rows = self.store.query(
                f"SELECT seq, kind, body FROM journal WHERE key = ? AND kind IN ({marks}) "
                "ORDER BY seq DESC", (row.client_order_id, "replace-intent", *TRAIL_SETTLED))
            if rows and rows[0]["kind"] == "replace-intent":
                body = json.loads(rows[0]["body"])
                if body.get("by") == TRAIL_BY:  # its Detail decides now, within the limits
                    self._trailing[row.client_order_id] = (_dec(body["to"]), mono)
            for later in rows:  # newest first: the not-taken targets since the last confirm
                if later["kind"] == "replace-confirmed":
                    break
                if later["kind"] == "replace-not-taken":
                    self._trail_late.setdefault(row.client_order_id, set()).add(
                        _dec(json.loads(later["body"])["to"]))
        self._set_fence(Fence.STARTUP_RECONCILE, "", "startup reconciliation pending")
        self._clear_fence(Fence.SHUTTING_DOWN)
        # A CLEARED_BY_CLOSE fence whose trade was closed by a version that did not clear it
        # then: its trade's close already proved the broker holds none of it.
        with self.store.transaction():
            for fence in CLEARED_BY_CLOSE:
                for row in self.store.query(
                        "SELECT t.trade_id FROM fences f JOIN trades t "
                        "ON f.name = ? || ':' || t.trade_id WHERE t.state = ?",
                        (str(fence), TradeState.CLOSED)):
                    self._unfence_row(fence, row["trade_id"])
        # Only rows a crash can leave half done: never attempted, attempted without an answer,
        # or a cancel requested without one (not the closed history, backlog T17). An order the
        # operator resolved (`resolve_order`) is settled: recovering it would set a fence no read
        # could ever clear.
        pending = self.store.query(
            "SELECT * FROM orders WHERE (send_state IN (?, ?) OR cancel_state = 'requested') "
            "AND operator_resolved_at IS NULL ORDER BY rowid",
            (SendState.INTENT, SendState.ATTEMPTED))
        for row in map(order_from_row, pending):
            if row.send_state is SendState.INTENT:
                # The attempt was never written, so the broker was never called.
                with self.store.transaction():
                    self._set_send_state(row.client_order_id, SendState.ABSENT,
                                         {"recovered": "never attempted"})
            elif row.send_state is SendState.ATTEMPTED:
                with self.store.transaction():
                    self._set_send_state(row.client_order_id, SendState.UNKNOWN,
                                         {"recovered": "crashed during send"})
                    self._fence_row(Fence.UNKNOWN_ORDER, row.client_order_id,
                                    "crashed during send")
            if row.cancel_state == "requested":
                with self.store.transaction():
                    self.store.execute("UPDATE orders SET cancel_state = 'unknown' "
                                       "WHERE client_order_id = ?", (row.client_order_id,))
                    self.store.append("cancel-unknown", {"recovered": "crashed during cancel"},
                                      key=row.client_order_id, run_id=self.run_id)
                    self._fence_row(Fence.CANCEL_UNKNOWN, row.client_order_id,
                                    "crashed during cancel")
        self.reconcile()

    def _mark_unlisted(self, listed: set[str]) -> None:
        """An order of ours last seen working, with no cancel of ours, that open orders do
        not list may have ended while nobody was reading (a stop cancelled or changed at the
        broker during a restart, say): it proves nothing until its own Detail read agrees
        (`order-conflict`; `_read_first` puts that read first). At startup and at every
        reconcile, for every such order, so no entry is admitted on a stop that is gone."""
        working = self.store.query(
            "SELECT * FROM orders WHERE send_state = ? AND broker_state IN (?, ?) "
            "AND operator_resolved_at IS NULL", (SendState.ACKNOWLEDGED, *_WORKING))
        for row in map(order_from_row, working):
            if (not row.cancelling and row.client_order_id not in listed
                    and not self._conflicted(row)):
                self._set_fence(Fence.ORDER_CONFLICT, row.client_order_id, UNLISTED_CAUSE)

    def reconcile(self) -> bool:
        """Compare broker open orders with our records, then step. Returns False if a read
        failed. The startup fence clears on the first success, whenever that is."""
        self.broker_view = None
        try:
            open_orders = self.broker.open_orders()
        except BrokerError as exc:
            # Its own keyed fence: a positions read that works (step) must not clear it, or
            # entries would go out between reconciles while foreign orders cannot be seen.
            self._set_fence(Fence.BROKER_READ, OPEN_ORDERS_READ,
                            f"open orders read failed: {type(exc).__name__}")
            self.step()  # fills are still observed and protection maintained
            return False
        self._clear_fence(Fence.BROKER_READ, OPEN_ORDERS_READ)
        rows = self.orders_by_id(o.client_order_id for o in open_orders if o.client_order_id)
        broker_ids = set()
        for order in open_orders:
            cid = order.client_order_id
            broker_ids.add(cid)
            row = rows.get(cid)
            if row is None:
                self._set_fence(Fence.FOREIGN_ORDER, cid, "open order not in our records")
            elif row.operator_resolved_at is not None:
                # Resolved by the operator (`resolve_order`), whatever its send state: it is
                # ours again, and the operator is called back.
                self._resurrect(row, order, "resolved by the operator but working at the broker")
            elif row.send_state is SendState.UNKNOWN:
                with self.store.transaction():
                    self._apply_detail(row, order, resurrected=False)
                self._clear_fence(Fence.UNKNOWN_ORDER, cid)
            elif not row.live:
                # Ours, working at the broker, but we had given up on it.
                self._resurrect(row, order, "working at the broker but not live in records")
            elif row.send_state is SendState.ACKNOWLEDGED:
                # Listed as sent, or changed at the broker (`_read_conflict`); Detail records
                # its state and fills. Its own fence: an agreeing row never clears what Detail
                # found, nor Detail what the list shows.
                with self.store.transaction():
                    self._note_conflict(row, order, self._read_conflict(row, order),
                                        listed=True)
        for name in self.fences():
            fence, _, cid = name.partition(":")
            if fence == Fence.FOREIGN_ORDER and cid not in broker_ids:
                self._clear_fence(Fence.FOREIGN_ORDER, cid)
        self._mark_unlisted(broker_ids)
        self._settle_fences(open_orders)  # before the step: a trade closed now waits for new reads
        self.step()
        if self._has_fence(Fence.BROKER_READ) or self._positions is None:
            return False
        self.broker_view = BrokerView(tuple(self._positions), tuple(open_orders))
        self._clear_fence(Fence.STARTUP_RECONCILE)
        return True

    def _settle_fences(self, open_orders: Sequence[OrderDetail]) -> None:
        """Clear the operator fences whose cause is gone at the broker, so entries resume without
        a command. `open_orders` is this reconcile's read. A fence is settled when:

        - `cancel-failed`: its order ended;
        - `stop-rejected`, `exit-refused`, `unprotected-timeout`, `resurrected`,
          `replace-unresolved`: its trade is closed (every order of it ended, none of its shares
          held) and no working SELL in its symbol is unknown to us (a stop a replace may have
          left behind would sell shares nobody holds);
        - `watchdog-started`: no entry works and no other fence is set, those of manual trades
          aside: every position is protected and every order explained.

        It clears on the second reconcile in a row that finds it settled: Webull may list an
        order one read late."""
        ours = self.orders_by_id(o.client_order_id for o in open_orders if o.client_order_id)
        unknown_sells = {o.symbol for o in open_orders
                         if o.side is Side.SELL and o.client_order_id not in ours}
        names = self.fences()
        settled = {name for name in names if self._settled(name, names, unknown_sells)}
        for name in sorted(settled & self._settled_before):
            fence, _, key = name.partition(":")
            with self.store.transaction():
                self._unfence_row(Fence(fence), key)
        self._settled_before = settled

    def _settled(self, name: str, names: Collection[str], unknown_sells: set[str]) -> bool:
        base, _, key = name.partition(":")
        if base == Fence.WATCHDOG_STARTED:
            return (not any(n.partition(":")[0] not in (Fence.WATCHDOG_STARTED,
                                                        Fence.FOREIGN_POSITION,
                                                        Fence.FOREIGN_ORDER) for n in names)
                    and not any(o.leg is Leg.ENTRY for o in self.live_orders()))
        if base in _SETTLED_BY_ORDER:
            row = self.orders_by_id([key]).get(key)
            if row is None:
                return False
            if base == Fence.CANCEL_FAILED:
                return not row.live
            key = row.trade_id
        elif base not in _SETTLED_BY_TRADE:
            return False
        rows = self.store.query("SELECT state, symbol FROM trades WHERE trade_id = ?", (key,))
        return (bool(rows) and rows[0]["state"] == TradeState.CLOSED
                and rows[0]["symbol"] not in unknown_sells)
