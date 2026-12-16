"""The operator path for open trades the broker's traded account no longer has
(`Engine.close_gone`, `tickr close-gone`): a paper account's reset gives the account a new id
that holds neither the positions nor their orders or history."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal as D

import pytest

from tickr import cli, config
from tickr.broker.fake import FakeBroker
from tickr.engine.core import GONE_CLOSED, ORDER_RESOLVED, Engine, Leg, TradeState
from tickr.runtime.entries import realized_loss_today
from tickr.store import Store

from .test_engine import CFG, OPEN, Clock, enter, legs, run
from .test_manual import MONDAY_11, copy_config


@pytest.fixture
def store(tmp_path):
    s = Store.open(tmp_path / "db.sqlite3", busy_timeout_seconds=0)
    yield s
    s.close()


def held_then_reset(store, environment: str = "test") -> tuple[FakeBroker, Engine, str]:
    """A filled trade with its broker stop working, then an account reset: the account now
    knows neither the shares nor any order."""
    b = FakeBroker()
    run_id = store.start_run(environment=environment, config_digest="d", strategy="s",
                             strategy_version="1", code_version="x")
    e = Engine(store, b, CFG, run_id, lambda: OPEN, clock=Clock())
    t = enter(e, "2")
    b.fill(legs(e, t, Leg.ENTRY)[0].client_order_id, D(2), D(10))
    run(e, 4)
    assert [o for o in legs(e, t, Leg.STOP) if o.live]
    b.before_reset = dict(b.orders)  # type: ignore[attr-defined]
    b.holdings.clear()
    b.orders.clear()
    run(e, 6)
    assert e.trade(t).state is not TradeState.CLOSED
    assert any(name.endswith(f":{t}") for name in e.fences())
    return b, e, t


def test_a_trade_gone_with_the_reset_closes_and_its_fences_clear(store):
    b, e, t = held_then_reset(store)
    stop = [o for o in legs(e, t, Leg.STOP) if o.live]
    sent = len(b.sent)
    assert e.close_gone(t) is None
    assert e.trade(t).state is TradeState.CLOSED
    (row,) = store.query("SELECT close_cause FROM trades WHERE trade_id = ?", (t,))
    assert row["close_cause"] == GONE_CLOSED
    assert not [name for name in e.fences()
                if name.endswith(f":{t}") or any(o.client_order_id in name for o in stop)]
    assert all(not o.live for o in e.orders(t))
    assert [r.key for r in store.journal(ORDER_RESOLVED)] == [o.client_order_id for o in stop]
    assert len(b.sent) == sent  # nothing is sent
    assert realized_loss_today(e, datetime.now(UTC)) is None  # a resolved order: money unknown


def test_a_trade_with_no_live_order_keeps_the_day_s_money_known(store):
    b, e, t = held_then_reset(store)
    with store.transaction():  # its stop already ended in our records
        store.execute("UPDATE orders SET broker_state = 'CANCELLED' WHERE trade_id = ? "
                      "AND leg = ?", (t, Leg.STOP))
    assert not [o for o in e.orders(t) if o.live]
    assert e.close_gone(t) is None
    assert e.trade(t).state is TradeState.CLOSED
    assert realized_loss_today(e, datetime.now(UTC)) == D(0)


def test_refused_while_the_account_holds_the_symbol_or_an_order_in_it(store):
    b, e, t = held_then_reset(store)
    b.add_foreign_position("ABC", D(2), D(10))
    assert "holds 2 ABC" in (e.close_gone(t) or "")
    del b.holdings["ABC"]
    (row,) = [o for o in b.before_reset.values() if not o.state.terminal]  # type: ignore[attr-defined]
    b.orders["other-1"] = replace(row, client_order_id="other-1")
    assert "cancel them" in (e.close_gone(t) or "")
    assert e.trade(t).state is not TradeState.CLOSED


def test_refused_when_detail_describes_a_live_order(store):
    """No reset: the stop still works at the broker, so the trade is the bot's to settle."""
    b = FakeBroker()
    run_id = store.start_run(environment="test", config_digest="d", strategy="s",
                             strategy_version="1", code_version="x")
    e = Engine(store, b, CFG, run_id, lambda: OPEN, clock=Clock())
    t = enter(e, "2")
    b.fill(legs(e, t, Leg.ENTRY)[0].client_order_id, D(2), D(10))
    run(e, 4)
    del b.holdings["ABC"]
    assert "Detail describes it" in (e.close_gone(t) or "")
    assert e.trade(t).state is not TradeState.CLOSED


def test_refused_for_a_trade_not_ours_or_closed(store):
    b, e, t = held_then_reset(store)
    assert "not a trade of ours" in (e.close_gone("t999") or "")
    assert e.close_gone(t) is None
    assert "already closed" in (e.close_gone(t) or "")


def test_cli_close_gone_with_the_bot_stopped(tmp_path, monkeypatch, capsys):
    bot = copy_config(tmp_path)
    cfg = config.load(bot)
    database, _ = cli.data_paths(cfg)
    s = Store.open(database, busy_timeout_seconds=0)
    b, e, t = held_then_reset(s, cfg.environment_name)
    s.close()
    monkeypatch.setattr(cli, "BROKER_FACTORY", lambda cfg: b)
    monkeypatch.setattr(cli, "NOW", lambda: MONDAY_11)
    b.add_foreign_position("ABC", D(2), D(10))
    assert cli.main(["--config", str(bot), "close-gone", t, "t999"]) == 1
    err = capsys.readouterr().err
    assert f"refused {t}: the broker holds 2 ABC" in err and "refused t999" in err
    del b.holdings["ABC"]
    assert cli.main(["--config", str(bot), "close-gone", t]) == 0
    assert f"closed {t} as {GONE_CLOSED}" in capsys.readouterr().out
