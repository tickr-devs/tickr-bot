"""Broker trade events as wake-ups (`Engine.wake_detail`): a hint that moves an order's Detail
read ahead of its turn, never a send and never a record of its own."""

from __future__ import annotations

from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr import config
from tickr.broker.fake import FakeBroker
from tickr.config import GateResult
from tickr.engine.core import DETAIL_WOKEN, Engine, Leg
from tickr.store import Store

ROOT = Path(__file__).resolve().parents[2]
CFG = config.load(ROOT / "config" / "bot.toml")
OPEN = GateResult(True, "test")
POLL = float(CFG.orders.detail_poll_seconds)
SYMBOLS = ("AAA", "BBB", "CCC")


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


def run(engine: Engine, steps: int = 1) -> None:
    for _ in range(steps):
        engine.clock.now += POLL
        engine.step()


def three_stops(store):
    """Three open trades, each with its stop verified; Detail reads counted from here."""
    broker = FakeBroker()
    run_id = store.start_run(environment="test", config_digest="d", strategy="s",
                             strategy_version="1", code_version="x")
    engine = Engine(store, broker, CFG, run_id, lambda: OPEN, clock=Clock())
    for symbol in SYMBOLS:
        trade = engine.open_trade(symbol, D(2), D(10), D("9.80"), D(1))
        entry = next(o for o in engine.orders(trade) if o.leg is Leg.ENTRY)
        broker.fill(entry.client_order_id, D(2), D(10))
        run(engine, 3)
    run(engine, 6)
    stops = [o for o in engine.live_orders() if o.leg is Leg.STOP]
    assert len(stops) == len(SYMBOLS)
    reads: list[str] = []
    real = broker.order_detail

    def counting(cid):
        reads.append(cid)
        return real(cid)

    broker.order_detail = counting
    return broker, engine, stops, reads


def test_a_woken_order_is_read_on_the_next_pass(store):
    broker, engine, stops, reads = three_stops(store)
    run(engine)
    # The order read most recently would wait for every other one before its next turn.
    latest = max(stops, key=lambda o: engine.order(o.client_order_id).last_detail_at or 0.0)
    assert reads[-1] == latest.client_order_id
    sent = len(broker.sent)
    engine.wake_detail(latest.client_order_id)
    run(engine)
    assert reads[-1] == latest.client_order_id
    assert len(broker.sent) == sent  # an event sends nothing
    rows = store.journal(DETAIL_WOKEN, key=latest.client_order_id)
    assert len(rows) == 1 and rows[0].body["event_age_seconds"] == POLL
    run(engine)  # the wake is spent: the queue goes back to its turns
    assert reads[-1] != latest.client_order_id


def test_reads_per_pass_stay_within_the_budget(store):
    _broker, engine, stops, reads = three_stops(store)
    for stop in stops:
        engine.wake_detail(stop.client_order_id)
    for _ in range(len(stops)):
        before = len(reads)
        run(engine)
        assert len(reads) - before <= CFG.orders.detail_reads_per_step
    assert set(reads) == {s.client_order_id for s in stops}
    assert len(store.journal(DETAIL_WOKEN)) == len(stops)


def test_an_id_that_is_not_a_live_order_of_ours_is_dropped(store):
    _broker, engine, _stops, reads = three_stops(store)
    engine.wake_detail("not-ours-1")
    run(engine)
    assert "not-ours-1" not in reads
    assert engine._woken == {}  # noqa: SLF001 - the hint is forgotten, not kept forever
    assert store.journal(DETAIL_WOKEN) == []


def test_an_order_named_before_every_pass_never_starves_the_others(store):
    _broker, engine, stops, reads = three_stops(store)
    named = stops[0].client_order_id
    passes = 40
    for _ in range(passes):
        engine.wake_detail(named)
        run(engine)
    counts = {s.client_order_id: reads.count(s.client_order_id) for s in stops}
    # The head start delays the others by at most event_wake_head_start_seconds per turn.
    turn = len(stops) * POLL + float(CFG.orders.event_wake_head_start_seconds)
    least = int(passes * POLL // turn) - 1
    assert all(counts[s.client_order_id] >= least > 0 for s in stops[1:]), counts
