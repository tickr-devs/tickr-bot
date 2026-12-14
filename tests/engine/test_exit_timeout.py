"""A closing order not filled within [orders] max_exit_seconds: operator fence and alert,
nothing resent or added."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr import config
from tickr.broker.fake import FakeBroker
from tickr.config import GateResult
from tickr.engine.core import CLEARED_BY_CLOSE, OPERATOR_FENCES, Engine, Fence, Leg, TradeState
from tickr.runtime.alerts import Alerter, AlertKind
from tickr.runtime.watch import ALERT, Watch
from tickr.store import Store
from tickr.types import OrderType

ROOT = Path(__file__).resolve().parents[2]
CFG = config.load(ROOT / "config" / "bot.toml")
POLL = float(CFG.orders.detail_poll_seconds)
LIMIT = float(CFG.orders.max_exit_seconds)


class Recorder:
    def __init__(self) -> None:
        self.shown: list[tuple[str, str]] = []

    def notify(self, title: str, text: str) -> None:
        self.shown.append((title, text))


class Rig:
    """Engine and store on one clock; market sells never fill unless a test fills them."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.broker = FakeBroker()
        self.epoch = 1_000_000.0
        self.open()

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.epoch, UTC)

    def open(self) -> None:
        """A (re)start on the same database and broker."""
        self.store = Store.open(self.tmp_path / "db.sqlite3", busy_timeout_seconds=0,
                                now=self.now)
        self.engine = Engine(self.store, self.broker, replace(CFG, root=self.tmp_path),
                             "exit0001", lambda: GateResult(True, "t"),
                             clock=lambda: self.epoch)
        self.notifier = Recorder()
        self.watch = Watch(self.engine, self.engine.config,
                           Alerter(CFG.alerts, "Tickr test", self.notifier, self.now),
                           self.now)

    def run(self, steps: int = 1) -> None:
        for _ in range(steps):
            self.epoch += POLL
            self.engine.step()
            self.watch.check()

    def position(self) -> str:
        """Two shares filled, stop verified, then an exit asked and its close sent."""
        self.engine.recover()
        t = self.engine.open_trade("ABC", D(2), D(10), D("9.80"), D(1))
        self.broker.fill(self.cid(t, Leg.ENTRY), D(2), D(10))
        self.run(3)
        self.engine.request_exit(t, "test")
        self.run(1)  # stops cancelled at once (fake), close sent
        self.run(1)
        assert self.closes() and not self.stops_working()
        return t

    def cid(self, trade_id: str, leg: Leg) -> str:
        return [o for o in self.engine.orders(trade_id) if o.leg is leg][-1].client_order_id

    def closes(self) -> list[str]:
        return [r.client_order_id for r in self.broker.sent if r.order_type == OrderType.MARKET]

    def stops_working(self) -> D:
        return sum((o.quantity - o.filled_quantity for o in self.broker.open_orders()
                    if o.order_type == OrderType.STOP_LOSS), D(0))

    def fenced(self, trade_id: str) -> bool:
        return f"{Fence.EXIT_NOT_FILLED}:{trade_id}" in self.engine.fences()

    def steps_until(self, seconds: float) -> int:
        return int(seconds // POLL) + 1


def test_a_close_not_filled_in_time_fences_alerts_and_sends_nothing_more(tmp_path):
    rig = Rig(tmp_path)
    t = rig.position()
    sent, state = len(rig.broker.sent), rig.broker.orders[rig.closes()[0]].state
    while not rig.fenced(t):
        assert rig.epoch - 1_000_000.0 < 60 + LIMIT * 2  # it does come
        rig.run(1)
    attempted = rig.store.journal("order-attempted", rig.closes()[0])[0].at_utc
    assert rig.now() - datetime.fromisoformat(attempted) >= timedelta(seconds=LIMIT)
    assert rig.now() - datetime.fromisoformat(attempted) < timedelta(seconds=LIMIT + POLL)
    rig.run(10)
    assert len(rig.broker.sent) == sent  # never resent, nothing else placed
    assert rig.broker.orders[rig.closes()[0]].state is state  # never cancelled
    assert Fence.EXIT_NOT_FILLED in OPERATOR_FENCES
    kinds = [r.body["kind"] for r in rig.store.journal(ALERT)]
    assert kinds.count(AlertKind.EXIT_NOT_FILLED) == 1  # once while it stays set
    # The shares a working close sells are not owed a stop: the stuck close is the one alert.
    assert kinds == [AlertKind.EXIT_NOT_FILLED]
    (cause,) = [c for n, c in rig.engine.fences().items() if n.startswith("exit-not-filled")]
    assert rig.closes()[0] in cause and "nothing more is sent" in cause


def test_a_close_filled_in_time_sets_no_fence(tmp_path):
    rig = Rig(tmp_path)
    t = rig.position()
    rig.epoch += LIMIT - 2 * POLL
    rig.broker.fill(rig.closes()[0], D(2), D("10.10"))
    rig.run(3)
    assert rig.engine.trade(t).state is TradeState.CLOSED
    assert not rig.fenced(t) and rig.store.journal(ALERT) == []


def test_a_partly_filled_close_is_still_not_filled(tmp_path):
    rig = Rig(tmp_path)
    t = rig.position()
    rig.broker.fill(rig.closes()[0], D(1), D("10.10"))
    rig.run(rig.steps_until(LIMIT))
    assert rig.fenced(t)
    assert "filled 1" in rig.engine.fences()[f"{Fence.EXIT_NOT_FILLED}:{t}"]


def test_after_a_stuck_close_ends_the_stop_is_back_and_no_close_until_the_operator(tmp_path):
    rig = Rig(tmp_path)
    t = rig.position()
    rig.run(rig.steps_until(LIMIT))
    assert rig.fenced(t)
    rig.broker.cancel(rig.closes()[0])  # the operator cancels it in the Webull app
    rig.run(4)
    assert rig.stops_working() == D(2)  # what is held is protected again
    assert len(rig.closes()) == 1  # no second close
    assert rig.engine.clear_operator_fence(f"{Fence.EXIT_NOT_FILLED}:{t}")
    rig.run(3)
    assert len(rig.closes()) == 2  # the operator looked: one new close
    rig.broker.fill(rig.closes()[1], D(2), D("10.10"))
    rig.run(3)
    assert rig.engine.trade(t).state is TradeState.CLOSED


def test_the_limit_counts_from_the_journaled_send_across_a_restart(tmp_path):
    rig = Rig(tmp_path)
    t = rig.position()
    rig.store.close()
    rig.epoch += LIMIT  # the bot was down meanwhile
    rig.open()
    rig.engine.recover()
    rig.watch.check()
    assert rig.fenced(t)
    assert len(rig.closes()) == 1


def test_a_late_fill_closes_the_trade_and_clears_the_fence_so_entries_resume(tmp_path):
    """The fence waits on a close that may still sell; once Detail shows it filled and the
    positions read holds nothing, the trade is closed and entries are no longer blocked."""
    rig = Rig(tmp_path)
    t = rig.position()
    rig.run(rig.steps_until(LIMIT))
    assert rig.fenced(t) and rig.engine.entry_fences("XYZ")
    kinds = [r.body["kind"] for r in rig.store.journal(ALERT)]
    assert AlertKind.EXIT_NOT_FILLED in kinds  # the owner was told while it waited
    rig.broker.fill(rig.closes()[0], D(2), D("10.10"))
    rig.run(3)
    assert rig.engine.trade(t).state is TradeState.CLOSED
    assert not rig.fenced(t)
    assert rig.store.journal("fence-cleared", f"{Fence.EXIT_NOT_FILLED}:{t}")
    assert rig.engine.entry_fences("XYZ") == {}
    assert len(rig.closes()) == 1  # still never resent


def test_a_stuck_close_with_shares_still_held_keeps_the_fence(tmp_path):
    rig = Rig(tmp_path)
    t = rig.position()
    rig.run(rig.steps_until(LIMIT))
    rig.broker.cancel(rig.closes()[0])  # ended unfilled: the shares are still held
    rig.run(6)
    assert rig.engine.trade(t).state is not TradeState.CLOSED
    assert rig.fenced(t)  # only the operator, or a close of the trade, clears it


def test_a_slow_planned_close_raises_no_unprotected_alert(tmp_path):
    """The teardown cancels the stop just before the close: while that close works and is
    within max_exit_seconds, nothing alerts and no unprotected fence is set."""
    rig = Rig(tmp_path)
    t = rig.position()
    while rig.now() - datetime.fromisoformat(
            rig.store.journal("order-attempted", rig.closes()[0])[0].at_utc) < timedelta(
            seconds=LIMIT - 2 * POLL):
        rig.run(1)
        assert f"{Fence.UNPROTECTED}:{t}" not in rig.engine.fences()
        # No new entry while the shares are without a stop: the closing fence blocks.
        assert f"{Fence.CLOSING}:{t}" in rig.engine.entry_fences("XYZ")
    rig.broker.fill(rig.closes()[0], D(2), D("10.10"))
    rig.run(3)
    assert rig.engine.trade(t).state is TradeState.CLOSED
    assert rig.store.journal(ALERT) == []
    assert f"{Fence.CLOSING}:{t}" not in rig.engine.fences()


def test_a_stuck_close_that_ended_alerts_unprotected_until_its_stop_is_back(tmp_path):
    """Shares nothing sells are owed a stop again: once the stuck close ended, the
    unprotected fence returns until the stop is verified."""
    rig = Rig(tmp_path)
    t = rig.position()
    rig.run(rig.steps_until(LIMIT))
    rig.broker.cancel(rig.closes()[0])
    seen = False
    for _ in range(6):
        rig.run(1)
        seen = seen or f"{Fence.UNPROTECTED}:{t}" in rig.engine.fences()
    assert seen
    assert rig.stops_working() == D(2)
    assert f"{Fence.UNPROTECTED}:{t}" not in rig.engine.fences()


@pytest.mark.parametrize("fence", CLEARED_BY_CLOSE)
def test_a_start_clears_the_fence_of_a_trade_closed_before_it_cleared_itself(tmp_path, fence):
    """A database where the trade closed while its fence stayed (the close path of an
    earlier version): the next start clears it, journals it and sends nothing."""
    rig = Rig(tmp_path)
    t = rig.position()
    rig.run(rig.steps_until(LIMIT))
    rig.broker.fill(rig.closes()[0], D(2), D("10.10"))
    rig.run(3)
    assert rig.engine.trade(t).state is TradeState.CLOSED
    name = f"{fence}:{t}"
    with rig.store.transaction():  # as an earlier version left it
        rig.store.execute("INSERT INTO fences(name, cause, set_at, set_at_epoch) "
                          "VALUES (?, 'stale', '2026-12-04T00:00:00+00:00', 0)", (name,))
    sent = len(rig.broker.sent)
    cleared = len(rig.store.journal("fence-cleared", name))
    rig.store.close()
    rig.open()
    rig.engine.recover()
    assert name not in rig.engine.fences()
    assert len(rig.store.journal("fence-cleared", name)) == cleared + 1
    assert rig.engine.entry_fences("XYZ") == {}
    assert len(rig.broker.sent) == sent


def test_a_start_keeps_the_fence_of_a_trade_still_open(tmp_path):
    rig = Rig(tmp_path)
    t = rig.position()
    rig.run(rig.steps_until(LIMIT))
    rig.store.close()
    rig.open()
    rig.engine.recover()
    assert rig.fenced(t)
