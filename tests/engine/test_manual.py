from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
from baseline import env_keys_text

from tickr import cli, config
from tickr.broker.fake import FakeBroker
from tickr.calendar import NEW_YORK, SessionCalendar
from tickr.config import GateResult
from tickr.engine.core import Engine, Fence, Leg, TradeState
from tickr.engine.manual import ManualRefused, check_window, plan_probe, run_until_closed
from tickr.store import Store

ROOT = Path(__file__).resolve().parents[2]
CFG = config.load(ROOT / "config" / "bot.toml")
CAL = SessionCalendar.load((ROOT / CFG.session.calendar_file).parent)
MONDAY_11 = datetime(2026, 11, 16, 11, 0, tzinfo=NEW_YORK)


def test_plan_defaults():
    plan = plan_probe(CFG, "abc", D("20.00"))
    assert plan.symbol == "ABC" and plan.quantity == D(CFG.webull_probe.quantity)
    assert plan.stop_price == D("19.60")
    assert plan.planned_loss_usd == D("0.40")


@pytest.mark.parametrize("kwargs, match", [
    ({"limit_price": D("50.01")}, "at most"),
    ({"limit_price": D("10.001")}, "cents"),
    ({"limit_price": D("10"), "stop_price": D("10")}, "below the limit"),
    ({"limit_price": D("49"), "stop_price": D("40")}, "planned loss"),
    ({"limit_price": D("10"), "quantity": D(CFG.webull_probe.quantity + 1)}, "whole number"),
])
def test_plan_refusals(kwargs, match):
    with pytest.raises(ManualRefused, match=match):
        plan_probe(CFG, "ABC", **kwargs)


def test_window():
    flatten = check_window(CFG, CAL, MONDAY_11)
    assert flatten.hour == 15 and flatten.minute == 60 - CFG.session.flatten_minutes_before_close
    with pytest.raises(ManualRefused, match="probe window"):
        check_window(CFG, CAL, MONDAY_11.replace(hour=9, minute=45))
    with pytest.raises(ManualRefused, match="session"):
        check_window(CFG, CAL, datetime(2026, 11, 14, 11, 0, tzinfo=NEW_YORK))  # Saturday


class Market(FakeBroker):
    """Entry and exit orders fill one poll after they are placed (unless `fill_entries` off)."""

    fill_entries = True

    def tick(self) -> None:
        for cid, order in list(self.orders.items()):
            if order.state.terminal or order.order_type == "STOP_LOSS":
                continue
            if order.side == "BUY" and not self.fill_entries:
                continue
            self.fill(cid, order.quantity - order.filled_quantity, D(10))


def drive(engine, market, clock, **kwargs):
    def sleep(seconds):
        clock[0] += seconds
        market.tick()

    run_until_closed(engine, sleep=sleep, monotonic=lambda: clock[0],
                     now=lambda: MONDAY_11, interrupted=lambda: False, **kwargs)


def make(tmp_path, market):
    store = Store.open(tmp_path / "db.sqlite3", busy_timeout_seconds=0)
    return Engine(store, market, CFG, "manual01", lambda: GateResult(True, "t"))


def test_hold_then_exit(tmp_path):
    market = Market()
    engine = make(tmp_path, market)
    t = engine.open_trade("ABC", D(1), D(10), D("9.80"), D("0.2"))
    clock = [0.0]
    drive(engine, market, clock, flatten_at=None, hold_seconds=30)
    trade = engine.trade(t)
    assert trade.state is TradeState.CLOSED and trade.exit_requested == "hold-elapsed"
    assert [o.leg for o in engine.orders(t)] == [Leg.ENTRY, Leg.STOP, Leg.EXIT]
    assert market.positions() == []
    assert clock[0] >= 30


def test_unfilled_entry_is_cancelled(tmp_path):
    market = Market()
    market.fill_entries = False
    engine = make(tmp_path, market)
    t = engine.open_trade("ABC", D(1), D(10), D("9.80"), D("0.2"))
    clock = [0.0]
    drive(engine, market, clock, flatten_at=None, hold_seconds=30)
    trade = engine.trade(t)
    assert trade.state is TradeState.CLOSED
    assert trade.exit_requested == "entry-not-filled-in-time"
    assert [o.leg for o in engine.orders(t)] == [Leg.ENTRY]
    assert clock[0] >= CFG.webull_probe.entry_wait_seconds


def test_flatten_deadline(tmp_path):
    market = Market()
    engine = make(tmp_path, market)
    t = engine.open_trade("ABC", D(1), D(10), D("9.80"), D("0.2"))
    drive(engine, market, [0.0], flatten_at=MONDAY_11, hold_seconds=None)
    assert engine.trade(t).exit_requested == "session-flatten"


def copy_config(tmp_path) -> Path:
    (tmp_path / "config").mkdir()
    bot = tmp_path / "config" / "bot.toml"
    text = (ROOT / "config" / "bot.toml").read_text("utf-8")
    bot.write_text(env_keys_text(text), "utf-8")
    calendar_dir = tmp_path / Path(CFG.session.calendar_file).parent
    calendar_dir.mkdir(parents=True, exist_ok=True)
    for f in (ROOT / Path(CFG.session.calendar_file).parent).iterdir():
        (calendar_dir / f.name).write_bytes(f.read_bytes())
    return bot


def test_cli_trade_end_to_end(tmp_path, monkeypatch, capsys):
    bot = copy_config(tmp_path)
    market = Market()
    monkeypatch.setattr(cli, "BROKER_FACTORY", lambda cfg: market)
    monkeypatch.setattr(cli, "NOW", lambda: MONDAY_11)
    monkeypatch.setattr(cli, "SLEEP", lambda s: market.tick())
    monkeypatch.setattr(cli.time, "monotonic", iter(range(0, 10**6, 5)).__next__)

    assert cli.main(["--config", str(bot), "trade", "ABC", "--limit", "10.00"]) == 0
    out = capsys.readouterr().out
    assert "closed (hold-elapsed)" in out
    assert market.positions() == []

    market.fill_entries = False
    monkeypatch.setattr(cli, "NOW", lambda: MONDAY_11.replace(hour=16, minute=30))
    assert cli.main(["--config", str(bot), "trade", "ABC", "--limit", "10.00"]) == 3


def test_cli_trade_records_the_code_version_and_refuses_without_one(tmp_path, monkeypatch,
                                                                    capsys,
                                                                    code_version_in_environment):
    TEST_CODE_VERSION = code_version_in_environment  # noqa: N806 - the fixture's value

    bot = copy_config(tmp_path)
    market = Market()
    monkeypatch.setattr(cli, "BROKER_FACTORY", lambda cfg: market)
    monkeypatch.setattr(cli, "NOW", lambda: MONDAY_11)
    monkeypatch.setattr(cli, "SLEEP", lambda s: market.tick())
    monkeypatch.setattr(cli.time, "monotonic", iter(range(0, 10**6, 5)).__next__)
    assert cli.main(["--config", str(bot), "trade", "ABC", "--limit", "10.00"]) == 0
    database, _ = cli.data_paths(config.load(bot))
    store = Store.open(database, busy_timeout_seconds=0)
    (opened,) = store.journal("trade-opened")
    assert opened.body["code_version"] == TEST_CODE_VERSION
    assert store.run_code_version(opened.run_id) == TEST_CODE_VERSION
    runs = store.run_count()
    store.close()

    monkeypatch.delenv("TICKR_CODE_VERSION")
    assert cli.main(["--config", str(bot), "trade", "ABC", "--limit", "10.00"]) == 3
    assert "code version unknown" in capsys.readouterr().err
    store = Store.open(database, busy_timeout_seconds=0)
    assert store.run_count() == runs  # refused before a run was recorded
    store.close()


def test_cli_exit_closes_open_trade_after_restart(tmp_path, monkeypatch, capsys):
    bot = copy_config(tmp_path)
    cfg = config.load(bot)
    database, _ = cli.data_paths(cfg)
    market = Market()
    store = Store.open(database, busy_timeout_seconds=0)
    engine = Engine(store, market, cfg, "crashed1", lambda: GateResult(True, "t"))
    t = engine.open_trade("ABC", D(1), D(10), D("9.80"), D("0.2"))
    market.tick()
    engine.step()  # filled and stop placed, then the process "dies"
    store.close()

    monkeypatch.setattr(cli, "BROKER_FACTORY", lambda cfg: market)
    monkeypatch.setattr(cli, "SLEEP", lambda s: market.tick())
    monkeypatch.setattr(cli, "NOW", lambda: MONDAY_11)
    assert cli.main(["--config", str(bot), "exit"]) == 0
    assert f"trade {t} ABC: closed (operator-exit)" in capsys.readouterr().out
    assert market.positions() == []
    assert cli.main(["--config", str(bot), "clear-fence", "unprotected:t1"]) == 1


def test_cli_clear_fence_allows_entries_after_refused_stops(tmp_path, monkeypatch, capsys):
    """`tickr clear-fence stops-refused` clears it as the operator, once, and the trades in a
    row start again from none: the next refused stop alone does not block entries."""
    bot = copy_config(tmp_path)
    cfg = config.load(bot)
    database, _ = cli.data_paths(cfg)
    market = Market()

    def refuse(engine, trade_id):
        with engine.store.transaction():
            engine._failed_stop_row(Fence.STOP_REJECTED, trade_id, "refused")

    store = Store.open(database, busy_timeout_seconds=0)
    engine = Engine(store, market, cfg, "refused1", lambda: GateResult(True, "t"))
    for n in range(cfg.orders.stops_refused_trades_limit):
        refuse(engine, f"x{n}")
    assert str(Fence.STOPS_REFUSED) in engine.fences()
    store.close()

    monkeypatch.setattr(cli, "BROKER_FACTORY", lambda cfg: market)
    monkeypatch.setattr(cli, "SLEEP", lambda s: market.tick())
    monkeypatch.setattr(cli, "NOW", lambda: MONDAY_11)
    assert cli.main(["--config", str(bot), "clear-fence", "stops-refused"]) == 0
    assert "cleared stops-refused" in capsys.readouterr().out
    assert cli.main(["--config", str(bot), "clear-fence", "stops-refused"]) == 1

    store = Store.open(database, busy_timeout_seconds=0)
    engine = Engine(store, market, cfg, "refused2", lambda: GateResult(True, "t"))
    assert str(Fence.STOPS_REFUSED) not in engine.fences()
    assert [row.body for row in store.journal("fence-cleared", "stops-refused")] == [
        {"by": "operator"}]
    refuse(engine, "next")
    assert str(Fence.STOPS_REFUSED) not in engine.fences()
    store.close()


def test_cli_exit_closes_a_position_even_without_a_code_version(tmp_path, monkeypatch,
                                                               capsys):
    """Closing a position is never blocked by an unknown code version (only commands that can
    open a trade refuse); the run is recorded without one and the cause is printed."""
    bot = copy_config(tmp_path)
    cfg = config.load(bot)
    database, _ = cli.data_paths(cfg)
    market = Market()
    store = Store.open(database, busy_timeout_seconds=0)
    engine = Engine(store, market, cfg, "crashed3", lambda: GateResult(True, "t"))
    t = engine.open_trade("ABC", D(1), D(10), D("9.80"), D("0.2"))
    market.tick()
    engine.step()
    store.close()

    monkeypatch.delenv("TICKR_CODE_VERSION")
    monkeypatch.setattr(cli, "BROKER_FACTORY", lambda cfg: market)
    monkeypatch.setattr(cli, "SLEEP", lambda s: market.tick())
    monkeypatch.setattr(cli, "NOW", lambda: MONDAY_11)
    assert cli.main(["--config", str(bot), "exit"]) == 0
    out = capsys.readouterr()
    assert f"trade {t} ABC: closed (operator-exit)" in out.out
    assert "code version unknown" in out.err
    assert market.positions() == []
    store = Store.open(database, busy_timeout_seconds=0)
    (run,) = [r for r in store.query("SELECT run_id, code_version FROM runs")
              if r["run_id"] != "crashed3"]
    assert run["code_version"] == "-" and store.run_code_version(run["run_id"]) is None
    store.close()


@pytest.mark.parametrize(("hour", "minute", "closed"), [(15, 57, True), (17, 0, False)])
def test_resume_late_closes_only_before_the_close(tmp_path, monkeypatch, capsys, hour,
                                                  minute, closed):
    bot = copy_config(tmp_path)
    cfg = config.load(bot)
    database, _ = cli.data_paths(cfg)
    market = Market()
    store = Store.open(database, busy_timeout_seconds=0)
    engine = Engine(store, market, cfg, "crashed2", lambda: GateResult(True, "t"))
    t = engine.open_trade("ABC", D(1), D(10), D("9.80"), D("0.2"))
    market.tick()
    for _ in range(3):
        engine.step()
    store.close()
    monkeypatch.setattr(cli, "BROKER_FACTORY", lambda cfg: market)
    monkeypatch.setattr(cli, "SLEEP", lambda s: market.tick())
    monkeypatch.setattr(cli, "NOW", lambda: MONDAY_11.replace(hour=hour, minute=minute))
    if closed:  # after the flatten time, before the close: closes at once
        assert cli.main(["--config", str(bot), "resume"]) == 0
        assert f"trade {t} ABC: closed (session-flatten)" in capsys.readouterr().out
        assert market.positions() == []
        return
    # After the close no MARKET order is sent: the stop stays and the operator is told.
    assert cli.main(["--config", str(bot), "resume"]) == 4
    err = capsys.readouterr().err
    assert f"market-closed:{t}" in err and "Webull app" in err
    assert [o.order_type for o in market.orders.values() if not o.state.terminal] == [
        "STOP_LOSS"]
    assert not any(o.order_type == "MARKET" for o in market.orders.values())


def test_flatten_deadline_from_calendar():
    from dataclasses import replace as dc_replace

    from tickr.engine.manual import flatten_deadline, operator_flatten_deadline
    from tickr.risk.timers import WindowKind, flatten_times

    late = MONDAY_11.replace(hour=15, minute=59)
    saturday = datetime(2026, 11, 14, 11, 0, tzinfo=NEW_YORK)
    # The operator commands' engine cannot hand a trade over at 16:00: the regular flatten.
    assert operator_flatten_deadline(CFG, CAL, MONDAY_11) > MONDAY_11
    assert operator_flatten_deadline(CFG, CAL, late) == late
    assert operator_flatten_deadline(CFG, CAL, saturday) == saturday
    # The bot's timer: carried across sessions into the enabled post-market, its flatten.
    last = flatten_times(CAL.day_at(late), CFG.session)[WindowKind.POST]
    assert flatten_deadline(CFG, CAL, late) == last > late
    assert flatten_deadline(CFG, CAL, saturday) == saturday
    regular = dc_replace(CFG, session=dc_replace(CFG.session, premarket_enabled=False,
                                                 postmarket_enabled=False))
    assert flatten_deadline(regular, CAL, late) == late


def test_refused_close_never_loops(tmp_path):
    market = Market()
    engine = make(tmp_path, market)
    t = engine.open_trade("ABC", D(1), D(10), D("9.80"), D("0.2"))
    clock = [0.0]
    sends = []
    real_place = market.place

    def place(request):
        sends.append(request.order_type)
        if request.order_type == "MARKET":
            from tickr.broker.base import Refused
            raise Refused("CLOSED", "refused at the session edge")
        return real_place(request)

    market.place = place

    def sleep(seconds):
        clock[0] += seconds
        market.tick()

    waiting = run_until_closed(engine, sleep=sleep, monotonic=lambda: clock[0],
                               now=lambda: MONDAY_11, interrupted=lambda: True,
                               flatten_at=None, hold_seconds=None)
    assert waiting == [t]
    assert sends.count("MARKET") == 1
    stops = [o for o in market.open_orders() if o.order_type == "STOP_LOSS"]
    assert sum(o.quantity for o in stops) == D(1)


def test_a_close_that_did_not_fill_waits_for_the_operator_never_loops(tmp_path):
    """A halt: the close never fills; once the operator cancels it in the app the stop is back
    and the manual run returns, with one close sent."""
    clock = [0.0]

    class Halted(Market):
        engine: Engine

        def tick(self) -> None:
            for cid, order in list(self.orders.items()):
                if order.state.terminal or order.order_type == "STOP_LOSS":
                    continue
                if order.side == "BUY":
                    self.fill(cid, order.quantity, D(10))
                elif f"{Fence.EXIT_NOT_FILLED}:t1" in self.engine.fences():
                    self.cancel(cid)  # the operator cancels the stuck close in the app

    market = Halted()
    start = MONDAY_11.astimezone(UTC)
    store = Store.open(tmp_path / "db.sqlite3", busy_timeout_seconds=0,
                       now=lambda: start + timedelta(seconds=clock[0]))
    engine = Engine(store, market, CFG, "manual01", lambda: GateResult(True, "t"),
                    clock=lambda: clock[0])
    market.engine = engine
    t = engine.open_trade("ABC", D(1), D(10), D("9.80"), D("0.2"))

    def sleep(seconds):
        clock[0] += seconds
        market.tick()

    waiting = run_until_closed(engine, sleep=sleep, monotonic=lambda: clock[0],
                               now=lambda: MONDAY_11, interrupted=lambda: True,
                               flatten_at=None, hold_seconds=None)
    assert waiting == [t]
    assert [r.order_type for r in market.sent].count("MARKET") == 1
    stops = [o for o in market.open_orders() if o.order_type == "STOP_LOSS"]
    assert sum(o.quantity for o in stops) == D(1)


def test_default_stop_is_derived_from_the_fill(tmp_path):
    market = Market()
    engine = make(tmp_path, market)
    plan = plan_probe(CFG, "ABC", D("10.50"))
    t = engine.open_trade(plan.symbol, plan.quantity, plan.limit_price, plan.stop_price,
                          plan.planned_loss_usd, CFG.webull_probe.stop_percent_below_fill)
    market.fill(engine.orders(t)[0].client_order_id, D(1), D("10.00"))  # filled below limit
    for _ in range(2):
        engine.step()
    (stop,) = [o for o in engine.orders(t) if o.leg is Leg.STOP]
    assert stop.stop_price == D("9.80")  # 2 % below the 10.00 fill, not below the 10.50 limit
    assert plan.stop_price == D("10.29")


def test_operator_fences_are_reported_once(tmp_path):
    from tickr.broker.base import Refused

    market = Market()
    clock = [0.0]
    store = Store.open(tmp_path / "db.sqlite3", busy_timeout_seconds=0)
    engine = Engine(store, market, CFG, "manual01", lambda: GateResult(True, "t"),
                    clock=lambda: clock[0])
    engine.open_trade("ABC", D(1), D(10), D("9.80"), D("0.2"))
    real_place = market.place

    def place(request):
        if request.order_type in ("MARKET", "STOP_LOSS"):
            raise Refused("CLOSED", "refused")
        return real_place(request)

    market.place = place
    lines = []

    class Done(Exception):
        pass

    def sleep(seconds):
        clock[0] += seconds
        market.tick()
        if clock[0] > 600:
            raise Done

    with pytest.raises(Done):  # unprotected and unclosable: never "waiting", never closed
        run_until_closed(engine, sleep=sleep, monotonic=lambda: clock[0],
                         now=lambda: MONDAY_11, interrupted=lambda: False, flatten_at=None,
                         hold_seconds=None, notify=lines.append)
    names = [line.split(": ")[1] for line in lines]
    assert any(n.startswith("stop-rejected:") for n in names)
    assert any(n.startswith("exit-refused:") for n in names)
    assert len(names) == len(set(names))
