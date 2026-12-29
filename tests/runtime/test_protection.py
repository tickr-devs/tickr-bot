"""Protect first: strategy work waits while an order needs the loop; fill-to-stop latency."""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest
from baseline import load_baseline

from tickr.api import contract as api
from tickr.broker.fake import FakeBroker
from tickr.calendar import NEW_YORK, SessionCalendar
from tickr.config import GateResult
from tickr.engine.core import Engine, Leg
from tickr.risk.timers import WindowKind
from tickr.risk.watched_stop import WatchQuote
from tickr.runtime import entries, service
from tickr.runtime.protection import PROTECTION_LATENCY, LatencyLog, busy
from tickr.store import Store
from tickr.types import Quote

ROOT = Path(__file__).resolve().parents[2]
CFG = load_baseline()
CALENDAR = SessionCalendar.load((ROOT / CFG.session.calendar_file).parent)
MONDAY_11 = datetime(2026, 11, 16, 11, 0, tzinfo=NEW_YORK)
POLL = float(CFG.orders.detail_poll_seconds)
BUDGET = float(CFG.runtime.evaluation_budget_seconds)


class Rig:
    """Engine, store and service on one scripted clock; `actions[n]` runs in pass n's sleep."""

    def __init__(self, tmp_path: Path, broker: FakeBroker | None = None) -> None:
        self.tmp_path = tmp_path
        self.broker = broker or FakeBroker()
        self.now = MONDAY_11
        self.clock = 0.0
        self.passes = 0
        self.actions: dict[int, Callable[[], None]] = {}
        self.open()

    def open(self) -> None:
        """A (re)start: new store connection, engine and service on the same database."""
        self.store = Store.open(self.tmp_path / "db.sqlite3", busy_timeout_seconds=0,
                                now=lambda: self.now)
        self.engine = Engine(self.store, self.broker, CFG, "prot0001",
                             lambda: GateResult(True, "t"), clock=lambda: self.clock)
        self.market = StubMarket(self)
        self.evaluator = StubEvaluator(self)
        self.service = service.Service(
            self.engine, now=lambda: self.now, calendar=CALENDAR,
            strategy=service.strategy_id(CFG),
            paths=service.ServicePaths(self.tmp_path / "status.json",
                                       self.tmp_path / "cmd" / "inbox",
                                       self.tmp_path / "cmd" / "processed"),
            market=self.market, evaluator=self.evaluator)  # type: ignore[arg-type]

    def advance(self, seconds: float) -> None:
        self.clock += seconds
        self.now += timedelta(seconds=seconds)

    def sleep(self, seconds: float) -> None:
        self.advance(seconds)
        self.passes += 1
        action = self.actions.get(self.passes)
        if action is not None:
            action()

    def run(self, passes: int) -> None:
        stop_after = self.passes + passes
        self.service.run(should_stop=lambda: self.passes >= stop_after, sleep=self.sleep,
                         monotonic=lambda: self.clock)

    def entry(self) -> str:
        (trade,) = self.engine.trades(open_only=False)
        return self.engine.orders(trade.trade_id)[0].client_order_id

    def latency(self) -> dict:
        (row,) = self.store.journal(PROTECTION_LATENCY)
        return row.body


class StubMarket:
    """A fresh quote inside the entry's window every pass, so the entry guard lets it rest."""

    watch: set[str] = set()
    discovery = None

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.inbox = self
        self.discovers: list[bool] = []

    def latest(self, symbol: str) -> Quote:
        return Quote(symbol, D("9.99"), D(10), D(1), D(1), self.rig.now, self.rig.now)

    def tick(self, *, discover: bool = True) -> None:
        self.discovers.append(discover)

    def discover(self) -> None:
        self.discovers[-1] = True  # run by the evaluation in this pass

    def candidates(self) -> list[str]:
        return []

    def freshness(self, last_broker_read_at):
        return api.Freshness(last_broker_read_at, None, api.StreamHealth.OFF)


class StubEvaluator:
    """Opens one trade on its first call (as the desk would on ENTER); each call costs
    `seconds` of the rig's clock (bars and history reads)."""

    desk = SimpleNamespace(taken_ceiling_usd=None)  # no entry admitted through a real desk
    no_scores, other_version_open = None, ()  # no model decides

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.watch: set[str] = set()
        self.calls: list[int] = []  # pass numbers
        self.contexts: list[object] = []  # nothing for the observers
        self.seconds = 0.0
        self.enter = True

    def tick(self, market) -> None:
        market.discover()
        self.calls.append(self.rig.passes)
        if self.enter:
            self.enter = False
            self.rig.engine.open_trade("ABC", D(2), D(10), D("9.80"), D(1))
        self.rig.advance(self.seconds)


def test_evaluation_waits_while_an_entry_works_or_a_fill_is_unprotected(tmp_path):
    rig = Rig(tmp_path)
    rig.actions[4] = lambda: rig.broker.fill(rig.entry(), D(2), D(10))
    rig.run(8)
    # Pass 1 sent the entry; 2-3 it works; 4 the fill is seen and the stop sent; 5 Detail
    # shows the stop working, so the strategy runs again in that same pass.
    assert rig.evaluator.calls == [1, 5, 6, 7, 8]
    assert rig.market.discovers == [True, False, False, False, True, True, True, True]
    (skipped,) = rig.store.journal(service.EVALUATION_SKIPPED)  # one row per episode
    assert skipped.body["cause"] == "t1: entry working"
    assert busy(rig.engine) is None


def test_an_exit_in_progress_is_a_new_episode(tmp_path):
    rig = Rig(tmp_path)
    rig.actions[2] = lambda: rig.broker.fill(rig.entry(), D(2), D(10))
    rig.actions[5] = lambda: rig.engine.request_exit("t1", "test")
    rig.run(6)
    causes = [r.body["cause"] for r in rig.store.journal(service.EVALUATION_SKIPPED)]
    assert causes == ["t1: filled 2, verified stop covers 0", "t1: exit in progress"]
    assert rig.evaluator.calls == [1, 3, 4]


def test_a_slow_strategy_no_longer_delays_the_stop_after_a_fill(tmp_path):
    class FillsAtOnce(FakeBroker):
        def place(self, request):
            ack = super().place(request)
            if request.order_type == "LIMIT":
                self.fill(request.client_order_id, request.quantity, D(10))
            return ack

    rig = Rig(tmp_path, broker=FillsAtOnce())
    rig.evaluator.seconds = 8.0  # every evaluation pass costs 8 s of reads
    rig.run(4)
    # Before: passes 2 and 3 would each spend 8 s in the strategy before the next Detail read.
    assert rig.evaluator.calls == [1, 3, 4]
    body = rig.latency()
    assert body["observed_to_sent_seconds"] == 0.0
    assert body["observed_to_verified_seconds"] == POLL
    slow = rig.store.journal(service.EVALUATION_SLOW)
    assert [r.body["seconds"] for r in slow] == [8.0, 8.0, 8.0] and 8.0 > BUDGET
    assert slow[0].body["budget"] == BUDGET
    # the strategy's reads are the whole of it: nothing for the market or the observers
    assert [(r.body["evaluation_seconds"], r.body["market_seconds"],
             r.body["observers_seconds"]) for r in slow] == [(8.0, 0.0, 0.0)] * 3


def test_latency_record_on_a_scripted_timeline(tmp_path):
    rig = Rig(tmp_path)
    engine, log = rig.engine, LatencyLog(rig.engine)
    engine.recover()
    t = engine.open_trade("ABC", D(3), D(10), D("9.80"), D(1))
    start = rig.now
    rig.advance(2)
    rig.broker.fill(rig.entry(), D(1), D(10))  # partial: the first fill is what is measured
    rig.advance(1)
    engine.step()  # +3 s: fill observed, stop for 1 share sent
    log.record()
    assert rig.store.journal(PROTECTION_LATENCY) == []  # not verified yet
    rig.broker.fill(rig.entry(), D(2), D(10))
    rig.advance(POLL)
    engine.step()  # one Detail read: the unverified stop goes first and is seen working
    log.record()
    body = rig.latency()
    def at(seconds: float) -> datetime:
        return start + timedelta(seconds=seconds)

    assert body["fill_observed_at"] == rig.store.journal("order-observed", rig.entry())[0].at_utc
    assert datetime.fromisoformat(body["fill_observed_at"]) == at(3)
    assert datetime.fromisoformat(body["stop_sent_at"]) == at(3)
    assert datetime.fromisoformat(body["stop_verified_at"]) == at(3 + POLL)
    assert body["fill_quantity"] == "1" and body["symbol"] == "ABC"
    assert (body["observed_to_sent_seconds"], body["observed_to_verified_seconds"]) == (
        0.0, POLL)
    assert body["fill_to_observed_seconds"] is None and body["fill_time"]
    assert body["closed_before_verified"] is False
    for _ in range(4):  # the second fill is protected too; no second row for this trade
        rig.advance(POLL)
        engine.step()
        log.record()
    assert len(rig.store.journal(PROTECTION_LATENCY, t)) == 1


def test_a_trade_closed_before_its_stop_was_seen_working_is_recorded_as_such(tmp_path):
    rig = Rig(tmp_path)
    engine, log = rig.engine, LatencyLog(rig.engine)
    engine.recover()
    engine.open_trade("ABC", D(1), D(10), D("9.80"), D(1))
    rig.broker.fill(rig.entry(), D(1), D(10))
    rig.advance(POLL)
    engine.step()  # fill observed, stop sent
    (stop,) = [o for o in rig.broker.open_orders() if o.order_type == "STOP_LOSS"]
    rig.broker.fill(stop.client_order_id, D(1), D("9.80"))  # gapped through before any read
    for _ in range(3):
        rig.advance(POLL)
        engine.step()
        log.record()
    body = rig.latency()
    assert body["closed_before_verified"] is True and body["stop_verified_at"] is None
    assert body["stop_sent_at"] is not None and body["observed_to_verified_seconds"] is None
    (trade,) = rig.service.status().trades_today
    assert trade.stop_confirmed_after_seconds is None  # never confirmed: unknown, not zero
    assert trade.planned_loss_usd == D(1)


def test_a_trade_opened_and_closed_between_two_passes_still_gets_its_row(tmp_path):
    """Later passes read only open trades and those closed since the previous pass began
    (backlog T17): a whole trade between two passes is one of them."""
    rig = Rig(tmp_path)
    engine, log = rig.engine, LatencyLog(rig.engine)
    engine.recover()
    log.record()  # the run's first pass: nothing yet
    t = engine.open_trade("ABC", D(1), D(10), D("9.80"), D(1))
    rig.broker.fill(rig.entry(), D(1), D(10))
    for _ in range(3):
        rig.advance(POLL)
        engine.step()
    (stop,) = [o for o in rig.broker.open_orders() if o.order_type == "STOP_LOSS"]
    rig.broker.fill(stop.client_order_id, D(1), D("9.80"))
    for _ in range(3):
        rig.advance(POLL)
        engine.step()
    assert engine.trades() == []
    log.record()
    log.record()
    assert len(rig.store.journal(PROTECTION_LATENCY, t)) == 1


def test_a_trade_never_filled_has_no_latency_row(tmp_path):
    rig = Rig(tmp_path)
    rig.actions[3] = lambda: rig.engine.cancel_entries()
    rig.run(6)
    assert rig.engine.trades() == []
    assert rig.store.journal(PROTECTION_LATENCY) == []


def test_no_duplicate_latency_row_across_restarts(tmp_path):
    rig = Rig(tmp_path)
    rig.actions[2] = lambda: rig.broker.fill(rig.entry(), D(2), D(10))
    rig.run(2)  # fill observed and stop sent, then a stop (the stop rests at the broker)
    assert rig.store.journal(PROTECTION_LATENCY) == []
    observed = rig.store.journal("order-observed", rig.entry())[0].at_utc
    rig.store.close()
    rig.open()  # restart: the stop is verified by the new run
    rig.evaluator.enter = False
    rig.run(3)
    assert rig.latency()["fill_observed_at"] == observed  # from the first run's journal
    rig.store.close()
    rig.open()
    rig.evaluator.enter = False
    rig.run(3)
    assert len(rig.store.journal(PROTECTION_LATENCY)) == 1


def test_a_failing_measurement_never_ends_the_loop(tmp_path):
    rig = Rig(tmp_path)

    def broken() -> None:
        raise KeyError("filled_quantity")

    rig.service.latency.record = broken  # type: ignore[union-attr,method-assign]
    rig.actions[2] = lambda: rig.broker.fill(rig.entry(), D(2), D(10))
    rig.run(5)
    (failed,) = rig.store.journal(service.LATENCY_FAILED)
    assert failed.body["error"] == "KeyError"
    assert rig.evaluator.calls == [1, 3, 4, 5]  # protection and the strategy went on


def _stopped_out_trade(rig: Rig) -> LatencyLog:
    """A fake-broker trade: 2 shares filled, stop seen working one poll later, stopped out."""
    engine, log = rig.engine, LatencyLog(rig.engine)
    engine.recover()
    engine.open_trade("ABC", D(2), D(10), D("9.80"), D("0.40"))
    rig.broker.fill(rig.entry(), D(2), D(10))
    rig.advance(1)
    engine.step()  # fill observed, stop sent
    rig.advance(POLL)
    engine.step()  # stop seen working
    log.record()
    (stop,) = [o for o in rig.broker.open_orders() if o.order_type == "STOP_LOSS"]
    rig.broker.fill(stop.client_order_id, D(2), D("9.80"))
    for _ in range(3):
        rig.advance(POLL)
        engine.step()
    return log


def test_status_trade_carries_planned_loss_and_stop_confirmation_time(tmp_path):
    """status-v1 trades_today: 1 R as recorded at entry, and the same fill-observed -> stop
    working time the protection-latency row records, from the journal of a fake-broker trade."""
    rig = Rig(tmp_path)
    _stopped_out_trade(rig)
    (trade,) = rig.service.status().trades_today
    assert trade.exit_reason and trade.planned_loss_usd == D("0.40")
    assert trade.stop_confirmed_after_seconds == D(str(POLL)).quantize(D("0.001"))
    assert float(trade.stop_confirmed_after_seconds) == (
        rig.latency()["observed_to_verified_seconds"])
    # The daily-loss path never reads the journal for it.
    (plain,) = service.trades_today(rig.engine, rig.now)
    assert plain.stop_confirmed_after_seconds is None
    assert plain.entry_cause == "not read on this path" and trade.entry.sends == 1
    # Status adds the result after the recorded fees (the fake charges none).
    assert trade.result_exact_usd == trade.result_gross_usd == D("-0.40")
    assert replace(plain, stop_confirmed_after_seconds=trade.stop_confirmed_after_seconds,
                   entry=trade.entry, entry_cause=trade.entry_cause,
                   result_exact_usd=trade.result_exact_usd) == trade


def test_a_malformed_fill_read_row_never_stops_the_loop_or_moves_the_daily_loss(tmp_path):
    rig = Rig(tmp_path)
    _stopped_out_trade(rig)
    loss = entries.realized_loss_today(rig.engine, rig.now)
    assert loss == D("0.40")
    (closed,) = rig.engine.trades(open_only=False)
    stop = next(o for o in rig.engine.orders(closed.trade_id) if o.leg is Leg.STOP)
    with rig.store.transaction():  # not something the engine writes: no filled_quantity
        rig.store.append("order-observed", {"state": "ACCEPTED"}, key=stop.client_order_id)
    rig.run(3)
    assert rig.passes == 3  # the loop went on
    status = api.loads(api.StatusV1, (tmp_path / "status.json").read_bytes())
    (trade,) = status.trades_today
    assert trade.stop_confirmed_after_seconds is None and trade.planned_loss_usd == D("0.40")
    assert status.realized_loss_today_usd == loss
    assert entries.realized_loss_today(rig.engine, rig.now) == loss
    (failed,) = rig.store.journal(service.STOP_TIMING_FAILED)  # once, not once per pass
    assert failed.key == closed.trade_id and failed.body["error"] == "MalformedJournal"
    rig.store.close()
    rig.open()  # a restart journals it no second time
    rig.run(2)
    assert len(rig.store.journal(service.STOP_TIMING_FAILED)) == 1


EXTENDED = [(WindowKind.PRE, 8), (WindowKind.POST, 17)]


class TwoSymbols(Rig):
    """The service with two slots and the extended windows on; the evaluator enters ABC, then
    XYZ, on its first calls that see them free. `bid` is ABC's book for the watched stop."""

    def __init__(self, tmp_path: Path, monkeypatch, window: WindowKind, hour: int) -> None:
        monkeypatch.setattr(sys.modules[__name__], "CFG", replace(
            CFG, risk=replace(CFG.risk, max_open_positions=2),
            session=replace(CFG.session, premarket_enabled=True, postmarket_enabled=True)))
        super().__init__(tmp_path)
        self.now = MONDAY_11.replace(hour=hour)
        self.window = window
        self.bid: D | None = D("9.99")
        self.prints: list[D] = []  # each arrives once, in the next check of the stop
        self.newest: tuple[D, datetime] | None = None
        self.engine.watch_quote = self.book
        self.engine.monotonic = lambda: self.clock
        self.evaluator.tick = self.evaluate  # type: ignore[method-assign]
        self.actions[4] = lambda: self.broker.fill(self.engine.orders()[0].client_order_id,
                                                   D(2), D(10))

    def book(self, symbol: str) -> WatchQuote:
        if self.bid is None:
            return WatchQuote(None)
        at = datetime.fromtimestamp(self.clock, UTC)  # the engine's clock
        new, self.prints = tuple((price, at) for price in self.prints), []
        self.newest = new[-1] if new else self.newest
        return WatchQuote(Quote(symbol, self.bid, self.bid + D("0.01"), D(1), D(1), at, at),
                          prints=new, newest_print=self.newest)

    def evaluate(self, market) -> None:
        market.discover()
        self.evaluator.calls.append(self.passes)
        held = {t.symbol for t in self.engine.trades()}
        symbol = next((s for s in ("ABC", "XYZ") if s not in held), None)
        if symbol is not None:
            extended = {} if self.window is WindowKind.REGULAR else {
                "window": self.window, "reserved_usd": D(20)}
            self.engine.open_trade(symbol, D(2), D(10), D("9.80"), D(1), **extended)


@pytest.mark.parametrize("window,hour", [*EXTENDED, (WindowKind.REGULAR, 11)])
def test_a_protected_position_never_holds_back_another_symbol(tmp_path, monkeypatch, window,
                                                              hour):
    rig = TwoSymbols(tmp_path, monkeypatch, window, hour)
    seen: list[list[tuple[str, str]]] = []
    rig.actions[10] = lambda: seen.append([(t.symbol, str(t.state)) for t in rig.engine.trades()])
    rig.run(10)
    assert [symbol for symbol, _ in seen[0]] == ["ABC", "XYZ"]
    assert seen[0][0][1] == "open"


@pytest.mark.parametrize("window,hour", EXTENDED)
@pytest.mark.parametrize("bid", [None, D("9.80")])
def test_an_extended_position_whose_watch_does_not_hold_is_protected_first(
        tmp_path, monkeypatch, window, hour, bid):
    rig = TwoSymbols(tmp_path, monkeypatch, window, hour)
    rig.bid = bid  # no book, or the bid at the stop
    causes: list[str | None] = []
    rig.actions[5] = lambda: causes.append(busy(rig.engine))
    rig.run(5)
    assert rig.evaluator.calls == [1]
    assert causes == ["t1: filled 2, verified stop covers 0"]


@pytest.mark.parametrize("now", [WindowKind.REGULAR, None])
def test_an_extended_position_outside_its_window_is_protected_first(tmp_path, monkeypatch, now):
    rig = TwoSymbols(tmp_path, monkeypatch, WindowKind.PRE, 8)
    causes: list[str | None] = []

    def look() -> None:
        causes.append(busy(rig.engine))
        rig.engine.window_now = lambda: now  # the window ended, not handed over yet
        causes.append(busy(rig.engine))

    rig.evaluator.tick = lambda market: (  # type: ignore[method-assign]
        None if rig.engine.trades() else rig.evaluate(market))
    rig.actions[6] = look
    rig.run(6)
    assert causes == [None, "t1: filled 2, verified stop covers 0"]


def only_abc(rig: TwoSymbols) -> None:
    """The evaluator enters ABC and nothing after it."""
    rig.evaluator.tick = lambda market: (  # type: ignore[method-assign]
        None if rig.engine.trades() else rig.evaluate(market))


@pytest.mark.parametrize("window,hour", EXTENDED)
def test_a_print_at_the_stop_holds_the_loop_until_a_newer_one_above_it(tmp_path, monkeypatch,
                                                                       window, hour):
    rig = TwoSymbols(tmp_path, monkeypatch, window, hour)
    only_abc(rig)
    causes: list[str | None] = []

    def look(price: str | None = None) -> None:
        causes.append(busy(rig.engine))
        if price is not None:
            rig.prints.append(D(price))

    rig.actions |= {6: lambda: look("9.80"), 7: look, 8: lambda: look("9.95"), 9: look}
    rig.run(9)
    waits = "t1: filled 2, verified stop covers 0"
    assert causes == [None, waits, waits, None]  # pass 8 brought nothing new


def test_a_position_handed_over_to_the_regular_session_waits_for_its_broker_stop(tmp_path,
                                                                                 monkeypatch):
    rig = TwoSymbols(tmp_path, monkeypatch, WindowKind.PRE, 8)
    only_abc(rig)
    seen: list[tuple[bool, str | None]] = []  # a verified stop, why the loop waits

    def open_regular() -> None:
        rig.engine.window_now = lambda: WindowKind.REGULAR

    def look() -> None:
        (trade,) = rig.engine.trades()
        if trade.trading_window is WindowKind.REGULAR:
            seen.append((any(rig.engine.protects(o) for o in rig.engine.orders(trade.trade_id)),
                         busy(rig.engine)))

    rig.actions |= {6: open_regular} | {n: look for n in range(7, 13)}
    rig.run(12)
    waits = "t1: filled 2, verified stop covers 0"
    assert (False, waits) in seen and seen[-1] == (True, None)
    assert set(seen) == {(False, waits), (True, None)}
