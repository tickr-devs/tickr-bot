"""The bot-watched stop in the engine (design v2.1 sections 3 and 5): an extended-hours trade
gets no broker stop, is checked against the book on every pass, a BREACH or BLIND verdict asks
for its exit once, journaled with the cause, and the exit is SELL LIMIT orders priced from the
market, re-priced until flat."""

from __future__ import annotations

import dataclasses
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr import config
from tickr.broker.base import BrokerError
from tickr.broker.fake import FakeBroker
from tickr.config import GateResult
from tickr.engine.core import (
    EXTENDED_EXIT_PRICE,
    HANDED_WATCH_ENDED,
    OUTSIDE_WINDOW,
    STOP_TRAILED,
    WATCH_GAP,
    WATCH_VERDICT,
    WINDOW_HANDED_OVER,
    Engine,
    EntryRefused,
    Fence,
    Leg,
    SendState,
    TradeState,
)
from tickr.risk.timers import WindowKind
from tickr.risk.watched_stop import WatchQuote
from tickr.store import Store
from tickr.types import OrderState, OrderType, Quote, Side, TradingSession

ROOT = Path(__file__).resolve().parents[2]
CFG = config.load(ROOT / "config" / "bot.toml")
POLL = float(CFG.orders.detail_poll_seconds)
CONFIRM = CFG.session.extended_stop_confirm_checks
BLIND = float(CFG.session.extended_blind_seconds)
GAP = float(CFG.session.extended_watch_max_gap_seconds)
REPRICE = float(CFG.session.extended_exit_reprice_seconds)
SLOW = float(CFG.session.extended_exit_slow_seconds)


class Rig:
    """Engine and store on one clock; a book for ABC the test moves."""

    def __init__(self, tmp_path: Path) -> None:
        self.broker = FakeBroker()
        self.epoch = 1_000_000.0
        self.mono = 500.0
        self.bid: D | None = D("10.00")
        self.ask_gap = D("0.01")
        self.last: tuple[D, float] | None = None  # newest extended trade: price, age in s
        self.stream_up = True  # the Massive market stream's connection
        self.no_book_yet = False  # reconnected, the symbol's first quote not in yet
        self.store = Store.open(tmp_path / "db.sqlite3", busy_timeout_seconds=0,
                                now=self.now)
        self.engine = Engine(self.store, self.broker, replace(CFG, root=tmp_path), "watch001",
                             lambda: GateResult(True, "t"), clock=lambda: self.epoch,
                             watch_quote=self.quote, monotonic=lambda: self.mono,
                             market_live=lambda: self.stream_up)

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.epoch, UTC)

    def quote(self, symbol: str) -> WatchQuote | None:
        if not self.stream_up or self.no_book_yet:  # as the Massive watch serves a drop: no
            return WatchQuote(None, stream_down=True)  # book, the stream named
        if self.bid is None:
            return None
        at = self.now() - timedelta(seconds=1)
        book = Quote(symbol, self.bid, self.bid + self.ask_gap, D(100), D(100), at, at)
        if self.last is None:
            return WatchQuote(book)
        price, age = self.last
        print_ = (price, self.now() - timedelta(seconds=age))
        return WatchQuote(book, prints=(print_,), newest_print=print_)

    def run(self, steps: int = 1, every: float = POLL) -> None:
        for _ in range(steps):
            self.epoch += every
            self.mono += every
            self.engine.step()

    def open(self, monkeypatch: pytest.MonkeyPatch, window: WindowKind = WindowKind.POST,
             qty: str = "2") -> str:
        self.engine.recover()
        t = self.engine.open_trade("ABC", D(qty), D(10), D("9.80"), D(1), window=window,
                                   reserved_usd=D(20))
        entry = [o for o in self.engine.orders(t) if o.leg is Leg.ENTRY][0]
        self.broker.fill(entry.client_order_id, D(qty), D(10))
        self.run()
        return t

    def verdicts(self, t: str) -> list[dict]:
        return [r.body for r in self.store.journal(WATCH_VERDICT, t)]


@pytest.fixture
def rig(tmp_path: Path):
    r = Rig(tmp_path)
    yield r
    r.store.close()


def test_open_trade_refuses_an_extended_trade_without_its_reservation(rig: Rig) -> None:
    rig.engine.recover()
    with pytest.raises(EntryRefused, match="needs its reservation"):
        rig.engine.open_trade("ABC", D(2), D(10), D("9.80"), D(1), window=WindowKind.POST)
    t = rig.engine.open_trade("ABC", D(2), D(10), D("9.80"), D(1), window=WindowKind.POST,
                              reserved_usd=D(20))
    assert rig.engine.trade(t).trading_window is WindowKind.POST


@pytest.mark.parametrize("window", [WindowKind.PRE, WindowKind.POST])
def test_extended_orders_go_out_session_all_and_no_stop_is_placed(
        rig: Rig, monkeypatch: pytest.MonkeyPatch, window: WindowKind) -> None:
    t = rig.open(monkeypatch, window)
    rig.run(5)
    assert [r.session for r in rig.broker.sent] == [TradingSession.EXTENDED]
    assert not [o for o in rig.engine.orders(t) if o.leg is Leg.STOP]
    assert rig.engine.trade(t).state is TradeState.OPEN
    assert not any(n.startswith(Fence.UNPROTECTED) for n in rig.engine.fences())
    assert rig.verdicts(t) == []


def test_regular_orders_stay_core(rig: Rig) -> None:
    rig.engine.recover()
    t = rig.engine.open_trade("ABC", D(2), D(10), D("9.80"), D(1))
    entry = [o for o in rig.engine.orders(t) if o.leg is Leg.ENTRY][0]
    rig.broker.fill(entry.client_order_id, D(2), D(10))
    rig.run(3)
    assert {r.session for r in rig.broker.sent} == {TradingSession.REGULAR}
    assert [o.order_type for o in rig.engine.orders(t) if o.leg is Leg.STOP] == [
        OrderType.STOP_LOSS]


def test_breach_confirmed_asks_the_exit_once(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    rig.bid = D("9.80")
    rig.run(CONFIRM - 1)
    assert rig.engine.trade(t).exit_requested is None
    rig.run()
    trade = rig.engine.trade(t)
    assert trade.exit_requested == "watched-stop-breach"
    rig.run(5)
    assert rig.engine.trade(t).state is TradeState.EXITING
    [verdict] = rig.verdicts(t)
    assert verdict["verdict"] == "breach"
    assert D(str(verdict["stop"])) == D("9.80")


def test_a_bid_back_above_the_stop_clears_the_count(rig: Rig,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    for _ in range(3):
        rig.bid = D("9.79")
        rig.run(CONFIRM - 1)
        rig.bid = D("9.90")
        rig.run()
    assert rig.engine.trade(t).exit_requested is None


def test_no_book_goes_blind_and_asks_the_exit(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    rig.bid = None
    steps = int(BLIND // POLL)
    rig.run(steps)
    assert rig.engine.trade(t).exit_requested is None
    rig.run(2)
    assert rig.engine.trade(t).exit_requested == "watched-stop-blind"
    [verdict] = rig.verdicts(t)
    assert D(str(verdict["last_usable_bid"])) == D("10.00")


def test_a_book_unchanged_for_long_above_the_stop_keeps_the_trade(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A quiet post-market symbol: Massive sends no quote while the NBBO does not change, so the
    live subscription's last quote stays the book, however old; no blind exit."""
    t = rig.open(monkeypatch)
    quoted = rig.now()
    book = Quote("ABC", D("10.00"), D("10.02"), D(100), D(100), quoted, quoted)
    rig.engine.watch_quote = lambda s: WatchQuote(book)
    rig.run(int(BLIND // POLL) * 20)
    assert rig.now() - quoted > timedelta(seconds=float(BLIND) * 10)
    assert rig.engine.trade(t).exit_requested is None
    assert rig.verdicts(t) == []


HUNG_CALL = float(CFG.connection.http_connect_timeout_seconds
                  + CFG.connection.http_read_timeout_seconds)


def hang(rig: Rig, monkeypatch: pytest.MonkeyPatch, call: str = "positions",
         fails: bool = True) -> list[int]:
    """The broker's `call` takes its connect and read timeouts, then fails or answers late;
    returns how many calls still hang."""
    left = [1]
    real = getattr(rig.broker, call)

    def slow(*args, **kwargs):
        if left[0] > 0:
            left[0] -= 1
            rig.epoch += HUNG_CALL
            rig.mono += HUNG_CALL
            if fails:
                raise BrokerError("read timed out")
        return real(*args, **kwargs)

    monkeypatch.setattr(rig.broker, call, slow)
    return left


@pytest.mark.parametrize("window", [WindowKind.PRE, WindowKind.POST])
@pytest.mark.parametrize("fails", [True, False])
def test_one_hung_broker_call_never_sells(rig: Rig, monkeypatch: pytest.MonkeyPatch,
                                          window: WindowKind, fails: bool) -> None:
    t = rig.open(monkeypatch, window)
    assert HUNG_CALL > GAP
    hang(rig, monkeypatch, fails=fails)
    rig.run(3)
    assert rig.engine.trade(t).exit_requested is None
    assert rig.verdicts(t) == []
    assert not exit_sells(rig)
    [gap] = [r.body for r in rig.store.journal(WATCH_GAP, t)]
    assert gap["seconds"] == HUNG_CALL + POLL


def test_hung_calls_pass_after_pass_never_sell_while_the_book_is_above_the_stop(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    left = hang(rig, monkeypatch)
    left[0] = 10
    rig.run(12)
    assert rig.engine.trade(t).exit_requested is None
    assert len(rig.store.journal(WATCH_GAP, t)) == 10


def test_a_wide_book_at_the_check_after_a_hung_call_holds_for_the_blind_time(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    hang(rig, monkeypatch)
    rig.ask_gap = D("0.60")
    rig.run()
    rig.run(int(BLIND // POLL))
    assert rig.engine.trade(t).exit_requested is None
    rig.run(2)
    assert rig.engine.trade(t).exit_requested == "watched-stop-blind"


def test_quotes_lost_while_every_pass_hangs_still_exit(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A real loss of quotes: from the first check that finds no book the gaps count in full."""
    t = rig.open(monkeypatch)
    left = hang(rig, monkeypatch)
    left[0] = 100
    rig.bid = None
    lost = rig.mono
    while rig.engine.trade(t).exit_requested is None and rig.mono < lost + 10 * BLIND:
        rig.run()
    assert rig.engine.trade(t).exit_requested == "watched-stop-blind"
    assert rig.mono - lost <= BLIND + 2 * (HUNG_CALL + POLL)


def test_a_price_under_the_stop_after_a_hung_call_is_a_breach(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    hang(rig, monkeypatch)
    rig.bid = D("9.70")
    rig.run(CONFIRM)
    assert rig.engine.trade(t).exit_requested == "watched-stop-breach"


@pytest.mark.parametrize("fails", [True, False])
def test_the_book_is_taken_after_the_broker_reads(
        rig: Rig, monkeypatch: pytest.MonkeyPatch, fails: bool) -> None:
    """The bid falls under the stop while the positions read hangs: that same pass sees it,
    whether the read then answers or fails."""
    t = rig.open(monkeypatch)
    taken: list[WatchQuote | None] = [None]
    serve = rig.quote
    rig.engine.watch_refresh = lambda *_: taken.__setitem__(0, serve("ABC"))
    rig.engine.watch_quote = lambda _symbol: taken[0]
    rig.run()
    real = rig.broker.positions

    def falls():
        rig.bid = D("9.70")
        if fails:
            raise BrokerError("read timed out")
        return real()

    monkeypatch.setattr(rig.broker, "positions", falls)
    rig.run()
    assert rig.engine._watches[t].breach_checks == 1


def test_a_working_entry_is_cancelled_on_exit(rig: Rig,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    rig.engine.recover()
    t = rig.engine.open_trade("ABC", D(4), D(10), D("9.80"), D(1), window=WindowKind.PRE,
                              reserved_usd=D(40))
    entry = [o for o in rig.engine.orders(t) if o.leg is Leg.ENTRY][0]
    rig.broker.fill(entry.client_order_id, D(2), D(10))
    rig.run()
    rig.bid = D("9.70")
    rig.run(CONFIRM + 3)
    assert rig.engine.order(entry.client_order_id).cancel_state is not None
    assert not [o for o in rig.engine.orders(t) if o.leg is Leg.STOP]


def test_no_partial_sale_outside_the_regular_session(rig: Rig,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    assert "no partial sale" in (rig.engine.reduce_refusal(t, D(1)) or "")


def test_nothing_held_is_not_watched(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig.engine.recover()
    t = rig.engine.open_trade("ABC", D(2), D(10), D("9.80"), D(1), window=WindowKind.POST,
                              reserved_usd=D(20))
    rig.bid = None
    rig.run(int(BLIND // POLL) + 3)
    assert rig.engine.trade(t).exit_requested is None


def exit_sells(rig: Rig) -> list:
    return [r for r in rig.broker.sent if r.side is Side.SELL]


def breach(rig: Rig, monkeypatch: pytest.MonkeyPatch, bid: str = "9.70") -> str:
    t = rig.open(monkeypatch)
    rig.bid = D(bid)
    rig.run(CONFIRM + 2)
    return t


def test_exit_is_a_limit_all_priced_under_the_bid(rig: Rig,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    t = breach(rig, monkeypatch)
    [sell] = exit_sells(rig)
    assert sell.order_type is OrderType.LIMIT
    assert sell.session is TradingSession.EXTENDED
    assert sell.quantity == D(2)
    assert sell.limit_price == D("9.65")  # 9.70 less 0.5 %, down to the cent
    [row] = [r.body for r in rig.store.journal(EXTENDED_EXIT_PRICE, t)]
    assert row["source"] == "bid" and row["attempt"] == 0
    assert not any(n.startswith(Fence.EXIT_REFUSED) for n in rig.engine.fences())
    assert not [r for r in rig.broker.sent if r.order_type is OrderType.STOP_LOSS]


def test_a_filled_exit_closes_the_trade(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = breach(rig, monkeypatch)
    [sell] = exit_sells(rig)
    rig.broker.fill(sell.client_order_id, D(2), D("9.66"))
    rig.run(3)
    assert rig.engine.trade(t).state is TradeState.CLOSED
    assert rig.engine.trade(t).exit_requested == "watched-stop-breach"


def test_an_unfilled_exit_is_repriced_lower_after_a_confirmed_cancel(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = breach(rig, monkeypatch)
    rig.bid = D("9.50")
    rig.run(int(REPRICE // POLL) + 4)
    sells = exit_sells(rig)
    assert len(sells) == 2
    assert sells[1].limit_price == D("9.40")  # 9.50 less 1.0 %: the market followed down
    assert len([o for o in rig.broker.open_orders() if o.side is sells[0].side]) == 1
    prices = [r.body for r in rig.store.journal(EXTENDED_EXIT_PRICE, t)]
    assert [p["attempt"] for p in prices] == [0, 1]


def test_the_offset_stops_growing_at_its_largest(rig: Rig,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    breach(rig, monkeypatch)
    rig.run(int(SLOW // POLL) * 12)
    sells = exit_sells(rig)
    assert len(sells) > 6
    largest = CFG.session.extended_exit_max_offset_percent
    floor = (D("9.70") * (1 - largest / 100)).quantize(D("0.01"), rounding=ROUND_DOWN)
    assert min(s.limit_price for s in sells) == floor


def test_a_refused_exit_waits_the_slow_spacing_and_goes_on(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    rig.broker.script("refuse")
    rig.bid = D("9.70")
    rig.run(CONFIRM + 2)
    first = rig.engine.orders(t)[-1]
    assert first.send_state is SendState.REFUSED
    assert rig.engine.trade(t).state is TradeState.EXITING
    assert not any(n.startswith(Fence.EXIT_REFUSED) for n in rig.engine.fences())
    rig.run(int(SLOW // POLL) - 2)
    assert rig.engine.orders(t)[-1].client_order_id == first.client_order_id
    rig.run(3)
    assert rig.engine.orders(t)[-1].send_state is SendState.ACKNOWLEDGED


def test_no_book_at_exit_prices_from_the_last_usable_bid(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    rig.bid = None
    rig.run(int(BLIND // POLL) + 3)
    [sell] = exit_sells(rig)
    assert sell.limit_price == D("9.95")  # 10.00, the last usable bid, less 0.5 %
    assert rig.store.journal(EXTENDED_EXIT_PRICE, t)[0].body["source"] == "last-usable-bid"


def test_after_a_start_the_first_check_needs_a_usable_book_above_the_stop(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    rig.engine._watches.clear()  # a new process: the trade was open at its start
    rig.bid = None
    rig.engine.recover()  # its reconcile makes the first check
    assert rig.engine.trade(t).exit_requested == "watched-stop-blind"
    assert "first check after a start" in rig.verdicts(t)[0]["cause"]


def test_after_a_start_a_usable_book_above_the_stop_holds(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    rig.engine.recover()
    rig.engine._watches.clear()
    rig.run(3)
    assert rig.engine.trade(t).exit_requested is None


def test_the_verdict_is_journaled_once_when_the_exit_is_not_taken(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    with rig.store.transaction():
        rig.engine._fence_row(Fence.EXIT_REFUSED, t, "test")
    rig.bid = D("9.70")
    rig.run(CONFIRM + 5)
    assert rig.verdicts(t) == []
    assert rig.engine.trade(t).exit_requested is None


def test_a_stop_of_the_bot_exits_an_extended_position_first(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    pending = rig.engine.shutdown_pending()
    assert any("no broker stop" in p for p in pending)
    assert rig.engine.trade(t).exit_requested == "shutdown"
    rig.run(2)
    [sell] = exit_sells(rig)
    rig.broker.fill(sell.client_order_id, D(2), sell.limit_price)
    rig.run(2)
    assert rig.engine.shutdown_pending() == []


@pytest.mark.parametrize("state", [OrderState.REJECTED, OrderState.CANCELLED,
                                   OrderState.EXPIRED])
def test_an_attempt_the_broker_ended_waits_the_slow_spacing(
        rig: Rig, monkeypatch: pytest.MonkeyPatch, state: OrderState) -> None:
    breach(rig, monkeypatch)
    [sell] = exit_sells(rig)
    order = rig.broker.orders[sell.client_order_id]
    rig.broker.orders[sell.client_order_id] = dataclasses.replace(
        order, state=state, raw_status=state.value)
    rig.run(int(SLOW // POLL) - 1)
    assert len(exit_sells(rig)) == 1
    rig.run(2)
    assert len(exit_sells(rig)) == 2


def test_a_send_our_budget_refused_goes_again_on_the_next_pass(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    rig.broker.script("rate-limited")
    rig.bid = D("9.70")
    rig.run(CONFIRM + 2)
    states = [o.send_state for o in rig.engine.orders(t) if o.leg is Leg.EXIT]
    assert states[0] is SendState.REFUSED
    assert states[-1] is SendState.ACKNOWLEDGED

def test_a_broken_book_with_a_recent_trade_prices_from_the_trade(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    rig.bid, rig.ask_gap = D("9.00"), D("2.00")  # spread far over the ceiling: not usable
    rig.last = (D("8.80"), 1.0)  # a new print on every pass: each counts toward the breach
    rig.run(CONFIRM + 2)
    [sell] = exit_sells(rig)
    assert rig.store.journal(WATCH_VERDICT, t)[0].body["verdict"] == "breach"
    assert sell.limit_price == D("8.75")  # the trade at 8.80 less 0.5 %
    assert rig.store.journal(EXTENDED_EXIT_PRICE, t)[0].body["source"] == "last-trade"


def test_an_old_trade_is_not_a_price(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    rig.bid, rig.ask_gap = D("9.00"), D("2.00")
    rig.last = (D("8.80"), 3600.0)
    rig.run(int(BLIND // POLL) + 3)
    assert rig.store.journal(EXTENDED_EXIT_PRICE, t)[0].body["source"] == "last-usable-bid"


def test_a_stub_book_never_prices_an_exit_and_the_last_usable_bid_does(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)  # a usable bid of 10.00 seen
    rig.bid, rig.ask_gap = D("0.01"), D("19.99")  # a stub quote: 0.01 x 20.00
    rig.run(int(BLIND // POLL) + 3)
    rows = [r.body for r in rig.store.journal(EXTENDED_EXIT_PRICE, t)]
    assert rows and all(r["source"] != "wide-bid" for r in rows)
    assert rows[0]["source"] == "last-usable-bid"


@pytest.mark.parametrize("bid, gap", [(D("9.90"), D("-0.05")), (D("0"), D("9.90"))])
def test_a_crossed_or_one_sided_book_never_prices_an_exit(rig: Rig, bid: D, gap: D) -> None:
    """Handed over at 16:00 with no usable bid remembered: such a book prices nothing, so
    the exit waits."""
    t = open_regular(rig)
    box = guard(rig, WindowKind.REGULAR)
    rig.run()
    box[0] = WindowKind.POST
    rig.bid, rig.ask_gap = bid, gap
    rig.run(int(BLIND // POLL) + 4)
    assert rig.engine.trade(t).exit_requested == "watched-stop-blind"
    assert rig.store.journal(EXTENDED_EXIT_PRICE, t) == []


def test_a_stub_book_with_no_usable_bid_remembered_prices_nothing(rig: Rig) -> None:
    t = open_regular(rig)
    box = guard(rig, WindowKind.REGULAR)
    rig.run()
    box[0] = WindowKind.POST
    rig.bid, rig.ask_gap = D("0.01"), D("19.99")
    rig.run(int(BLIND // POLL) + 4)
    assert rig.engine.trade(t).exit_requested == "watched-stop-blind"
    assert rig.store.journal(EXTENDED_EXIT_PRICE, t) == []


def test_a_wide_book_with_no_recent_trade_and_no_usable_bid_prices_from_its_bid(
        rig: Rig) -> None:
    """A trade handed over at 16:00 whose post-market book is too wide and whose symbol does
    not trade: its exit is offered under the current bid instead of waiting for a print."""
    t = open_regular(rig)
    box = guard(rig, WindowKind.REGULAR)
    rig.run()
    box[0] = WindowKind.POST
    rig.bid, rig.ask_gap = D("9.90"), D("0.60")
    rig.run(int(BLIND // POLL) + 4)
    assert rig.engine.trade(t).exit_requested == "watched-stop-blind"
    sell = [s for s in exit_sells(rig) if s.order_type is OrderType.LIMIT][0]
    assert sell.limit_price == D("9.85")  # 9.90 less 0.5 %, down to the cent
    row = rig.store.journal(EXTENDED_EXIT_PRICE, t)[0].body
    assert row["source"] == "wide-bid"


def test_only_the_first_check_after_a_start_counts_the_outage(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    rig.engine.recover()
    rig.engine._watches.clear()
    rig.run()
    assert t not in rig.engine._open_at_start
    rig.engine._watches.clear()
    rig.bid = None
    rig.run()
    assert rig.engine.trade(t).exit_requested is None


def test_a_blind_watch_fences_entries_until_the_trade_is_closed(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    rig.bid = None
    rig.run(int(BLIND // POLL) + 3)
    name = f"{Fence.WATCH_BLIND}:{t}"
    assert rig.engine.fences()[name] == "bot-watched stop of ABC blind; exiting"
    [sell] = exit_sells(rig)
    rig.broker.fill(sell.client_order_id, D(2), sell.limit_price)
    rig.run(3)
    assert rig.engine.trade(t).state is TradeState.CLOSED
    assert name not in rig.engine.fences()


def test_a_breach_sets_no_blind_fence(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    breach(rig, monkeypatch)
    assert not any(n.startswith(Fence.WATCH_BLIND) for n in rig.engine.fences())


def test_a_slow_exit_is_fenced_and_alerted_until_flat(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = breach(rig, monkeypatch)
    name = f"{Fence.EXTENDED_EXIT_SLOW}:{t}"
    rig.run(int(REPRICE // POLL) * CFG.session.extended_exit_slow_after_attempts + 6)
    assert name in rig.engine.fences()
    sell = exit_sells(rig)[-1]
    rig.broker.fill(sell.client_order_id, D(2), sell.limit_price)
    rig.run(int(SLOW // POLL) + 3)
    assert rig.engine.trade(t).state is TradeState.CLOSED
    assert name not in rig.engine.fences()


def test_a_broker_ended_attempt_is_fenced_at_once(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = breach(rig, monkeypatch)
    [sell] = exit_sells(rig)
    order = rig.broker.orders[sell.client_order_id]
    rig.broker.orders[sell.client_order_id] = dataclasses.replace(
        order, state=OrderState.EXPIRED, raw_status="EXPIRED")
    rig.run(2)
    name = f"{Fence.EXTENDED_EXIT_SLOW}:{t}"
    assert name in rig.engine.fences()
    assert "ended by Webull without a fill" in rig.engine.fences()[name]


def test_every_step_refreshes_the_watched_books_the_drain_too(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[list[str]] = []
    rig.engine.watch_refresh = lambda symbols, _handed, _books: asked.append(symbols)
    t = rig.open(monkeypatch)
    asked.clear()
    rig.engine.shutdown_pending()
    assert asked and asked[-1] == ["ABC"]
    assert rig.engine.trade(t).exit_requested == "shutdown"


def test_a_frozen_book_with_a_live_trade_under_the_stop_is_exited(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    rig.last = (D("9.70"), 1.0)  # the book stays at 10.00 while the symbol trades at 9.70
    rig.run(CONFIRM + 1)
    assert rig.engine.trade(t).exit_requested == "watched-stop-breach"


def guard(rig: Rig, window: WindowKind | None) -> list[WindowKind | None]:
    """Give the engine a window clock the test moves: `box[0]` is the window open now."""
    box = [window]
    rig.engine.window_now = lambda: box[0]
    return box


def test_no_window_open_sends_nothing_and_fences_once(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    box = guard(rig, None)
    sent = len(rig.broker.sent)
    rig.bid = D("9.70")
    rig.run(CONFIRM + 5)
    assert rig.verdicts(t)[0]["verdict"] == "breach"  # still watched, the exit is asked
    assert len(rig.broker.sent) == sent  # but nothing reaches Webull
    name = f"{Fence.HELD_OUTSIDE_SESSIONS}:{t}"
    assert "2 ABC held with no session open" in rig.engine.fences()[name]
    assert len(rig.store.journal(OUTSIDE_WINDOW, t)) == 1
    box[0] = WindowKind.POST
    rig.run(2)
    assert name not in rig.engine.fences()
    assert exit_sells(rig)


def test_a_regular_trade_is_never_held_back(rig: Rig) -> None:
    guard(rig, None)
    rig.engine.recover()
    t = rig.engine.open_trade("ABC", D(2), D(10), D("9.80"), D(1))
    entry = [o for o in rig.engine.orders(t) if o.leg is Leg.ENTRY][0]
    rig.broker.fill(entry.client_order_id, D(2), D(10))
    rig.run(3)
    assert [o.order_type for o in rig.engine.orders(t) if o.leg is Leg.STOP] == [
        OrderType.STOP_LOSS]
    assert rig.store.journal(OUTSIDE_WINDOW, t) == []


def test_send_is_the_last_line_outside_the_window(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    guard(rig, None)
    sent = len(rig.broker.sent)
    with rig.store.transaction():
        cid = rig.engine._write_intent(t, Leg.EXIT, "ABC", Side.SELL, OrderType.LIMIT, D(2),
                                       limit_price=D("9.5"))
    rig.engine._send(cid)
    assert len(rig.broker.sent) == sent
    row = rig.engine.order(cid)
    assert row.send_state is SendState.REFUSED


def test_an_unknown_day_never_holds_an_exit_back(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    from tickr.calendar import CalendarCause, CalendarRefused

    t = rig.open(monkeypatch)

    def unknown() -> WindowKind | None:
        raise CalendarRefused(CalendarCause.OUT_OF_COVERAGE, "test")

    rig.engine.window_now = unknown
    rig.engine.request_exit(t, "test")
    rig.run(2)
    assert exit_sells(rig)
    assert not any(n.startswith(Fence.HELD_OUTSIDE_SESSIONS) for n in rig.engine.fences())


def stops(rig: Rig, t: str) -> list:
    return [o for o in rig.engine.orders(t) if o.leg is Leg.STOP]


def test_at_0930_an_open_pre_market_trade_gets_a_broker_stop(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch, WindowKind.PRE)
    guard(rig, WindowKind.REGULAR)
    rig.run()
    assert rig.engine.trade(t).trading_window is WindowKind.REGULAR
    [row] = rig.store.journal(WINDOW_HANDED_OVER, t)
    assert (row.body["from"], row.body["to"]) == (WindowKind.PRE, WindowKind.REGULAR)
    rig.run(3)
    [stop] = stops(rig, t)
    assert stop.order_type is OrderType.STOP_LOSS and stop.stop_price == D("9.80")
    assert rig.broker.sent[-1].session is TradingSession.REGULAR


def test_after_0930_the_watch_runs_until_the_broker_stop_is_verified(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch, WindowKind.PRE)
    guard(rig, WindowKind.REGULAR)
    rig.broker.script("refuse")  # the broker stop does not go out
    rig.run()
    rig.bid = D("9.70")
    rig.run(CONFIRM + 2)
    assert rig.verdicts(t)[-1]["verdict"] == "breach"
    assert rig.engine.trade(t).exit_requested == "watched-stop-breach"


def test_the_watch_ends_once_the_broker_stop_is_verified(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch, WindowKind.PRE)
    guard(rig, WindowKind.REGULAR)
    rig.run(4)
    assert any(rig.engine.protects(s) for s in stops(rig, t))
    rig.bid = D("9.70")
    rig.run(CONFIRM + 2)
    assert rig.verdicts(t) == []  # the broker stop protects it now
    assert t not in rig.engine._watches
    assert len(rig.store.journal(HANDED_WATCH_ENDED, t)) == 1  # ended once, for good
    rig.engine.recover()  # a restart does not start it again
    assert t not in rig.engine._watched_until_stop


def test_a_restart_before_the_broker_stop_keeps_the_handed_over_trade_watched(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch, WindowKind.PRE)
    guard(rig, WindowKind.REGULAR)
    rig.broker.script("refuse")
    rig.run()
    assert rig.engine.trade(t).trading_window is WindowKind.REGULAR
    rig.engine._watched_until_stop.clear()  # as a new process
    rig.engine._handed_since.clear()
    rig.engine.recover()
    assert t in rig.engine._watched_until_stop
    [row] = rig.store.journal(WINDOW_HANDED_OVER, t)
    assert rig.engine._handed_since[t] == datetime.fromisoformat(row.at_utc)  # ticks from there


def test_at_0930_a_working_pre_market_exit_is_cancelled_then_closed_at_market(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch, WindowKind.PRE)
    rig.engine.request_exit(t, "test")
    rig.run(2)
    [limit] = exit_sells(rig)
    guard(rig, WindowKind.REGULAR)
    rig.run(4)
    assert rig.engine.order(limit.client_order_id).broker_state is OrderState.CANCELLED
    assert rig.engine.trade(t).trading_window is WindowKind.REGULAR
    market = [o for o in rig.engine.orders(t) if o.leg is Leg.EXIT
              and o.order_type is OrderType.MARKET]
    assert market and rig.broker.sent[-1].session is TradingSession.REGULAR


def open_regular(rig: Rig) -> str:
    rig.engine.recover()
    t = rig.engine.open_trade("ABC", D(2), D(10), D("9.80"), D(1))
    entry = [o for o in rig.engine.orders(t) if o.leg is Leg.ENTRY][0]
    rig.broker.fill(entry.client_order_id, D(2), D(10))
    rig.run(3)
    assert any(rig.engine.protects(s) for s in stops(rig, t))
    return t


def test_at_1600_a_regular_trade_drops_its_stop_and_is_watched_in_the_post_market(
        rig: Rig) -> None:
    t = open_regular(rig)
    guard(rig, WindowKind.POST)
    rig.run(3)
    assert all(not s.live for s in stops(rig, t))
    assert rig.engine.trade(t).trading_window is WindowKind.POST
    [row] = rig.store.journal(WINDOW_HANDED_OVER, t)
    assert (row.body["from"], row.body["to"]) == (WindowKind.REGULAR, WindowKind.POST)
    rig.bid = D("9.70")
    rig.run(CONFIRM + 3)
    assert rig.verdicts(t)[-1]["verdict"] == "breach"
    sell = exit_sells(rig)[-1]  # after the broker stop (a SELL STOP_LOSS, cancelled)
    assert sell.order_type is OrderType.LIMIT and sell.session is TradingSession.EXTENDED


def refreshed_only(rig: Rig) -> list[list[str]]:
    """As the real feed: a symbol has a quote only when the pass's refresh named it."""
    asked: list[list[str]] = []
    serve = rig.quote
    rig.engine.watch_refresh = lambda symbols, _handed, books: asked.append(
        [*symbols, *(f"book:{b}" for b in books)])
    rig.engine.watch_quote = lambda symbol: (
        serve(symbol) if asked and symbol in asked[-1] else None)
    return asked


def regular_until_1600(rig: Rig) -> str:
    """A regular trade this run passes in the open regular session, then 16:00."""
    t = open_regular(rig)
    box = guard(rig, WindowKind.REGULAR)
    rig.run()
    box[0] = WindowKind.POST
    return t


def test_at_1600_the_handing_pass_reads_the_regular_trades_book_and_holds(rig: Rig) -> None:
    t = open_regular(rig)
    asked = refreshed_only(rig)
    box = guard(rig, WindowKind.REGULAR)
    rig.run()
    box[0] = WindowKind.POST
    rig.run()
    assert "ABC" in asked[-1]
    assert rig.verdicts(t) == []  # held: only an exit verdict is journaled
    rig.run(3)
    assert rig.engine.trade(t).trading_window is WindowKind.POST
    assert rig.engine.trade(t).exit_requested is None


def test_at_1600_no_book_is_blind_only_after_the_blind_time(rig: Rig) -> None:
    """The broker stop protected the trade until the change: no outage, the blind clock
    starts at the change."""
    t = regular_until_1600(rig)
    rig.bid = None
    rig.run()
    assert rig.verdicts(t) == []
    assert rig.engine.trade(t).exit_requested is None
    rig.run(int(BLIND / POLL) + 2)
    assert rig.engine.trade(t).exit_requested == "watched-stop-blind"


def test_a_slow_pass_across_1600_with_a_wide_book_is_no_outage(rig: Rig) -> None:
    """The last regular pass ended longer than the watch's max gap before the hand-over (a
    slow loop pass across 16:00, the process alive): the broker stop still protected the
    trade until the change, so a book too wide to use holds for the blind time, as when no
    book is there, instead of exiting at the first check."""
    t = open_regular(rig)
    box = guard(rig, WindowKind.REGULAR)
    rig.run()
    box[0] = WindowKind.POST
    rig.ask_gap = D("0.60")  # spread about 6%, over the post-market ceiling
    rig.run(every=GAP + 6.5)
    assert rig.verdicts(t) == []
    assert rig.engine.trade(t).exit_requested is None
    rig.ask_gap = D("0.01")
    rig.run(int(BLIND / POLL) + 2)
    assert rig.verdicts(t) == []
    assert rig.engine.trade(t).trading_window is WindowKind.POST
    assert rig.engine.trade(t).exit_requested is None


def test_a_book_still_too_wide_after_a_slow_pass_across_1600_exits_after_the_blind_time(
        rig: Rig) -> None:
    t = open_regular(rig)
    box = guard(rig, WindowKind.REGULAR)
    rig.run()
    box[0] = WindowKind.POST
    rig.ask_gap = D("0.60")
    rig.run(every=GAP + 6.5)
    assert rig.engine.trade(t).exit_requested is None
    rig.run(int(BLIND / POLL) + 2)
    assert rig.engine.trade(t).exit_requested == "watched-stop-blind"
    assert "no usable book above the stop" in rig.verdicts(t)[0]["cause"]


def test_a_hand_over_pass_longer_than_the_unwatched_bound_is_an_outage(rig: Rig) -> None:
    t = open_regular(rig)
    box = guard(rig, WindowKind.REGULAR)
    rig.run()
    box[0] = WindowKind.POST
    rig.ask_gap = D("0.60")
    rig.run(every=float(CFG.session.handover_max_unwatched_seconds) + 1)
    assert "first check after a start" in rig.verdicts(t)[0]["cause"]


def test_a_regular_trade_held_through_no_window_and_handed_to_pre_is_an_outage(
        rig: Rig) -> None:
    """Passes with no window open between the regular session and the pre-market: no stop
    acted meanwhile, even with a stop row that protects at the change."""
    t = open_regular(rig)
    box = guard(rig, WindowKind.REGULAR)
    rig.run()
    box[0] = None
    rig.run(3)
    box[0] = WindowKind.PRE
    rig.bid = None
    rig.run()
    assert rig.verdicts(t) and "first check after a start" in rig.verdicts(t)[0]["cause"]


def test_a_start_after_1600_with_a_regular_trade_and_no_book_is_blind_at_once(
        rig: Rig) -> None:
    """Nothing watched the trade while the process was down across 16:00: an outage."""
    t = regular_until_1600(rig)
    rig.bid = None
    rig.engine.recover()
    rig.run()
    assert rig.verdicts(t)[0]["verdict"] == "blind"
    assert "first check after a start" in rig.verdicts(t)[0]["cause"]


def test_at_1600_a_regular_trade_without_a_protecting_stop_needs_a_book_at_once(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = regular_until_1600(rig)
    monkeypatch.setattr(rig.engine, "protects", lambda row: False)  # no stop verified
    rig.bid = None
    rig.run()
    assert rig.verdicts(t) and rig.verdicts(t)[0]["verdict"] == "blind"


def test_in_the_regular_session_a_regular_trade_is_followed_for_its_book_only(
        rig: Rig) -> None:
    open_regular(rig)
    asked = refreshed_only(rig)
    guard(rig, WindowKind.REGULAR)
    rig.run()
    assert asked[-1] == ["book:ABC"]


def test_next_day_a_trade_held_overnight_is_exited_in_the_pre_market_from_todays_book(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    box = guard(rig, None)
    rig.bid = D("9.70")
    rig.run(CONFIRM + 2)  # breach seen overnight, nothing sent
    assert D(str(rig.verdicts(t)[-1]["last_usable_bid"])) == D("9.70")
    assert f"{Fence.HELD_OUTSIDE_SESSIONS}:{t}" in rig.engine.fences()
    rig.bid = None  # no book yet at 04:00: yesterday's bid is no price
    box[0] = WindowKind.PRE
    rig.run(3)
    assert rig.engine.trade(t).trading_window is WindowKind.PRE
    assert f"{Fence.HELD_OUTSIDE_SESSIONS}:{t}" not in rig.engine.fences()
    assert not exit_sells(rig)
    rig.bid = D("9.00")
    rig.run(2)
    [sell] = exit_sells(rig)
    assert sell.limit_price == (D("9.00") * D("0.995")).quantize(D("0.01"), ROUND_DOWN)


def test_at_0930_a_partly_filled_pre_market_entry_is_cancelled_and_the_rest_protected(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig.engine.recover()
    t = rig.engine.open_trade("ABC", D(2), D(10), D("9.80"), D(1), window=WindowKind.PRE,
                              reserved_usd=D(20))
    entry = [o for o in rig.engine.orders(t) if o.leg is Leg.ENTRY][0]
    rig.broker.fill(entry.client_order_id, D(1), D(10))
    rig.run()
    guard(rig, WindowKind.REGULAR)
    rig.run(4)
    assert rig.engine.order(entry.client_order_id).broker_state is OrderState.CANCELLED
    assert rig.engine.trade(t).trading_window is WindowKind.REGULAR
    [stop] = [s for s in stops(rig, t) if s.live]
    assert stop.quantity == D(1)


def test_a_cancel_webull_refuses_keeps_the_trade_in_its_window_and_alerts(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    from tickr.broker.base import Refused

    t = rig.open(monkeypatch, WindowKind.PRE)
    rig.engine.request_exit(t, "test")
    rig.run(2)
    [limit] = exit_sells(rig)

    def refuse(_cid: str) -> None:
        raise Refused("NO", "cannot cancel")

    monkeypatch.setattr(rig.broker, "cancel", refuse)
    guard(rig, WindowKind.REGULAR)
    rig.run(int((CFG.orders.cancel_retry_attempts + 2) * 3) + 6)
    # The LIMIT (session ALL) still works as the exit at the broker; the trade keeps its
    # window, so no stop or MARKET order is added beside it, and the operator is alerted.
    assert rig.engine.trade(t).trading_window is WindowKind.PRE
    assert rig.engine.order(limit.client_order_id).live
    assert any(n.startswith((Fence.CANCEL_FAILED, Fence.CANCEL_UNKNOWN))
               for n in rig.engine.fences())
    assert len(exit_sells(rig)) == 1


def test_a_bot_the_watchdog_started_still_watches_exits_and_hands_over(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The watchdog-started fence blocks new entries only: an extended trade is still watched,
    exited with LIMIT orders, and handed over (cancels, then a CORE stop after 09:30)."""
    t = rig.open(monkeypatch, WindowKind.PRE)
    other = rig.engine.open_trade("XYZ", D(1), D(10), D("9.80"), D(1), window=WindowKind.PRE,
                                  reserved_usd=D(10))
    rig.engine.cancel_entry(other, "test")
    rig.run(2)
    rig.engine.watchdog_started_fence("the watchdog started the bot")
    with pytest.raises(EntryRefused):
        rig.engine.open_trade("QQQ", D(1), D(10), D("9.80"), D(1), window=WindowKind.PRE,
                              reserved_usd=D(10))
    rig.bid = D("9.70")
    rig.run(CONFIRM + 2)
    assert rig.verdicts(t)[-1]["verdict"] == "breach"
    [limit] = [s for s in exit_sells(rig) if s.symbol == "ABC"]
    assert limit.order_type is OrderType.LIMIT
    guard(rig, WindowKind.REGULAR)
    rig.run(4)
    assert rig.engine.order(limit.client_order_id).broker_state is OrderState.CANCELLED
    assert rig.engine.trade(t).trading_window is WindowKind.REGULAR
    assert rig.broker.sent[-1].session is TradingSession.REGULAR


def test_from_0930_until_the_stop_is_verified_the_symbol_is_handed_to_the_ticks_read(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The feed reads a handed-over symbol's trade from the ticks read (after 09:30 the
    snapshot has none), from the time the hand-over began until the broker stop is verified."""
    asked: list[dict] = []
    t = rig.open(monkeypatch, WindowKind.PRE)
    rig.engine.watch_refresh = lambda _symbols, handed, _books: asked.append(dict(handed))
    rig.run()
    assert asked[-1] == {}  # still the pre-market
    guard(rig, WindowKind.REGULAR)
    rig.run()
    since = asked[-1]["ABC"]
    rig.run(4)
    assert any(rig.engine.protects(s) for s in stops(rig, t))
    assert all(a.get("ABC", since) == since for a in asked)  # one start, kept
    assert asked[-1] == {}


def test_after_0930_regular_prints_under_the_stop_exit_a_handed_trade_with_a_book_above(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ticks read's prints reach the watch whatever their age (never gated on liveness):
    an opening cross under the stop exits the trade though the book is back above it."""
    t = rig.open(monkeypatch, WindowKind.PRE)
    guard(rig, WindowKind.REGULAR)
    rig.broker.script("refuse")  # the broker stop does not go out
    cross = [(D("9.70"), rig.now() - timedelta(seconds=40 + i))
             for i in range(CONFIRM)]
    book = rig.quote
    rig.engine.watch_quote = lambda s: replace(book(s), prints=tuple(cross))
    rig.run(4)
    [verdict] = rig.verdicts(t)
    assert verdict["verdict"] == "breach" and "lowest of 2 new prints 9.70" in verdict["cause"]
    assert [r.body["cause"] for r in rig.store.journal("exit-requested", t)] == [
        "watched-stop-breach"]


def test_a_handed_trade_exits_on_two_prints_under_the_stop_across_a_read_with_nothing_new(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The engine hands the feed's newest print to the watch, so a pass with no new prints
    between two under-stop prints keeps the count."""
    t = rig.open(monkeypatch, WindowKind.PRE)
    guard(rig, WindowKind.REGULAR)
    rig.broker.script("refuse")  # the broker stop does not go out
    first = (D("9.70"), rig.now() - timedelta(seconds=30))
    book, calls = rig.quote, []

    def seen(symbol: str) -> WatchQuote | None:
        calls.append(symbol)
        later = (D("9.69"), rig.now() - timedelta(seconds=1))
        if len(calls) == 1:
            return replace(book(symbol), prints=(first,), newest_print=first)
        if len(calls) == 2:  # answered with nothing new, or failed
            return replace(book(symbol), prints=(), newest_print=first)
        return replace(book(symbol), prints=(later,), newest_print=later)

    rig.engine.watch_quote = seen
    rig.run(4)
    assert len(calls) == 3
    assert [r.body["cause"] for r in rig.store.journal("exit-requested", t)] == [
        "watched-stop-breach"]


def test_a_bid_above_the_stop_trails_it_up_by_the_risk_distance(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)  # filled at 10, stop 9.80: the distance is 0.20
    rig.bid = D("10.50")
    rig.run()
    assert rig.engine.trade(t).stop_price == D("10.30")
    [row] = rig.store.journal(STOP_TRAILED, t)
    assert (D(str(row.body["from"])), D(str(row.body["to"])), D(str(row.body["distance"]))) == (
        D("9.80"), D("10.30"), D("0.20"))


def test_a_trailed_stop_never_moves_down_and_keeps_its_first_distance(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    rig.bid = D("10.50")
    rig.run()
    rig.bid = D("10.40")
    rig.run()
    assert rig.engine.trade(t).stop_price == D("10.30")
    rig.bid = D("11.00")
    rig.run()
    assert rig.engine.trade(t).stop_price == D("10.80")  # 0.20 again, not fill less 10.30
    assert len(rig.store.journal(STOP_TRAILED, t)) == 2


def test_a_breach_is_measured_against_the_trailed_stop(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    rig.bid = D("10.50")
    rig.run()
    rig.bid = D("10.20")  # above the entry's stop, under the trailed one
    rig.run(CONFIRM + 1)
    assert rig.verdicts(t)[-1]["verdict"] == "breach"
    assert rig.engine.trade(t).exit_requested == "watched-stop-breach"


def test_a_bid_with_no_book_this_check_trails_nothing(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    rig.bid = None
    rig.run()
    assert rig.engine.trade(t).stop_price == D("9.80")
    assert not rig.store.journal(STOP_TRAILED, t)


def test_trailing_off_keeps_the_entry_stop(tmp_path: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    rig = Rig(tmp_path)
    off = replace(rig.engine.config, session=replace(rig.engine.config.session,
                                                     extended_stop_trails=False))
    monkeypatch.setattr(rig.engine, "config", off)
    t = rig.open(monkeypatch)
    rig.bid = D("10.50")
    rig.run()
    assert rig.engine.trade(t).stop_price == D("9.80")
    rig.store.close()


def test_at_0930_the_broker_stop_is_the_trailed_one(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch, WindowKind.PRE)
    rig.bid = D("10.50")
    rig.run()
    guard(rig, WindowKind.REGULAR)
    rig.run(3)
    [stop] = stops(rig, t)
    assert stop.stop_price == D("10.30")
    assert rig.engine.trade(t).stop_price == D("10.30")
    rig.bid = D("11.00")  # from now the broker stop trails, by the same risk distance (0.20)
    rig.run(6)
    [stop] = stops(rig, t)
    assert stop.stop_price == D("10.80")
    assert rig.engine.trade(t).stop_price == D("10.80")


def test_a_stop_derived_from_the_fill_never_undoes_a_trailed_stop(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig.engine.recover()
    # Filled at the limit: the 2 % stop equals its bound, so no stop-from-fill row is written.
    t = rig.engine.open_trade("ABC", D(2), D(10), D("9.80"), D(1), window=WindowKind.PRE,
                              reserved_usd=D(20), stop_percent_below_fill=D(2))
    entry = [o for o in rig.engine.orders(t) if o.leg is Leg.ENTRY][0]
    rig.broker.fill(entry.client_order_id, D(2), D(10))
    rig.run()
    rig.bid = D("10.50")
    rig.run(3)
    assert rig.engine.trade(t).stop_price == D("10.30")
    guard(rig, WindowKind.REGULAR)
    rig.run(4)
    [stop] = stops(rig, t)
    assert stop.stop_price == D("10.30")


def test_strategies_keep_the_entry_stop_as_their_risk(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    assert rig.engine.entry_stop(rig.engine.trade(t)) == D("9.80")
    rig.bid = D("10.50")
    rig.run()
    trade = rig.engine.trade(t)
    assert (trade.stop_price, rig.engine.entry_stop(trade)) == (D("10.30"), D("9.80"))


def test_a_trade_handed_to_the_post_market_reserves_its_whole_position(rig: Rig) -> None:
    t = open_regular(rig)
    assert rig.engine.trade(t).reserved_usd is None  # a broker stop: its planned loss
    guard(rig, WindowKind.POST)
    rig.run(3)
    trade = rig.engine.trade(t)
    entry = [o for o in rig.engine.orders(t) if o.leg is Leg.ENTRY][0]
    held = entry.filled_quantity * entry.average_fill_price
    assert trade.trading_window is WindowKind.POST and trade.reservation == held
    [row] = rig.store.journal(WINDOW_HANDED_OVER, t)
    assert D(str(row.body["reserved_usd"])) == held


def test_watches_stop_names_who_protects_the_trade_for_the_operator(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch, WindowKind.PRE)
    assert rig.engine.watches_stop(rig.engine.trade(t))  # pre-market: the bot watches it
    guard(rig, WindowKind.REGULAR)
    rig.broker.script("refuse")  # handed over, its broker stop not out yet
    rig.run()
    assert rig.engine.trade(t).trading_window is WindowKind.REGULAR
    assert rig.engine.watches_stop(rig.engine.trade(t))
    regular = rig.engine.open_trade("XYZ", D(2), D(10), D("9.80"), D(1))
    assert not rig.engine.watches_stop(rig.engine.trade(regular))


def test_once_its_broker_stop_is_verified_the_bot_no_longer_watches_it(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch, WindowKind.PRE)
    guard(rig, WindowKind.REGULAR)
    rig.run(4)
    assert any(rig.engine.protects(s) for s in stops(rig, t))
    assert not rig.engine.watches_stop(rig.engine.trade(t))


def test_the_bot_does_not_claim_a_watch_it_cannot_act_on(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch, WindowKind.PRE)
    box = guard(rig, WindowKind.PRE)
    rig.run()
    assert rig.engine.watches_stop(rig.engine.trade(t))
    box[0] = None  # no window open at all: nothing can be sent for it
    rig.run()
    assert any(n.startswith(Fence.HELD_OUTSIDE_SESSIONS) for n in rig.engine.fences())
    assert not rig.engine.watches_stop(rig.engine.trade(t))
    box[0] = WindowKind.PRE
    rig.run()
    assert rig.engine.watches_stop(rig.engine.trade(t))
    rig.engine.request_exit(t, "test")  # exiting: the watch is dropped, only the close works
    rig.run()
    assert rig.engine.trade(t).state is TradeState.EXITING
    assert not rig.engine.watches_stop(rig.engine.trade(t))


def test_the_market_stream_down_fences_entries_and_waits_one_reconnect(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = rig.open(monkeypatch)
    rig.stream_up = False
    rig.run()
    assert Fence.MARKET_FEED_DOWN in rig.engine.fences()
    down_blind = float(CFG.session.extended_stream_down_blind_seconds)
    rig.run(int(BLIND / POLL) + 1)
    assert rig.engine.trade(t).state is TradeState.OPEN  # past the 30 s limit, still waiting
    rig.stream_up = True
    rig.run()
    assert Fence.MARKET_FEED_DOWN not in rig.engine.fences()
    assert rig.engine.trade(t).state is TradeState.OPEN
    rig.stream_up = False
    rig.run(int(down_blind / POLL) + 2)
    verdicts = [v["verdict"] for v in rig.verdicts(t)]
    assert "blind" in verdicts


def test_a_reconnect_after_the_release_pause_with_a_late_first_quote_holds(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The stream drops, logs in again after the 30 s release pause and the symbol's first
    quote comes a few seconds later: one reconnect, no exit."""
    t = rig.open(monkeypatch)
    rig.stream_up = False
    rig.run(int(31 / POLL) + 1)
    rig.stream_up, rig.no_book_yet = True, True
    rig.run(int(4 / POLL) + 1)
    assert Fence.MARKET_FEED_DOWN not in rig.engine.fences()
    rig.no_book_yet = False
    rig.run()
    assert rig.engine.trade(t).state is TradeState.OPEN
    assert "blind" not in [v["verdict"] for v in rig.verdicts(t)]


def test_a_regular_fill_handed_to_the_post_market_before_its_stop_is_verified_leaves_no_fence(
        rig: Rig):
    """An entry filled in the last pass before 16:00 has its stop sent but not verified yet
    (`unprotected` set). The hand-over cancels that stop and the bot-watched stop protects
    from there, so the fence goes with it and later entries are not refused."""
    rig.engine.recover()
    box = guard(rig, WindowKind.REGULAR)
    t = rig.engine.open_trade("ABC", D(4), D(10), D("9.80"), D(1))
    entry = next(o for o in rig.engine.orders(t) if o.leg is Leg.ENTRY)
    rig.broker.fill(entry.client_order_id, D(4), D(10))
    rig.run()  # the fill is seen and its stop sent, not verified yet
    assert f"{Fence.UNPROTECTED}:{t}" in rig.engine.fences()
    box[0] = WindowKind.POST
    rig.run(8)
    trade = rig.engine.trade(t)
    assert trade.trading_window is WindowKind.POST and trade.exit_requested is None
    assert rig.engine.watches_stop(trade) and not [s for s in stops(rig, t) if s.live]
    assert not rig.engine.fences()
    rig.engine.open_trade("XYZ", D(1), D(10), D("9.80"), D(1), window=WindowKind.POST,
                          reserved_usd=D(10))
