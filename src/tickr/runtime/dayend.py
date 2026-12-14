"""End of the trading day (spec 1, 9 and 11): did the day end flat, by the broker's word?

After the session's flatten time plus `[session] flatten_grace_seconds`, the latest reconcile
reads (positions and open orders, taken after the flatten time) must show nothing of ours left.
Our records alone never prove a flat day.

- `own_left` lists what of ours the broker still holds or works: positions in the symbol of
  an open trade, and open orders with our client order ids. Foreign exposure is not listed
  (it has its own fences and alert).
- `day_end_record` is the once-per-day journal row, written at the first check with known
  reads; only a day that ends (service stop or a new day) without any is recorded unknown.
  `agree` is true only when the reads are known AND the broker's positions in our open
  trades' symbols equal what those trades expect (Detail fills, symbol by symbol) AND its open
  orders that are ours are exactly our live orders; an order of ours whose state we do not
  know means "not agree". A manual position or order (foreign, the owner's) is left out.
  `day_clean`: none of ours left, `agree`, and no trade open; `broker_flat` is recorded as a
  fact only. `day_clean` is null when the reads are unknown, never a guess.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from tickr.api.history import close_window
from tickr.calendar import NEW_YORK, CalendarRefused, SessionCalendar
from tickr.engine.core import BrokerView, Engine
from tickr.runtime.alerts import AlertKind

if TYPE_CHECKING:
    from tickr.runtime.watch import Watch

DAY_END = "day-end"
ZERO = Decimal(0)


def own_left(engine: Engine, view: BrokerView) -> tuple[list[str], list[str]]:
    """Our positions and our open orders the broker still shows, in plain words."""
    open_symbols = {t.symbol for t in engine.trades()}
    ours = engine.orders_by_id(o.client_order_id for o in view.open_orders
                               if o.client_order_id)
    positions = [f"position {p.symbol} {p.quantity}" for p in view.positions
                 if p.quantity != 0 and p.symbol in open_symbols]
    orders = [f"order {o.client_order_id} {o.symbol}" for o in view.open_orders
              if o.client_order_id in ours]
    return positions, orders


def records_agree(engine: Engine, view: BrokerView) -> bool:
    """The broker's positions in our open trades' symbols equal what those trades expect, and
    its open orders that are ours are exactly our live orders. Manual trades are the owner's
    and left out (docs/decisions.md): a position in a symbol no open trade holds and an open
    order not in our records (their own fences, foreign-position and foreign-order, still
    guard entries). Also used by the account file (account.py)."""
    expected: dict[str, Decimal] = {}
    symbols: set[str] = set()
    for trade in engine.trades():
        symbols.add(trade.symbol)
        quantity = engine.expected_quantity(engine.orders(trade.trade_id))
        if quantity != 0:
            expected[trade.symbol] = expected.get(trade.symbol, ZERO) + quantity
    held = {p.symbol: p.quantity for p in view.positions if p.quantity != 0 and p.symbol in symbols}
    ours = engine.orders_by_id(o.client_order_id for o in view.open_orders if o.client_order_id)
    listed = {o.client_order_id for o in view.open_orders if o.client_order_id in ours}
    live = {o.client_order_id for o in engine.live_orders()}
    return held == expected and listed == live


def day_end_record(engine: Engine, view: BrokerView | None, now: datetime) -> dict[str, Any]:
    day = now.astimezone(NEW_YORK).date()
    opened = [r for r in engine.store.query(
                  "SELECT opened_at, closed_at FROM trades WHERE opened_at >= ? AND opened_at < ?",
                  close_window(day))
              if datetime.fromisoformat(r["opened_at"]).astimezone(NEW_YORK).date() == day]
    open_trades = len(engine.trades())
    record: dict[str, Any] = {
        "day": day.isoformat(), "broker_read": view is not None,
        "broker_flat": None, "own_positions": None, "own_open_orders": None,
        "trades_today": len(opened),
        "trades_closed": sum(1 for r in opened if r["closed_at"] is not None),
        "open_trades": open_trades, "agree": False, "day_clean": None}
    if view is None:
        return record
    positions, orders = own_left(engine, view)
    broker_flat = not any(p.quantity != 0 for p in view.positions) and not view.open_orders
    agree = records_agree(engine, view)
    record.update(
        broker_flat=broker_flat,
        own_positions=len(positions), own_open_orders=len(orders),
        agree=agree, day_clean=not positions and not orders and agree and open_trades == 0)
    return record


class DayEnd:
    """Called once per loop pass with the day's flatten time, once that time has passed and the
    reads from before it were dropped (`Service.flatten_due`)."""

    def __init__(self, engine: Engine, calendar: SessionCalendar | None,
                 watch: Watch | None) -> None:
        self.engine = engine
        self.calendar = calendar
        self.watch = watch
        self._recorded: date | None = None
        # Past flatten + grace with no known broker view yet: when that was first seen.
        self._unknown_since: datetime | None = None
        self._alerted: tuple[str, datetime] | None = None  # last not-flat text and when

    def check(self, flatten_at: datetime, now: datetime) -> None:
        config = self.engine.config
        if now < flatten_at + timedelta(seconds=float(config.session.flatten_grace_seconds)):
            return
        if (self._unknown_since is not None
                and self._unknown_since.astimezone(NEW_YORK).date()
                != now.astimezone(NEW_YORK).date()):
            self.finish()  # a new day began before the last one had a known view
        view = self.engine.broker_view
        if view is None:
            # Unknown, never "flat": failing reads have their own alert. The day's row waits
            # for a known view; `finish` records it as unknown if none comes.
            if self._unknown_since is None:
                self._unknown_since = now
            return
        self._unknown_since = None
        self._record(view, now)
        positions, orders = own_left(self.engine, view)
        if not positions and not orders:
            self._alerted = None
            return
        text = ("not flat after the flatten time: " + "; ".join(positions + orders)
                + f". Check the {self.engine.broker_name} app: a DAY stop ends at the regular "
                f"close and {self.engine.broker_name} holds none after it")
        window = timedelta(seconds=float(config.alerts.dedupe_window_seconds))
        if (self._alerted is not None and self._alerted[0] == text
                and now - self._alerted[1] < window):
            return  # same condition: shown again once the dedupe window has passed
        self._alerted = (text, now)
        if self.watch is not None:
            self.watch.alert(AlertKind.NOT_FLAT_AFTER_FLATTEN, text)

    def finish(self) -> None:
        """The day ends (the service stops, or a new day begins) without a known broker view
        after flatten + grace: record the day as unknown, `day_clean` null."""
        if self._unknown_since is not None:
            self._record(None, self._unknown_since)
            self._unknown_since = None

    def _record(self, view: BrokerView | None, now: datetime) -> None:
        """One day-end row per trading day (survives restarts: the journal is the memory)."""
        day = now.astimezone(NEW_YORK).date()
        if self._recorded == day:
            return
        self._recorded = day
        if self.calendar is None:
            return  # no known trading day, no day record
        try:
            self.calendar.day_at(now)
        except CalendarRefused:
            return
        store = self.engine.store
        if store.journal(DAY_END, day.isoformat()):
            return
        with store.transaction():
            store.append(DAY_END, day_end_record(self.engine, view, now), key=day.isoformat(),
                         run_id=self.engine.run_id)
