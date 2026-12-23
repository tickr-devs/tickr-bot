"""Operator fences that clear themselves once the broker's reads show nothing is left of their
cause (`Engine._settle_fences`): entries resume without a command."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D

import pytest

from tickr.broker.fake import FakeBroker
from tickr.engine.core import OPERATOR_FENCES, EntryRefused, Fence, Leg, TradeState
from tickr.store import Store
from tickr.types import OrderState, OrderType, Side

from .test_engine import CFG, enter, has, legs, make, opened, run

BY_TRADE = [Fence.STOP_REJECTED, Fence.EXIT_REFUSED, Fence.UNPROTECTED_TIMEOUT]
BY_ORDER = [Fence.RESURRECTED, Fence.REPLACE_UNRESOLVED]


@pytest.fixture
def store(tmp_path):
    s = Store.open(tmp_path / "db.sqlite3", busy_timeout_seconds=0)
    yield s
    s.close()


def stopped_out(store):
    """A trade its own stop closed, and the stop's id."""
    b, e, t = opened(store, "1")
    stop = legs(e, t, Leg.STOP)[0].client_order_id
    b.fill(stop, D(1), D("9.79"))
    run(e, 2)
    assert e.trade(t).state is TradeState.CLOSED
    return b, e, t, stop


@pytest.mark.parametrize("fence", BY_TRADE + BY_ORDER)
def test_a_closed_trades_fence_clears_on_the_second_clean_reconcile(store, fence):
    _, e, t, stop = stopped_out(store)
    e._set_fence(fence, t if fence in BY_TRADE else stop, "x")
    assert e.reconcile()
    assert has(e, fence)
    assert e.reconcile()
    assert e.fences() == {}
    enter(e)


@pytest.mark.parametrize("fence", BY_TRADE + BY_ORDER)
def test_an_open_trades_fence_stays(store, fence):
    _, e, t = opened(store, "1")
    e._set_fence(fence, t if fence in BY_TRADE else legs(e, t, Leg.STOP)[0].client_order_id, "x")
    for _ in range(4):
        e.reconcile()
    assert has(e, fence)


def test_an_unknown_sell_in_the_symbol_keeps_the_fence(store):
    """A stop an unresolved replace left at Webull would sell shares nobody holds."""
    b, e, _, stop = stopped_out(store)
    e._set_fence(Fence.REPLACE_UNRESOLVED, stop, "x")
    shown = b.open_orders
    left = replace(b.order_detail(stop), client_order_id="left-behind")
    assert left.side is Side.SELL and left.order_type is OrderType.STOP_LOSS
    b.open_orders = lambda: [*shown(), left]
    for _ in range(3):
        e.reconcile()
    assert has(e, Fence.REPLACE_UNRESOLVED)
    b.open_orders = shown
    e.reconcile()
    assert has(e, Fence.REPLACE_UNRESOLVED)  # one clean read is not enough
    e.reconcile()
    assert not has(e, Fence.REPLACE_UNRESOLVED)


def test_a_failed_read_settles_nothing(store):
    from tickr.broker.base import BrokerError

    b, e, t, _ = stopped_out(store)
    e._set_fence(Fence.STOP_REJECTED, t, "x")

    def down():
        raise BrokerError("down")

    b.open_orders = down
    for _ in range(3):
        assert not e.reconcile()
    assert has(e, Fence.STOP_REJECTED)


def test_a_refused_stop_blocks_until_the_sold_trade_is_settled(store):
    b = FakeBroker()
    e = make(store, b)
    t = enter(e, "1")
    b.fill(legs(e, t, Leg.ENTRY)[0].client_order_id, D(1), D(10))
    attempts = CFG.orders.stop_retry_attempts + 1
    b.script(*["refuse"] * attempts)
    run(e, 4 * attempts)
    assert has(e, Fence.STOP_REJECTED)
    e.reconcile()
    e.reconcile()
    assert has(e, Fence.STOP_REJECTED)  # the shares are still held
    b.fill(legs(e, t, Leg.EXIT)[0].client_order_id, D(1), D(10))
    run(e, 2)
    e.reconcile()
    e.reconcile()
    assert e.fences() == {}


def test_cancel_failed_clears_once_its_order_ended(store):
    b, e, t = opened(store, "1")
    stop = legs(e, t, Leg.STOP)[0].client_order_id
    entry = legs(e, t, Leg.ENTRY)[0].client_order_id
    e._set_fence(Fence.CANCEL_FAILED, stop, "x")  # still working
    e._set_fence(Fence.CANCEL_FAILED, entry, "x")  # filled
    e.reconcile()
    e.reconcile()
    assert list(e.fences()) == [f"{Fence.CANCEL_FAILED}:{stop}"]


def test_watchdog_started_clears_with_every_position_protected(store):
    _, e, _ = opened(store, "1")
    e.watchdog_started_fence("x")
    e.reconcile()
    assert has(e, Fence.WATCHDOG_STARTED)
    e.reconcile()
    assert not has(e, Fence.WATCHDOG_STARTED)


def test_watchdog_started_stays_while_an_entry_works_or_another_fence_is_set(store):
    b = FakeBroker()
    e = make(store, b)
    t = enter(e, "1")
    e.watchdog_started_fence("x")
    for _ in range(3):
        e.reconcile()
    assert has(e, Fence.WATCHDOG_STARTED)
    b.fill(legs(e, t, Leg.ENTRY)[0].client_order_id, D(1), D(10))
    run(e, 3)
    e._set_fence(Fence.QUANTITY_MISMATCH, "other", "x")
    for _ in range(3):
        e.reconcile()
    assert has(e, Fence.WATCHDOG_STARTED)


def refused(b, e) -> None:
    """A trade whose stop the broker refuses, sold and settled."""
    t = enter(e, "1")
    b.fill(legs(e, t, Leg.ENTRY)[0].client_order_id, D(1), D(10))
    attempts = CFG.orders.stop_retry_attempts + 1
    b.script(*["refuse"] * attempts)
    run(e, 4 * attempts)
    b.fill(legs(e, t, Leg.EXIT)[0].client_order_id, D(1), D(10))
    run(e, 2)
    e.reconcile()
    e.reconcile()
    assert not has(e, Fence.STOP_REJECTED)


def test_refused_stops_in_a_row_block_entries_until_the_operator_allows_them(store):
    b = FakeBroker()
    e = make(store, b)
    limit = CFG.orders.stops_refused_trades_limit
    for _ in range(limit):
        assert e.fences() == {}
        refused(b, e)
    assert list(e.fences()) == [Fence.STOPS_REFUSED]
    assert f"{limit} trades in a row" in e.fences()[Fence.STOPS_REFUSED]
    again = make(store, b)  # a restart keeps it
    again.recover()
    for _ in range(3):
        again.reconcile()
    assert list(again.fences()) == [Fence.STOPS_REFUSED]
    with store.transaction():
        again.entry_stop_row(True, "pause")
        again.entry_stop_row(False, "resume")
    assert again.fences() == {}
    refused(b, again)  # the count starts again
    assert again.fences() == {}


def test_an_accepted_stop_ends_the_row_of_refusals(store):
    b = FakeBroker()
    e = make(store, b)
    for _ in range(CFG.orders.stops_refused_trades_limit - 1):
        refused(b, e)
    t = enter(e, "1")
    b.fill(legs(e, t, Leg.ENTRY)[0].client_order_id, D(1), D(10))
    run(e, 3)
    b.fill(legs(e, t, Leg.STOP)[0].client_order_id, D(1), D("9.79"))
    run(e, 2)
    refused(b, e)
    assert e.fences() == {}


def test_stops_never_shown_working_in_a_row_block_entries_too(store):
    """The stop is accepted for sending but Detail never shows it working: each such trade is
    bought and sold at once like one with a refused stop."""
    class NeverShown(FakeBroker):
        def _row(self, order):  # Detail and the open-orders list alike
            detail = super()._row(order)
            if detail.order_type is OrderType.STOP_LOSS and not detail.state.terminal:
                return replace(detail, state=OrderState.UNKNOWN, raw_status="WEIRD")
            return detail

    b = NeverShown()
    e = make(store, b)
    limit = CFG.orders.stops_refused_trades_limit
    for n in range(limit):
        assert not has(e, Fence.STOPS_REFUSED)
        t = enter(e, "1")
        b.fill(legs(e, t, Leg.ENTRY)[0].client_order_id, D(1), D(10))
        for _ in range(60):
            run(e, 1)
            for o in legs(e, t, Leg.EXIT):
                if b.orders[o.client_order_id].state is OrderState.ACCEPTED:
                    b.fill(o.client_order_id, D(1), D(10))
            if e.trade(t).state is TradeState.CLOSED:
                break
        assert e.trade(t).exit_requested == "unprotected-too-long"
        assert e.trade(t).state is TradeState.CLOSED
        assert e.reconcile() and e.reconcile()
        assert e._refused_trades() == n + 1
    assert set(e.fences()) == {str(Fence.STOPS_REFUSED)}
    with pytest.raises(EntryRefused):
        enter(e, "1")


def test_a_trade_counts_once_though_its_fence_is_set_again(store):
    b, e, t = opened(store, "1")
    for _ in range(CFG.orders.stops_refused_trades_limit):
        with store.transaction():
            e._failed_stop_row(Fence.STOP_REJECTED, t, "x")
        assert e.clear_operator_fence(f"{Fence.STOP_REJECTED}:{t}")
    assert e.fences() == {}


def test_a_trade_counts_once_for_both_ways_to_have_no_stop(store):
    _, e, t = opened(store, "1")
    with store.transaction():
        e._failed_stop_row(Fence.STOP_REJECTED, t, "x")
        e._failed_stop_row(Fence.UNPROTECTED_TIMEOUT, t, "x")
    assert e._refused_trades() == 1


def test_a_trade_whose_shares_were_sold_by_hand_does_not_count(store):
    """Its stop is refused because nothing is held; an accepted stop of another trade before or
    after changes nothing about it."""
    _, e, t = opened(store, "1")
    e._set_fence(Fence.QUANTITY_MISMATCH, t, "x")
    with store.transaction():
        for n in range(CFG.orders.stops_refused_trades_limit - 1):
            e._failed_stop_row(Fence.STOP_REJECTED, f"x{n}", "x")
        e._failed_stop_row(Fence.STOP_REJECTED, t, "x")
    assert not has(e, Fence.STOPS_REFUSED)
    with store.transaction():
        e._failed_stop_row(Fence.STOP_REJECTED, "last", "x")
    assert has(e, Fence.STOPS_REFUSED)


def test_every_other_operator_fence_clears_itself(store):
    """Each is cleared by its trade's close or settled; only stops-refused waits."""
    from tickr.engine import core

    assert OPERATOR_FENCES == ({*core.CLEARED_BY_CLOSE, Fence.WATCHDOG_STARTED,
                                Fence.STOPS_REFUSED}
                               | core._SETTLED_BY_TRADE | core._SETTLED_BY_ORDER)
