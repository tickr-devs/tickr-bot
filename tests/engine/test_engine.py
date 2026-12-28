from __future__ import annotations

from collections import Counter
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr import config
from tickr.broker.base import OutcomeUnknown, RateLimited
from tickr.broker.fake import FakeBroker
from tickr.config import GateResult
from tickr.engine.core import Engine, EntryRefused, Fence, Leg, SendState, TradeState
from tickr.store import Store
from tickr.types import OrderRequest, OrderState, OrderType, Position, Side, TimeInForce
from tickr.types import TradingSession as Session

ROOT = Path(__file__).resolve().parents[2]
CFG = config.load(ROOT / "config" / "bot.toml")
OPEN = GateResult(True, "test")
POLL = float(CFG.orders.detail_poll_seconds)


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def store(tmp_path):
    s = Store.open(tmp_path / "db.sqlite3", busy_timeout_seconds=0)
    yield s
    s.close()


def make(store, broker, gate=OPEN) -> Engine:
    run = store.start_run(environment="test", config_digest="d", strategy="s",
                          strategy_version="1", code_version="x")
    return Engine(store, broker, CFG, run, lambda: gate, clock=Clock())


def run(engine: Engine, steps: int = 1) -> None:
    """Advance the clock one poll interval per step, like the loop does."""
    for _ in range(steps):
        engine.clock.now += POLL
        engine.step()


def enter(engine, qty="2") -> str:
    return engine.open_trade("ABC", D(qty), D("10.00"), D("9.80"), D("1"))


def legs(engine, trade_id, leg):
    return [o for o in engine.orders(trade_id) if o.leg is leg]


def working_stops(broker) -> D:
    return sum((o.quantity - o.filled_quantity for o in broker.open_orders()
                if o.order_type == OrderType.STOP_LOSS), D(0))


def has(engine, fence: Fence) -> bool:
    return any(n.split(":", 1)[0] == fence for n in engine.fences())


def assert_single_sends(broker):
    counts = Counter(r.client_order_id for r in broker.sent)
    assert all(n == 1 for n in counts.values()), counts


def opened(store, qty="2"):
    """A trade with `qty` filled and its stop verified working."""
    b = FakeBroker()
    e = make(store, b)
    t = enter(e, qty)
    b.fill(legs(e, t, Leg.ENTRY)[0].client_order_id, D(qty), D(10))
    run(e, 3)
    assert working_stops(b) == D(qty) and not has(e, Fence.UNPROTECTED)
    return b, e, t


def test_happy_path(store):
    b, e, t = opened(store)
    (stop,) = legs(e, t, Leg.STOP)
    assert stop.order_type is OrderType.STOP_LOSS and stop.stop_price == D("9.80")
    assert e.trade(t).state is TradeState.OPEN
    e.request_exit(t, "operator-flatten")
    run(e, 3)
    (exit_,) = legs(e, t, Leg.EXIT)
    assert exit_.quantity == D(2) and exit_.order_type is OrderType.MARKET
    assert legs(e, t, Leg.STOP)[0].broker_state is OrderState.CANCELLED
    b.fill(exit_.client_order_id, D(2), D("10.10"))
    run(e, 2)
    assert e.trade(t).state is TradeState.CLOSED
    assert e.fences() == {}
    assert b.positions() == []
    assert_single_sends(b)
    kinds = [r.kind for r in store.journal()]
    assert kinds.index("order-intent") < kinds.index("order-attempted")
    assert kinds.index("order-attempted") < kinds.index("order-acknowledged")


def test_partial_fills_are_each_protected(store):
    b = FakeBroker()
    e = make(store, b)
    t = enter(e, "3")
    cid = legs(e, t, Leg.ENTRY)[0].client_order_id
    b.fill(cid, D(1), D(10))
    run(e, 2)
    assert [s.quantity for s in legs(e, t, Leg.STOP)] == [D(1)]
    b.fill(cid, D(2), D(10))
    run(e, 4)
    assert [s.quantity for s in legs(e, t, Leg.STOP)] == [D(1), D(2)]
    run(e, 2)
    assert not has(e, Fence.UNPROTECTED)
    assert working_stops(b) == D(3)


def test_stop_fill_closes_trade(store):
    b, e, t = opened(store, "1")
    b.fill(legs(e, t, Leg.STOP)[0].client_order_id, D(1), D("9.79"))
    run(e, 2)
    assert e.trade(t).state is TradeState.CLOSED
    assert store.query("SELECT close_cause FROM trades")[0][0] == "stopped-out"


def test_stop_refused_retries_with_spacing_then_exit(store):
    b = FakeBroker()
    e = make(store, b)
    t = enter(e, "1")
    b.fill(legs(e, t, Leg.ENTRY)[0].client_order_id, D(1), D(10))
    attempts = CFG.orders.stop_retry_attempts + 1
    b.script(*["refuse"] * attempts)
    e.clock.now += POLL
    e.step()
    assert len(legs(e, t, Leg.STOP)) == 1
    e.step()  # same instant: spacing holds the retry back
    assert len(legs(e, t, Leg.STOP)) == 1
    run(e, 3 * attempts)
    assert len(legs(e, t, Leg.STOP)) == attempts
    assert has(e, Fence.STOP_REJECTED)
    (exit_,) = legs(e, t, Leg.EXIT)
    b.fill(exit_.client_order_id, D(1), D(10))
    run(e, 2)
    assert e.trade(t).state is TradeState.CLOSED
    with pytest.raises(EntryRefused, match="stop-rejected"):
        enter(e)
    for name in list(e.fences()):
        assert e.clear_operator_fence(name)
    enter(e)


def test_unknown_outcome_resolved_by_detail_never_resent(store):
    b = FakeBroker()
    b.script("unknown")  # reached the broker, reply lost
    e = make(store, b)
    t = enter(e)
    assert legs(e, t, Leg.ENTRY)[0].send_state is SendState.UNKNOWN
    assert has(e, Fence.UNKNOWN_ORDER)
    run(e)
    assert legs(e, t, Leg.ENTRY)[0].send_state is SendState.ACKNOWLEDGED
    assert e.fences() == {}
    assert_single_sends(b)


def test_unknown_outcome_absent_after_reads(store):
    b = FakeBroker()
    b.script("unknown-lost")
    e = make(store, b)
    t = enter(e)
    run(e, CFG.orders.unknown_absent_reads)
    assert legs(e, t, Leg.ENTRY)[0].send_state is SendState.ABSENT
    run(e)
    assert e.trade(t).state is TradeState.CLOSED
    assert e.fences() == {}
    assert len(b.sent) == 1


def test_refused_entry_closes_trade(store):
    b = FakeBroker()
    b.script("refuse")
    e = make(store, b)
    t = enter(e)
    run(e)
    assert e.trade(t).state is TradeState.CLOSED


class Crash(BaseException):
    pass


class CrashAfterSend(FakeBroker):
    """The request reaches the broker, then the process dies before recording the outcome."""

    def place(self, request):
        super().place(request)
        raise Crash()


def test_crash_during_send_recovers_without_resend(store):
    b = CrashAfterSend()
    e = make(store, b)
    with pytest.raises(Crash):
        enter(e)
    assert e.orders()[0].send_state is SendState.ATTEMPTED
    healthy = FakeBroker(orders=b.orders, holdings=b.holdings, sent=b.sent)
    restarted = Engine(store, healthy, CFG, "run2", lambda: OPEN, clock=Clock())
    restarted.recover()
    assert restarted.orders()[0].send_state is SendState.ACKNOWLEDGED
    assert restarted.fences() == {}
    assert len(healthy.sent) == 1
    healthy.fill(restarted.orders()[0].client_order_id, D(2), D(10))
    run(restarted, 2)
    assert legs(restarted, restarted.trades()[0].trade_id, Leg.STOP)


def test_intent_without_attempt_is_never_sent(store):
    b = FakeBroker()
    e = make(store, b)
    with store.transaction():
        store.execute(
            "INSERT INTO trades(trade_id, run_id, symbol, state, entry_quantity, "
            "entry_limit_price, stop_price, planned_loss_usd, opened_at) "
            "VALUES ('t9', 'r', 'ABC', 'opening', '1', '10', '9', '1', 'now')")
        e._write_intent("t9", Leg.ENTRY, "ABC", Side.BUY, OrderType.LIMIT, D(1),
                        limit_price=D(10))
    e.recover()
    assert e.orders()[0].send_state is SendState.ABSENT
    assert b.sent == []
    assert e.trade("t9").state is TradeState.CLOSED


def test_foreign_position_and_order_fence_entries_in_their_symbol(store):
    """Manual trades are ignored: fenced and alerted, never touched; they
    block only an entry in their own symbol."""
    b = FakeBroker()
    b.add_foreign_position("XYZ", D(5), D(3))
    b.place(OrderRequest("manual-1", "XYZ", Side.SELL, OrderType.LIMIT, D(5), TimeInForce.DAY,
                         Session.REGULAR, limit_price=D(4)))
    e = make(store, b)
    e.recover()
    names = set(e.fences())
    assert f"{Fence.FOREIGN_POSITION}:XYZ" in names
    assert f"{Fence.FOREIGN_ORDER}:manual-1" in names
    assert f"{Fence.STARTUP_RECONCILE}" not in names
    assert e.foreign_symbols() == {"XYZ"}
    with pytest.raises(EntryRefused, match="foreign"):
        e.open_trade("XYZ", D(1), D(10), D(9), D(1))
    e.broker_view = None  # a foreign order whose symbol is not known blocks every symbol
    with pytest.raises(EntryRefused, match="foreign"):
        enter(e)
    e.reconcile()
    enter(e)  # another symbol: allowed
    b.cancel("manual-1")
    del b.holdings["XYZ"]
    e.reconcile()
    assert not any(n.startswith("foreign") for n in e.fences())


def test_gate_closed_refuses_entry(store):
    e = make(store, FakeBroker(), gate=GateResult(False, "disabled"))
    with pytest.raises(EntryRefused, match="gate"):
        enter(e)


# --- review findings on #10: each test failed on the first version ----------------------------


def test_f1_positions_lag_after_stop_fill_sends_nothing(store):
    b, e, t = opened(store)
    b.fill(legs(e, t, Leg.STOP)[0].client_order_id, D(2), D("9.8"))
    b.holdings["ABC"] = Position("ABC", D(2), D(10))  # positions lag Detail
    run(e, 3)
    assert len(legs(e, t, Leg.STOP)) == 1
    assert legs(e, t, Leg.EXIT) == []
    assert has(e, Fence.QUANTITY_MISMATCH)
    del b.holdings["ABC"]  # positions catch up
    run(e)
    assert e.trade(t).state is TradeState.CLOSED
    assert_single_sends(b)


def test_f2_exit_with_foreign_shares_sells_exactly_the_detail_quantity(store):
    # More held than Detail explains -> close our own shares only.
    b, e, t = opened(store)
    b.add_foreign_position("ABC", D(1), D(10))  # manual buy of the same symbol
    run(e, 3)
    assert working_stops(b) == D(2)  # the stop stays on the Detail quantity
    assert has(e, Fence.QUANTITY_MISMATCH)
    e.request_exit(t, "x")
    run(e, 10)
    (close,) = legs(e, t, Leg.EXIT)
    assert close.quantity == D(2) and close.order_type is OrderType.MARKET
    b.fill(close.client_order_id, D(2), D(10))
    run(e, 3)
    assert b.holdings["ABC"].quantity == D(1)  # the foreign share is never touched
    assert [x.client_order_id for x in legs(e, t, Leg.EXIT)] == [close.client_order_id]
    assert e.expected_quantity(e.orders(t)) == 0
    assert has(e, Fence.QUANTITY_MISMATCH)  # entries stay blocked until explained
    assert_single_sends(b)


def test_f2_exit_with_fewer_shares_than_detail_sends_nothing(store):
    b, e, t = opened(store)
    b.holdings["ABC"] = Position("ABC", D(1), D(10))  # the broker holds less than Detail
    e.request_exit(t, "x")
    run(e, 10)
    assert e.trade(t).state is TradeState.EXITING
    assert working_stops(b) == D(2)  # the Detail quantity stays protected
    assert legs(e, t, Leg.EXIT) == []  # never sell shares that may not be there
    assert has(e, Fence.QUANTITY_MISMATCH)


def test_f2_extra_shares_with_an_entry_still_working_send_nothing(store):
    b = FakeBroker()
    e = make(store, b)
    t = enter(e, "4")
    entry = legs(e, t, Leg.ENTRY)[0].client_order_id
    b.fill(entry, D(2), D(10))  # partial fill
    run(e, 3)
    b.cancel = lambda cid: None if cid == entry else FakeBroker.cancel(b, cid)
    b.add_foreign_position("ABC", D(1), D(10))  # could be the entry's fill Detail lacks
    e.request_exit(t, "x")
    run(e, 60)
    assert has(e, Fence.CANCEL_FAILED)
    assert legs(e, t, Leg.EXIT) == []
    assert working_stops(b) == D(2)


def test_f2_entry_cancelled_before_stops_late_fill_is_protected(store):
    b = FakeBroker()
    e = make(store, b)
    t = enter(e, "3")
    entry = legs(e, t, Leg.ENTRY)[0].client_order_id
    b.fill(entry, D(1), D(10))
    run(e, 3)
    assert working_stops(b) == D(1)
    e.request_exit(t, "x")
    run(e)
    # the entry cancel is sent first; the stop must still be working
    assert legs(e, t, Leg.ENTRY)[0].cancel_state == "sent"
    assert legs(e, t, Leg.STOP)[0].cancel_state is None
    assert working_stops(b) == D(1)


def test_f2_late_entry_fill_during_teardown_gets_a_stop(store):
    class SlowCancel(FakeBroker):
        def cancel(self, client_order_id):
            pass  # accepted, takes effect later

    b = SlowCancel()
    e = make(store, b)
    t = enter(e, "3")
    entry = legs(e, t, Leg.ENTRY)[0].client_order_id
    b.fill(entry, D(1), D(10))
    run(e, 3)
    e.request_exit(t, "x")
    run(e)
    b.fill(entry, D(1), D(10))  # fills before the cancel takes effect
    run(e, 4)
    assert working_stops(b) == D(2)
    assert legs(e, t, Leg.EXIT) == []  # entry still live: no close yet


def test_f3_absent_requires_open_orders_and_late_fill_is_resurrected(store):
    b = FakeBroker()
    b.script("unknown")
    e = make(store, b)
    t = enter(e)
    cid = legs(e, t, Leg.ENTRY)[0].client_order_id
    hidden = b.orders.pop(cid)  # broker does not show it yet
    run(e, CFG.orders.unknown_absent_reads + 1)
    assert legs(e, t, Leg.ENTRY)[0].send_state is SendState.ABSENT
    assert e.trade(t).state is TradeState.CLOSED
    b.orders[cid] = hidden  # it appears, and fills
    b.fill(cid, D(2), D(10))
    run(e, 4)
    assert e.trade(t).state is TradeState.OPEN
    assert working_stops(b) == D(2)
    assert has(e, Fence.RESURRECTED)


def test_f3_absent_not_decided_while_order_is_in_open_orders(store):
    class DetailBlind(FakeBroker):
        def order_detail(self, client_order_id):
            from tickr.broker.base import OrderNotFound
            raise OrderNotFound(client_order_id)

    b = DetailBlind()
    b.script("unknown")
    e = make(store, b)
    t = enter(e)
    run(e, CFG.orders.unknown_absent_reads + 2)
    assert legs(e, t, Leg.ENTRY)[0].send_state is not SendState.ABSENT


def test_f3_reconcile_resurrects_own_order_we_gave_up_on(store):
    b = FakeBroker()
    b.script("unknown")
    e = make(store, b)
    t = enter(e)
    cid = legs(e, t, Leg.ENTRY)[0].client_order_id
    hidden = b.orders.pop(cid)
    run(e, CFG.orders.unknown_absent_reads + 1)
    assert e.trade(t).state is TradeState.CLOSED
    b.orders[cid] = hidden
    e.reconcile()
    assert legs(e, t, Leg.ENTRY)[0].send_state is SendState.ACKNOWLEDGED
    assert e.trade(t).state is not TradeState.CLOSED
    assert has(e, Fence.RESURRECTED)


def test_f4_cancel_retried_after_detail_shows_it_did_not_take(store):
    b, e, t = opened(store)
    calls = []

    def lost(cid):
        calls.append(cid)
        if len(calls) == 1:
            raise OutcomeUnknown("lost")
        FakeBroker.cancel(b, cid)

    b.cancel = lost
    e.request_exit(t, "x")
    run(e, 12)
    assert len(calls) == 2
    (exit_,) = legs(e, t, Leg.EXIT)
    b.fill(exit_.client_order_id, D(2), D(10))
    run(e, 2)
    assert e.trade(t).state is TradeState.CLOSED


def test_f4_cancel_attempts_are_bounded_then_operator_fence(store):
    b, e, t = opened(store)

    def never(cid):
        raise OutcomeUnknown("lost")

    b.cancel = never
    e.request_exit(t, "x")
    run(e, 40)
    stop = legs(e, t, Leg.STOP)[0]
    assert stop.cancel_attempts == CFG.orders.cancel_retry_attempts + 1
    assert has(e, Fence.CANCEL_FAILED)
    assert working_stops(b) == D(2)  # still protected


def test_f4_rate_limited_cancel_is_not_unknown(store):
    b, e, t = opened(store)
    calls = []

    def limited(cid):
        calls.append(cid)
        if len(calls) == 1:
            raise RateLimited("budget")
        FakeBroker.cancel(b, cid)

    b.cancel = limited
    e.request_exit(t, "x")
    run(e)
    assert legs(e, t, Leg.STOP)[0].cancel_state == "not-sent"
    assert not has(e, Fence.CANCEL_UNKNOWN)
    run(e, 4)
    assert legs(e, t, Leg.EXIT)


def test_f5_detail_reads_capped_and_budget_refusal_visible(store):
    b, e, t = opened(store)
    reads = []
    real = b.order_detail

    def counting(cid):
        reads.append(cid)
        return real(cid)

    b.order_detail = counting
    run(e, 5)
    assert len(reads) <= 5 * CFG.orders.detail_reads_per_step

    def limited(cid):
        raise RateLimited("budget")

    b.order_detail = limited
    run(e)
    assert has(e, Fence.DETAIL_BUDGET)
    b.order_detail = real
    run(e)
    assert not has(e, Fence.DETAIL_BUDGET)


def test_f6_startup_fence_clears_on_a_later_successful_reconcile(store):
    b = FakeBroker()
    e = make(store, b)
    real = b.open_orders

    def fail():
        raise RateLimited("x")

    b.open_orders = fail
    e.recover()
    assert has(e, Fence.STARTUP_RECONCILE)
    b.open_orders = real
    assert e.reconcile()
    assert e.fences() == {}


def test_f7_acknowledged_order_missing_is_fenced(store):
    b, e, t = opened(store)
    del b.orders[legs(e, t, Leg.STOP)[0].client_order_id]
    run(e, 2)
    assert has(e, Fence.ORDER_MISSING)


def test_f7_unprotected_too_long_exits(store):
    class StatusUnknown(FakeBroker):
        def order_detail(self, client_order_id):
            from dataclasses import replace
            detail = super().order_detail(client_order_id)
            if detail.order_type == OrderType.STOP_LOSS:
                return replace(detail, state=OrderState.UNKNOWN, raw_status="WEIRD")
            return detail

    b = StatusUnknown()
    e = make(store, b)
    t = enter(e, "1")
    b.fill(legs(e, t, Leg.ENTRY)[0].client_order_id, D(1), D(10))
    run(e, int(float(CFG.orders.max_unprotected_seconds) / POLL) + 3)
    assert has(e, Fence.UNPROTECTED_TIMEOUT)
    assert e.trade(t).exit_requested == "unprotected-too-long"


def test_exit_refused_restores_protection_and_blocks_repeat_requests(store):
    b, e, t = opened(store, "1")
    e.request_exit(t, "x")
    b.script("refuse")  # the closing order will be refused
    run(e, 3)
    assert has(e, Fence.EXIT_REFUSED)
    assert not e.request_exit(t, "again")
    run(e, 4)
    assert working_stops(b) == D(1)
    assert len(legs(e, t, Leg.EXIT)) == 1


def test_r1_a_stop_with_unreadable_detail_cannot_starve_the_entry(store):
    from tickr.broker.base import BrokerError

    class StuckStopDetail(FakeBroker):
        stuck: set = set()

        def order_detail(self, cid):
            if cid in self.stuck:
                raise BrokerError("DETAIL_NOT_VISIBLE")
            return super().order_detail(cid)

    b = StuckStopDetail()
    b.stuck = set()
    e = make(store, b)
    t = enter(e, "4")
    entry = legs(e, t, Leg.ENTRY)[0].client_order_id
    b.fill(entry, D(1), D(10))
    run(e)
    b.stuck.add(legs(e, t, Leg.STOP)[0].client_order_id)
    b.fill(entry, D(3), D(10))
    run(e, 8)
    assert legs(e, t, Leg.ENTRY)[0].filled_quantity == D(4)
    assert working_stops(b) == D(4)


class StuckStop(FakeBroker):
    """Detail for the stuck orders is never readable and a cancel never takes."""

    stuck: set = set()

    def order_detail(self, cid):
        from tickr.broker.base import BrokerError

        if cid in self.stuck:
            raise BrokerError("DETAIL_NOT_VISIBLE")
        return super().order_detail(cid)

    def cancel(self, cid):
        if cid in self.stuck:
            raise OutcomeUnknown("timeout")
        super().cancel(cid)


def test_teardown_sells_only_what_no_live_stop_covers(store):
    b = StuckStop()
    b.stuck = set()
    e = make(store, b)
    t = enter(e, "3")
    entry = legs(e, t, Leg.ENTRY)[0].client_order_id
    b.fill(entry, D(1), D(10))
    run(e, 2)
    b.fill(entry, D(2), D(10))
    run(e, 6)
    first, second = legs(e, t, Leg.STOP)
    assert (first.quantity, second.quantity) == (D(1), D(2))
    b.stuck.add(first.client_order_id)
    e.request_exit(t, "flatten")
    run(e, 8)
    (exit_order,) = legs(e, t, Leg.EXIT)
    assert exit_order.quantity == D(2)  # the shares whose stop was cancelled
    b.fill(exit_order.client_order_id, D(2), D(10))
    run(e, 6)
    assert len(legs(e, t, Leg.EXIT)) == 1  # nothing more to sell while the stuck stop lives
    assert b.holdings["ABC"].quantity == D(1)
    assert working_stops(b) == D(1)  # the stuck stop still protects the rest
    assert_single_sends(b)


def test_excess_stop_is_cancelled_never_below_the_held_quantity(store):
    b, e, t = opened(store, "2")
    with store.transaction():
        extra = e._write_intent(t, Leg.STOP, "ABC", Side.SELL, OrderType.STOP_LOSS, D(1),
                                stop_price=D("9.80"))
    e._send(extra)
    run(e, 4)
    assert e.order(extra).broker_state is OrderState.CANCELLED
    assert working_stops(b) == D(2)
    assert not has(e, Fence.OVER_PROTECTED)


def test_lost_fill_rechecks_share_the_detail_budget(store):
    b = FakeBroker()
    b.script("unknown")
    e = make(store, b)
    t = enter(e)
    cid = legs(e, t, Leg.ENTRY)[0].client_order_id
    hidden = b.orders.pop(cid)
    run(e, CFG.orders.unknown_absent_reads + 1)
    assert legs(e, t, Leg.ENTRY)[0].send_state is SendState.ABSENT
    b.add_foreign_position("ABC", D(2), D(10))  # unexplained position, order still hidden
    reads = []
    real = b.order_detail

    def counting(c):
        reads.append(c)
        return real(c)

    b.order_detail = counting
    for _ in range(5):
        before = len(reads)
        run(e)
        assert len(reads) - before <= CFG.orders.detail_reads_per_step
    assert reads  # it is still asked about
    b.orders[cid] = hidden
    b.fill(cid, D(2), D(10))
    b.holdings["ABC"] = Position("ABC", D(2), D(10))
    run(e, 4)
    assert has(e, Fence.RESURRECTED)


def _stop_refused_store(store, close: str, pass_seconds: float):
    """Entry fills, every stop is refused, passes `pass_seconds` apart; the close is scripted."""
    retries = CFG.orders.stop_retry_attempts
    b = FakeBroker()
    e = make(store, b)
    t = enter(e, "2")
    b.fill(legs(e, t, Leg.ENTRY)[0].client_order_id, D(2), D(10))
    b.script(*["refuse"] * (retries + 1), close)
    for _ in range(int(float(CFG.orders.max_unprotected_seconds) / pass_seconds) + retries + 4):
        e.clock.now += pass_seconds
        e.step()
    return b, e, t


@pytest.mark.parametrize("pass_seconds", [POLL, 11.0])
def test_unprotected_timeout_text_says_exiting_when_the_close_is_being_sent(store,
                                                                            pass_seconds):
    b, e, t = _stop_refused_store(store, "ack", pass_seconds)
    text = e.fences().get(f"{Fence.UNPROTECTED_TIMEOUT}:{t}")
    if pass_seconds > POLL:  # slow passes: the timeout comes in the pass that asks to exit
        assert text is not None
    if text is not None:
        assert "exiting" in text and "Webull app" not in text
    assert [o.order_type for o in b.sent].count(OrderType.MARKET) == 1


def test_unprotected_timeout_text_sends_the_operator_to_the_app_when_the_close_was_refused(
        store):
    b, e, t = _stop_refused_store(store, "refuse", POLL)
    assert "NO broker stop" in e.fences()[f"{Fence.EXIT_REFUSED}:{t}"]
    text = e.fences()[f"{Fence.UNPROTECTED_TIMEOUT}:{t}"]
    assert "closing order was refused" in text and "exiting" not in text


def test_rate_limited_cancels_do_not_use_up_the_cancel_attempts(store):
    b = FakeBroker()
    e = make(store, b)
    t = enter(e)
    limited = [0]

    def budget(cid):
        if limited[0] < CFG.orders.cancel_retry_attempts + 3:
            limited[0] += 1
            raise RateLimited("429")
        FakeBroker.cancel(b, cid)

    b.cancel = budget
    for _ in range(CFG.orders.cancel_retry_attempts + 3):
        e.cancel_entry(t, "test")
        run(e)
    assert not has(e, Fence.CANCEL_FAILED)
    assert legs(e, t, Leg.ENTRY)[0].cancel_attempts == 0  # none reached the broker
    e.cancel_entry(t, "test")  # the budget is back: the cancel goes out
    run(e, 2)
    assert e.trade(t).state is TradeState.CLOSED


def test_a_cancel_that_never_leaves_alerts_the_operator_then_clears(store):
    b = FakeBroker()
    e = make(store, b)
    t = enter(e)
    blocked = [True]

    def budget(cid):
        if blocked[0]:
            raise RateLimited("429")
        FakeBroker.cancel(b, cid)

    b.cancel = budget
    e.cancel_entry(t, "test")
    wait, start = float(CFG.orders.cancel_not_sent_alert_seconds), e.clock.now
    while e.clock.now - start < wait - POLL:  # the entry guard asks again every pass
        run(e)
        e.cancel_entry(t, "test")
        assert not has(e, Fence.CANCEL_NOT_SENT)  # a short burst stays quiet
    for _ in range(2):
        run(e)
        e.cancel_entry(t, "test")
    assert has(e, Fence.CANCEL_NOT_SENT)  # entries stop, the operator is told
    blocked[0] = False  # the budget is back: the cancel leaves and the fence clears
    e.cancel_entry(t, "test")
    assert not has(e, Fence.CANCEL_NOT_SENT)
    run(e, 2)
    assert not has(e, Fence.CANCEL_NOT_SENT)
    assert e.trade(t).state is TradeState.CLOSED


def test_an_entry_that_will_not_cancel_does_not_block_closing_its_filled_shares(store):
    b = FakeBroker()
    e = make(store, b)
    t = enter(e, "4")
    entry = legs(e, t, Leg.ENTRY)[0].client_order_id
    b.fill(entry, D(2), D(10))  # partial fill
    run(e, 3)
    # The broker takes the entry's cancels but the entry keeps working; stops cancel normally.
    b.cancel = lambda cid: None if cid == entry else FakeBroker.cancel(b, cid)
    e.request_exit(t, "session-flatten")
    run(e, 60)
    assert has(e, Fence.CANCEL_FAILED)
    (close,) = legs(e, t, Leg.EXIT)
    assert close.quantity == D(2) and close.order_type is OrderType.MARKET
    b.fill(close.client_order_id, D(2), D(10))
    run(e, 2)
    assert e.expected_quantity(e.orders(t)) == 0
    assert_single_sends(b)


def test_trade_opened_journal_carries_the_window_bottom(store):
    e = make(store, FakeBroker())
    t = e.open_trade("ABC", D(1), D("10.00"), D("9.80"), D("0.2"),
                     entry_low_price=D("9.95"))
    (row,) = store.journal("trade-opened", t)
    assert row.body["entry_low_price"] == "9.95"


def test_a_failed_open_orders_read_fences_until_a_reconcile_succeeds(store):
    b = FakeBroker()
    e = make(store, b)
    e.recover()
    real = b.open_orders

    def fail():
        raise RateLimited("x")

    b.open_orders = fail
    assert not e.reconcile()
    assert has(e, Fence.BROKER_READ)
    run(e, 3)  # the positions reads between reconciles work: they prove nothing about orders
    assert has(e, Fence.BROKER_READ)
    b.open_orders = real
    assert e.reconcile()
    assert e.fences() == {}


def test_a_failed_open_orders_read_does_not_skip_protection(store):
    b = FakeBroker()
    e = make(store, b)
    t = enter(e)
    b.fill(legs(e, t, Leg.ENTRY)[0].client_order_id, D(2), D(10))

    def fail():
        raise RateLimited("x")

    b.open_orders = fail
    for _ in range(3):
        e.clock.now += POLL
        assert not e.reconcile()
    assert [r.order_type for r in b.sent if r.order_type == OrderType.STOP_LOSS]
    assert legs(e, t, Leg.STOP)[0].quantity == D(2)


def blind(broker):
    """Make the positions read fail, as it would on a response the adapter cannot parse."""
    def fail():
        raise RateLimited("x")

    broker.positions = fail


def test_a_fill_is_protected_while_the_positions_read_fails(store):
    b = FakeBroker()
    e = make(store, b)
    t = enter(e)
    blind(b)
    b.fill(legs(e, t, Leg.ENTRY)[0].client_order_id, D(2), D(10))
    run(e, 3)
    assert has(e, Fence.BROKER_READ)
    assert working_stops(b) == D(2) and not has(e, Fence.UNPROTECTED)
    assert e.trade(t).state is TradeState.OPEN
    assert_single_sends(b)


def test_nothing_is_sold_or_closed_while_the_positions_read_fails(store):
    b, e, t = opened(store)
    blind(b)
    e.request_exit(t, "operator-flatten")
    run(e, 4)
    assert legs(e, t, Leg.EXIT) == []  # no closing order on a quantity nobody could read
    assert working_stops(b) == D(2)
    (stop,) = legs(e, t, Leg.STOP)
    b.fill(stop.client_order_id, D(2), D("9.80"))
    run(e, 3)
    assert e.trade(t).state is not TradeState.CLOSED  # Detail says flat; positions unread
    del b.positions
    run(e, 2)
    assert e.trade(t).state is TradeState.CLOSED
    assert_single_sends(b)


def test_an_unknown_send_is_not_declared_absent_while_the_positions_read_fails(store):
    b = FakeBroker()
    b.script("unknown-lost")
    e = make(store, b)
    t = enter(e)
    blind(b)
    run(e, CFG.orders.unknown_absent_reads + 2)
    assert legs(e, t, Leg.ENTRY)[0].send_state is SendState.UNKNOWN
    del b.positions
    run(e, 2)
    assert e.trade(t).state is TradeState.CLOSED
    assert len(b.sent) == 1


def _exit_with_unknown_outcome(store):
    """An open, protected trade whose closing order reached the broker with the reply lost."""
    b, e, t = opened(store)
    e.request_exit(t, "operator-flatten")
    b.script("unknown")
    while not legs(e, t, Leg.EXIT):
        run(e)
    (exit_,) = legs(e, t, Leg.EXIT)
    assert exit_.send_state is SendState.UNKNOWN
    return b, e, t, exit_.client_order_id


def test_a_sell_whose_shares_are_gone_is_not_declared_absent(store):
    b, e, t, cid = _exit_with_unknown_outcome(store)
    b.fill(cid, D(2), D("10.10"))  # it filled: the shares are gone
    hidden = b.orders.pop(cid)     # but Detail does not show the order yet
    stops_sent = sum(1 for r in b.sent if r.order_type == OrderType.STOP_LOSS)
    run(e, CFG.orders.unknown_absent_reads + 3)
    assert legs(e, t, Leg.EXIT)[0].send_state is SendState.UNKNOWN
    assert has(e, Fence.UNKNOWN_ORDER)
    # No stop for shares no longer held: its trigger would sell short.
    assert sum(1 for r in b.sent if r.order_type == OrderType.STOP_LOSS) == stops_sent
    b.orders[cid] = hidden
    run(e, 3)
    assert e.trade(t).state is TradeState.CLOSED
    assert_single_sends(b)


def test_a_sell_given_up_on_is_asked_about_again_when_the_shares_go(store):
    b, e, t, cid = _exit_with_unknown_outcome(store)
    hidden = b.orders.pop(cid)  # neither Detail nor the position shows it yet
    run(e, CFG.orders.unknown_absent_reads + 2)
    assert legs(e, t, Leg.EXIT)[0].send_state is SendState.ABSENT
    assert working_stops(b) == D(2)  # protection restored, as for a refused close
    b.orders[cid] = hidden
    b.fill(cid, D(2), D("10.10"))  # the close existed after all, and filled
    run(e, 5)
    assert has(e, Fence.RESURRECTED)
    assert legs(e, t, Leg.EXIT)[0].filled_quantity == D(2)
    assert working_stops(b) == D(0)  # the stop for shares no longer held is cancelled


def test_an_extended_trade_is_opened_only_with_its_reservation(store):
    # No broker stop exists outside RTH: the whole position is reserved, never the planned loss.
    from tickr.risk.timers import WindowKind

    b = FakeBroker()
    e = make(store, b)
    for window in (WindowKind.PRE, WindowKind.POST):
        with pytest.raises(EntryRefused, match=f"a {window} trade needs its reservation"):
            e.open_trade("ABC", D(1), D("10.00"), D("9.80"), D("0.2"), window=window)
    assert e.trades() == [] and b.open_orders() == []


def test_a_trade_keeps_its_window_and_reservation(store):
    e = make(store, FakeBroker())
    t = e.open_trade("ABC", D(1), D("10.00"), D("9.80"), D("0.2"), reserved_usd=D("10.00"))
    assert (e.trade(t).trading_window, e.trade(t).planned_loss_usd) == ("regular", D("0.2"))
    assert e.trade(t).reservation == D("10.00")
    assert replace(e.trade(t), reserved_usd=None).reservation == D("0.2")


def sells(broker, symbol: str) -> D:
    """What every working SELL order in `symbol` could still sell, stops and closes together."""
    return sum((o.quantity - o.filled_quantity for o in broker.open_orders()
                if o.symbol == symbol and o.side is Side.SELL), D(0))


def held(broker, symbol: str) -> D:
    return next((p.quantity for p in broker.positions() if p.symbol == symbol), D(0))


def two_pieces(store):
    """100 shares of ABC filled as 40 and 60, each piece under its own verified stop."""
    b = FakeBroker()
    e = make(store, b)
    t = enter(e, "100")
    entry = legs(e, t, Leg.ENTRY)[0].client_order_id
    b.fill(entry, D(40), D(10))
    run(e, 3)
    b.fill(entry, D(60), D(10))
    run(e, 4)
    assert [s.quantity for s in legs(e, t, Leg.STOP)] == [D(40), D(60)]
    assert working_stops(b) == D(100)
    return b, e, t


def flatten_with_a_late_fill(store, others: int):
    """ABC holds 40 of 98 under a stop, with its entry still working, beside `others` protected
    trades; all are asked to exit and ABC's other 58 fill while its entry is being cancelled."""
    b = FakeBroker()
    e = make(store, b)
    t = enter(e, "98")
    entry = legs(e, t, Leg.ENTRY)[0].client_order_id
    b.fill(entry, D(40), D(10))
    run(e, 3)
    trades = [t]
    for i in range(others):
        other = e.open_trade(f"OTH{i}", D(10), D("10.00"), D("9.80"), D("1"))
        b.fill(legs(e, other, Leg.ENTRY)[0].client_order_id, D(10), D(10))
        run(e, 3)
        trades.append(other)
    cancel = b.cancel

    def filled_first(cid: str) -> None:
        if cid == entry:
            b.fill(cid, D(58), D(10))
        else:
            cancel(cid)

    b.cancel = filled_first
    for trade in trades:
        e.request_exit(trade, "operator-flatten")
    return b, e, t


@pytest.mark.parametrize("others", [1, 2])
def test_a_close_sent_while_another_trades_cancel_waits_gets_no_stop_for_its_shares(
        store, others):
    b, e, t = flatten_with_a_late_fill(store, others)
    for _ in range(20):
        run(e)
        assert sells(b, "ABC") <= held(b, "ABC")
        for o in b.open_orders():
            if o.order_type is OrderType.MARKET:
                b.fill(o.client_order_id, o.quantity, D(10))
    assert sum((x.quantity for x in legs(e, t, Leg.EXIT)), D(0)) == D(98)
    assert e.trade(t).state is TradeState.CLOSED and b.positions() == []
    assert_single_sends(b)


def test_a_close_refused_while_another_trades_cancel_waits_is_protected_again_at_once(store):
    b, e, t = flatten_with_a_late_fill(store, 1)
    place = b.place

    def refuse_the_close(request: OrderRequest):
        if request.symbol == "ABC" and request.order_type is OrderType.MARKET:
            b.script("refuse")
        return place(request)

    b.place = refuse_the_close
    while not legs(e, t, Leg.EXIT):
        run(e)
        assert sells(b, "ABC") <= held(b, "ABC")
    assert legs(e, t, Leg.EXIT)[0].send_state is SendState.REFUSED
    assert sells(b, "ABC") == held(b, "ABC") == D(98)


def test_a_refused_piece_of_a_close_never_puts_a_stop_on_what_another_piece_sells(store):
    b, e, t = two_pieces(store)
    e.request_exit(t, "operator-flatten")
    while not legs(e, t, Leg.EXIT):
        run(e)
    b.script("refuse")
    while len(legs(e, t, Leg.EXIT)) < 2:
        run(e)
    first, second = legs(e, t, Leg.EXIT)
    assert first.live and second.send_state is SendState.REFUSED
    for _ in range(5):
        run(e)
        assert sells(b, "ABC") <= held(b, "ABC")
    assert working_stops(b) == second.quantity  # only what no close sells is stopped again
    b.fill(first.client_order_id, first.quantity, D(10))
    run(e, 3)
    assert working_stops(b) == held(b, "ABC") == second.quantity


def test_an_entry_cancelled_again_never_puts_a_stop_on_what_a_close_sells(store):
    """The entry outlives every cancel, its filled shares are being sold, and the operator
    clears the cancel-failed fence: the entry is cancelled again beside the working close."""
    b = FakeBroker()
    e = make(store, b)
    t = enter(e, "3")
    entry = legs(e, t, Leg.ENTRY)[0].client_order_id
    b.fill(entry, D(2), D(10))
    run(e, 3)
    cancel = b.cancel
    b.cancel = lambda cid: None if cid == entry else cancel(cid)  # taken, never effective
    e.request_exit(t, "operator-flatten")
    for _ in range(60):
        if legs(e, t, Leg.EXIT):
            break
        run(e)
    assert legs(e, t, Leg.EXIT) and has(e, Fence.CANCEL_FAILED)
    e._clear_fence(Fence.CANCEL_FAILED, entry)
    for _ in range(3):
        run(e)
        assert sells(b, "ABC") <= held(b, "ABC")
