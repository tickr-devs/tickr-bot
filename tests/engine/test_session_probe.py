"""Probe F7 (engine/session_probe.py): extended-hours acceptance, fill, trigger and close."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from tickr import config
from tickr.broker.base import BrokerError, OutcomeUnknown, Refused
from tickr.broker.fake import FakeBroker
from tickr.broker.webull import build_order_body, read_order
from tickr.calendar import SessionCalendar
from tickr.data.base import FakeMarketData
from tickr.engine import session_probe as sp
from tickr.engine.manual import ManualRefused
from tickr.types import (
    OrderDetail,
    OrderRequest,
    OrderType,
    Position,
    Quote,
    Side,
    TimeInForce,
    TradingSession,
)

ROOT = Path(__file__).resolve().parents[2]
CFG = config.load(ROOT / "config" / "bot.toml")
CALENDAR = SessionCalendar.load((ROOT / CFG.session.calendar_file).parent)
POST_TIME = datetime(2026, 11, 16, 22, 0, tzinfo=UTC)  # 17:00 ET, Monday
SYMBOL = "ABCD"

Hook = Callable[["World"], None]


class World:
    """A fake clock, broker and quote; `hook` runs on every sleep, as the market would."""

    def __init__(self, tmp_path: Path, hook: Hook | None = None) -> None:
        self.at = POST_TIME
        self.broker = FakeBroker()
        self.market = FakeMarketData()
        self.bid, self.ask = Decimal("10.00"), Decimal("10.02")
        self.hook = hook
        self.lines: list[str] = []
        self.folder = tmp_path / "evidence"
        self.folder.mkdir()
        self.history: list[tuple[datetime, list[Position]]] = []
        self._quote()

    def lag_positions(self, seconds: float) -> None:
        """The positions read shows the broker's holdings as they were `seconds` ago."""
        real = self.broker.positions

        def lagging() -> list[Position]:
            seen = [p for at, p in self.history if at <= self.at - timedelta(seconds=seconds)]
            return seen[-1] if seen else []

        self._real_positions = real
        self.broker.positions = lagging  # type: ignore[method-assign]

    def _quote(self) -> None:
        self.market.set_quote(Quote(SYMBOL, self.bid, self.ask, Decimal(100), Decimal(100),
                                    self.at, self.at))

    def now(self) -> datetime:
        return self.at

    def sleep(self, seconds: float) -> None:
        self.at += timedelta(seconds=seconds)
        if self.hook is not None:
            self.hook(self)
        real = getattr(self, "_real_positions", self.broker.positions)
        self.history.append((self.at, [replace(p) for p in real()]))
        self._quote()

    def working(self, side: Side, order_type: OrderType) -> list[str]:
        return [o.client_order_id for o in self.broker.open_orders()
                if o.side is side and o.order_type is order_type]

    def run(self) -> tuple[int, dict]:
        code = sp.run(CFG, self.broker, self.market, SYMBOL, self.folder, now=self.now,
                      sleep=self.sleep, out=self.lines.append, session=sp.POST,
                      session_end=POST_TIME + timedelta(hours=3))
        return code, json.loads((self.folder / "summary.json").read_text("utf-8"))

    def steps(self) -> list[dict]:
        return [json.loads(line) for line in
                (self.folder / "steps.jsonl").read_text("utf-8").splitlines()]


def fill_entry_and_close(world: World) -> None:
    for cid in world.working(Side.BUY, OrderType.LIMIT):
        world.broker.fill(cid, Decimal(1), world.ask)
    for cid in world.working(Side.SELL, OrderType.LIMIT):
        world.broker.fill(cid, Decimal(1), world.bid)


def near_sell_stops(world: World, order_type: OrderType) -> list[str]:
    """Working SELL stops one tick under the bid (the trigger test), never the far ones."""
    return [o.client_order_id for o in world.broker.open_orders()
            if o.side is Side.SELL and o.order_type is order_type and o.stop_price is not None
            and o.stop_price >= world.bid - Decimal("0.05")]


def fill_near_sell_stops(world: World, order_type: OrderType) -> None:
    """The market reaches a SELL stop one tick under the bid, never a far acceptance one."""
    for cid in near_sell_stops(world, order_type):
        world.broker.fill(cid, Decimal(1), world.bid - Decimal("0.02"))


def test_check_time_only_in_extended_sessions_with_room_left() -> None:
    assert sp.check_time(CFG, CALENDAR, POST_TIME)[0] == sp.POST
    pre = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)  # 05:00 ET
    assert sp.check_time(CFG, CALENDAR, pre) == (sp.PRE, CALENDAR.day_at(pre).regular_open)
    for refused in (datetime(2026, 11, 16, 16, 0, tzinfo=UTC),  # 11:00 ET, regular session
                    datetime(2026, 11, 17, 0, 50, tzinfo=UTC),  # 19:50 ET, 10 min left
                    datetime(2026, 11, 15, 22, 0, tzinfo=UTC)):  # Sunday
        with pytest.raises(ManualRefused):
            sp.check_time(CFG, CALENDAR, refused)


def test_answers_every_question_and_records_each_order_before_sending(tmp_path: Path) -> None:
    def market(world: World) -> None:
        fill_entry_and_close(world)
        fill_near_sell_stops(world, OrderType.STOP_LOSS)

    world = World(tmp_path, market)
    code, summary = world.run()
    assert code == sp.EXIT_ANSWERED
    assert summary["acceptance"] == {"stop-all": "accepted (SUBMITTED)",
                                     "stop-limit-all": "accepted (SUBMITTED)",
                                     "stop-core": "accepted (SUBMITTED)"}
    assert summary["entry"] == sp.FILLED
    assert summary["trigger-stop-all"].startswith(sp.TRIGGERED)
    assert summary["trigger-stop-limit-all"] == sp.NOT_TESTED  # nothing held any more
    assert summary["close"] == sp.CLOSED
    assert summary["broker_after"] == {"readable": True, "position": "0", "detail_says": "0",
                                       "working_probe_orders": []}
    intents = [s["client_order_id"] for s in world.steps() if s["step"] == "intent"]
    assert intents == [r.client_order_id for r in world.broker.sent]
    assert all(cid.startswith(CFG.orders.probe_client_order_id_prefix) for cid in intents)
    assert len(set(intents)) == len(intents)
    assert not world.broker.open_orders() and not world.broker.positions()
    far = world.broker.sent[0]
    assert far.stop_price == Decimal("12.02") and far.side is Side.BUY
    assert world.broker.sent[1].order_type is OrderType.STOP_LOSS_LIMIT
    assert world.broker.sent[2].session is TradingSession.REGULAR


def test_unfilled_entry_is_cancelled_and_nothing_is_triggered(tmp_path: Path) -> None:
    world = World(tmp_path)
    code, summary = world.run()
    assert code == sp.EXIT_ANSWERED
    assert summary["entry"] == sp.NOT_FILLED
    assert summary["sell-acceptance"] == dict.fromkeys(SELL_CASES, sp.NOT_TESTED)
    assert not _sells(world)
    assert summary["trigger-stop-all"] == sp.NOT_TESTED
    assert summary["close"] == sp.CLOSED
    assert not world.broker.open_orders()


def test_refused_stop_type_is_not_trigger_tested(tmp_path: Path) -> None:
    def market(world: World) -> None:
        fill_entry_and_close(world)
        fill_near_sell_stops(world, OrderType.STOP_LOSS_LIMIT)

    world = World(tmp_path, market)
    world.broker.script("refuse")  # the first order: BUY STOP_LOSS session ALL
    _, summary = world.run()
    assert summary["acceptance"]["stop-all"] == sp.REFUSED
    assert summary["trigger-stop-all"] == sp.NOT_TESTED
    assert summary["trigger-stop-limit-all"].startswith(sp.TRIGGERED)


def test_stop_that_keeps_working_below_its_price_is_reported(tmp_path: Path) -> None:
    def market(world: World) -> None:
        fill_entry_and_close(world)
        if near_sell_stops(world, OrderType.STOP_LOSS):
            world.bid, world.ask = Decimal("9.80"), Decimal("9.82")

    world = World(tmp_path, market)
    _, summary = world.run()
    assert summary["trigger-stop-all"] == sp.NOT_TRIGGERED_PRICE_PASSED
    assert summary["close"] == sp.CLOSED


def test_close_that_does_not_fill_asks_the_operator(tmp_path: Path) -> None:
    def market(world: World) -> None:
        for cid in world.working(Side.BUY, OrderType.LIMIT):
            world.broker.fill(cid, Decimal(1), world.ask)

    world = World(tmp_path, market)
    code, summary = world.run()
    assert code == sp.EXIT_OPERATOR
    assert summary["close"] == sp.NOT_CLOSED
    assert any(line.startswith("OPERATOR") for line in world.lines)


def test_refuses_on_an_account_that_is_not_flat(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.broker.holdings["XYZ"] = Position("XYZ", Decimal(5), Decimal(3))
    code, summary = world.run()
    assert code == sp.EXIT_ANSWERED
    assert "not flat" in summary["stopped"]
    assert world.broker.sent == []


def test_refuses_on_a_stale_quote(tmp_path: Path) -> None:
    world = World(tmp_path)
    # The quote stays at the old time: past the probe's own limit.
    world.at += timedelta(seconds=float(CFG.webull_probe.extended_max_quote_age_seconds) + 1)
    _, summary = world.run()
    assert "not live" in summary["stopped"]
    assert world.broker.sent == []


def test_order_body_and_row_of_a_stop_limit() -> None:
    request = OrderRequest("probe-x1", SYMBOL, Side.SELL, OrderType.STOP_LOSS_LIMIT,
                           Decimal(1), TimeInForce.DAY, TradingSession.EXTENDED,
                           limit_price=Decimal("9.80"), stop_price=Decimal("9.99"))
    body = build_order_body(request, CFG.broker.client_order_id_max_length)
    assert (body["order_type"], body["stop_price"], body["limit_price"],
            body["support_trading_session"]) == ("STOP_LOSS_LIMIT", "9.99", "9.80", "ALL")
    with pytest.raises(Refused):
        build_order_body(replace(request, limit_price=None),
                         CFG.broker.client_order_id_max_length)
    assert body["time_in_force"] == "DAY"
    for order_type, limit in ((OrderType.STOP_LOSS, None),
                              (OrderType.STOP_LOSS_LIMIT, Decimal("9.80"))):
        gtc = replace(request, order_type=order_type, limit_price=limit,
                      time_in_force=TimeInForce.GTC, session=TradingSession.REGULAR)
        body = build_order_body(gtc, CFG.broker.client_order_id_max_length)
        assert (body["time_in_force"], body["support_trading_session"]) == ("GTC", "CORE")
    row = read_order({"client_order_id": "probe-x1", "symbol": SYMBOL, "side": "SELL",
                      "order_type": "STOP_LOSS_LIMIT", "status": "SUBMITTED",
                      "total_quantity": "1", "filled_quantity": "0", "stop_price": "9.99",
                      "limit_price": "9.80"}, lambda _: True, "test")
    assert (row.order_type, row.stop_price, row.limit_price) == (
        OrderType.STOP_LOSS_LIMIT, Decimal("9.99"), Decimal("9.80"))


def test_a_probe_order_left_working_stops_everything_after_it(tmp_path: Path) -> None:
    world = World(tmp_path)

    def cancel_lost(client_order_id: str) -> None:
        raise OutcomeUnknown("scripted: the cancel never arrived")

    world.broker.cancel = cancel_lost  # type: ignore[method-assign]
    code, summary = world.run()
    assert code == sp.EXIT_OPERATOR
    assert "still SUBMITTED" in summary["unresolved"]
    assert summary["close"] == sp.NOT_SENT_UNRESOLVED
    assert summary["broker_after"]["working_probe_orders"] == ["probe-x2200001"]
    assert len(world.broker.sent) == 1  # nothing after the unresolved order


SELL_CASES = [name for name, *_ in sp.SELL_ACCEPTANCE_CASES]


def _sells(world: World) -> list[OrderRequest]:
    return [r for r in world.broker.sent if r.side is Side.SELL]


def test_a_sell_stop_whose_cancel_does_not_take_blocks_every_later_sell(tmp_path: Path) -> None:
    world = World(tmp_path, fill_entry_and_close)
    real_cancel = world.broker.cancel

    def cancel(client_order_id: str) -> None:
        order = world.broker.orders[client_order_id]
        if order.side is Side.SELL and order.order_type is not OrderType.LIMIT:
            return  # the broker says nothing and the stop keeps working
        real_cancel(client_order_id)

    world.broker.cancel = cancel  # type: ignore[method-assign]
    code, summary = world.run()
    assert code == sp.EXIT_OPERATOR
    assert len(_sells(world)) == 1  # one stop; no second stop and no close for the same share
    assert summary["close"] == sp.NOT_SENT_UNRESOLVED
    assert summary["broker_after"]["position"] == "1"


def test_a_sell_stop_detail_never_shows_blocks_every_later_sell(tmp_path: Path) -> None:
    world = World(tmp_path, fill_entry_and_close)
    real_detail = world.broker.order_detail

    def detail(client_order_id: str) -> OrderDetail:
        if world.broker.orders[client_order_id].side is Side.SELL:
            raise BrokerError("scripted: Detail read failed")
        return real_detail(client_order_id)

    world.broker.order_detail = detail  # type: ignore[method-assign]
    code, summary = world.run()
    assert code == sp.EXIT_OPERATOR
    assert "never shown" in summary["unresolved"]
    assert len(_sells(world)) == 1


def test_a_fill_detail_never_showed_stops_before_any_sell(tmp_path: Path) -> None:
    def market(world: World) -> None:
        # The broker holds a share that no Detail row of this run explains.
        if world.working(Side.BUY, OrderType.LIMIT) and SYMBOL not in world.broker.holdings:
            world.broker.add_foreign_position(SYMBOL, Decimal(1), world.ask)

    world = World(tmp_path, market)
    code, summary = world.run()
    assert code == sp.EXIT_OPERATOR
    assert "holds 1 ABCD, Detail of this run's orders says 0" in summary["unresolved"]
    assert _sells(world) == []


def test_positions_lagging_the_entry_fill_are_waited_for(tmp_path: Path) -> None:
    world = World(tmp_path, fill_entry_and_close)
    world.lag_positions(6)
    # no stop type, BUY or SELL: straight to the close
    world.broker.script("refuse", "refuse", "refuse", "ack", *["refuse"] * len(SELL_CASES))
    code, summary = world.run()
    assert summary["entry"] == sp.FILLED
    assert summary["sell-acceptance"] == dict.fromkeys(SELL_CASES, sp.REFUSED)
    assert [(r.order_type, r.quantity) for r in _sells(world)][-1] == (OrderType.LIMIT, 1)
    assert len(_sells(world)) == len(SELL_CASES) + 1  # the refused ones, the close
    assert summary["close"] == sp.CLOSED and code == sp.EXIT_ANSWERED


def test_positions_lagging_too_long_never_count_as_flat(tmp_path: Path) -> None:
    world = World(tmp_path, fill_entry_and_close)
    world.lag_positions(CFG.webull_probe.extended_position_agree_seconds + 30)
    world.broker.script("refuse", "refuse", "refuse")
    code, summary = world.run()
    assert code == sp.EXIT_OPERATOR
    assert "holds 0 ABCD, Detail of this run's orders says 1" in summary["unresolved"]
    assert _sells(world) == []  # never a SELL on a disagreement


def test_positions_lagging_a_triggered_stop_send_no_second_sell(tmp_path: Path) -> None:
    def market(world: World) -> None:
        fill_entry_and_close(world)
        fill_near_sell_stops(world, OrderType.STOP_LOSS)

    world = World(tmp_path, market)
    world.lag_positions(6)
    code, summary = world.run()
    assert summary["trigger-stop-all"].startswith(sp.TRIGGERED)
    assert summary["trigger-stop-limit-all"] == sp.NOT_TESTED
    *far, trigger = _sells(world)  # the far acceptance stops, then one trigger stop
    assert len(far) == len(SELL_CASES) and trigger.order_type is OrderType.STOP_LOSS
    assert trigger.time_in_force is TimeInForce.DAY
    assert code == sp.EXIT_ANSWERED


def test_a_quote_older_than_the_entry_rule_but_within_the_probe_limit_is_used(
        tmp_path: Path) -> None:
    world = World(tmp_path)
    old = float(CFG.risk.max_quote_age_seconds) + 1
    assert old < float(CFG.webull_probe.extended_max_quote_age_seconds)
    world.at += timedelta(seconds=old)  # thin after-hours: the quote has not changed
    _, summary = world.run()
    assert "not live" not in str(summary.get("stopped"))
    assert world.broker.sent  # the probe went ahead


def test_a_protective_sell_stop_limit_is_asked_while_holding_and_then_trigger_tested(
        tmp_path: Path) -> None:
    """The BUY stop-limit above the price is refused (as on 2026-11-16); the SELL one far under
    the bid is asked on its own, and once accepted its trigger is tested."""
    def market(world: World) -> None:
        fill_entry_and_close(world)
        fill_near_sell_stops(world, OrderType.STOP_LOSS_LIMIT)

    world = World(tmp_path, market)
    world.broker.script("refuse", "refuse", "refuse")  # every BUY acceptance stop
    code, summary = world.run()
    assert summary["sell-acceptance"] == dict.fromkeys(SELL_CASES, "accepted (SUBMITTED)")
    far = next(r for r in world.broker.sent if r.side is Side.SELL)
    assert far.order_type is OrderType.STOP_LOSS_LIMIT and far.session is TradingSession.EXTENDED
    assert far.stop_price == Decimal("8.00") and far.limit_price == Decimal("7.84")
    assert summary["trigger-stop-all"] == sp.NOT_TESTED
    assert summary["trigger-stop-limit-all"].startswith(sp.TRIGGERED)
    assert summary["close"] == sp.CLOSED and code == sp.EXIT_ANSWERED


def test_a_bid_that_leaves_no_room_for_the_sell_stop_is_refused_by_name(tmp_path: Path) -> None:
    world = World(tmp_path, fill_entry_and_close)
    world.bid, world.ask = Decimal("0.0001"), Decimal("0.0002")
    world._quote()
    code, summary = world.run()
    assert "leaves no room for a stop under it" in summary["stopped"]
    assert not [r for r in _sells(world) if r.order_type is OrderType.STOP_LOSS_LIMIT]
    assert summary["close"] == sp.CLOSED and code == sp.EXIT_ANSWERED


def test_the_gtc_sell_stops_are_asked_far_under_the_bid_and_cancelled(tmp_path: Path) -> None:
    world = World(tmp_path, fill_entry_and_close)
    world.broker.script("refuse", "refuse", "refuse")  # every BUY acceptance stop
    _, summary = world.run()
    gtc = [r for r in _sells(world) if r.time_in_force is TimeInForce.GTC]
    assert [(r.order_type, r.session) for r in gtc] == [
        (OrderType.STOP_LOSS, TradingSession.REGULAR),
        (OrderType.STOP_LOSS_LIMIT, TradingSession.REGULAR),
        (OrderType.STOP_LOSS_LIMIT, TradingSession.EXTENDED)]
    assert all(r.stop_price == Decimal("8.00") for r in gtc)
    assert [r.limit_price for r in gtc] == [None, Decimal("7.84"), Decimal("7.84")]
    intents = {s["case"]: s["time_in_force"] for s in world.steps() if s.get("step") == "intent"
               and s["case"].startswith("sell-")}
    assert intents == {f"sell-{name}": tif for name, _, _, tif in sp.SELL_ACCEPTANCE_CASES}
    assert summary["sell-acceptance"]["stop-gtc-core"] == "accepted (SUBMITTED)"
    assert summary["broker_after"]["working_probe_orders"] == []  # none left resting
