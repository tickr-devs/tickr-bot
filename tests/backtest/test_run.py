"""Gainer gate and an end-to-end backtest run over generated bars."""

from __future__ import annotations

import csv
import json
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from tickr.backtest.errors import BacktestError
from tickr.backtest.gate import RULE_GAINER, RULE_POOL, RULE_PREVIOUS, GainerGate
from tickr.backtest.replay.clock import calendar_clock
from tickr.backtest.replay.settings import load_settings as load_replay
from tickr.backtest.report import bootstrap_interval, bot_view, price_bucket, stats
from tickr.backtest.run import last_sessions, run_backtest
from tickr.backtest.settings import load_settings
from tickr.calendar import SessionCalendar, ny_date_of
from tickr.strategy.base import Decision, SymbolContext, Verdict
from tickr.strategy.price_action_v1 import dollar_volume_check
from tickr.types import Bar

from .helpers import ROOT, calendar, cfg, flat_bars, minute, write_strategy_day

PRIOR = [date(2026, 11, d) for d in (6, 9, 10, 11, 12)]
TODAY = date(2026, 11, 13)
CLOCK = calendar_clock(calendar(), replace(cfg().session, postmarket_enabled=True))
SETTINGS = replace(load_settings(ROOT / "config" / "backtest.toml"), workers=1)


def _replay_settings():
    return load_replay(ROOT / "config" / "replay.toml", cfg().market_data.history_sessions)


class Spy:
    name, version = "spy", "1"

    def __init__(self, floor: Decimal = Decimal(5_000_000)):
        self.asked = 0
        self.floor = floor

    def session_liquidity(self, session_bars):
        return (dollar_volume_check(session_bars, self.floor),)

    def evaluate(self, context):
        self.asked += 1
        return Decision(self.name, self.version, context.symbol, Verdict.WATCH, ())


def rising(symbol: str, start: str, step: str, count: int, volume: str,
           day: date = TODAY) -> list[Bar]:
    bars, price = [], Decimal(start)
    for i in range(count):
        close = price + Decimal(step)
        bars.append(Bar(symbol, minute(day, i), price, close + Decimal("0.05"),
                        price - Decimal("0.05"), close, Decimal(volume)))
        price = close
    return bars


def context(bars, prior):
    return SymbolContext("ABCD", tuple(bars), tuple(tuple(p) for p in prior),
                         session_open=minute(ny_date_of(bars[-1].start), 0))


def test_gate_asks_the_strategy_only_from_the_gainer_minute():
    prior = [flat_bars("ABCD", d, "20") for d in PRIOR]
    today = rising("ABCD", "20", "0.30", 10, "300000")  # +5% is 21.00: reached on bar 3
    spy = Spy()
    gate = GainerGate(spy, [("ABCD", TODAY)], Decimal(5), CLOCK)
    verdicts = [gate.evaluate(context(today[: i + 1], prior)) for i in range(10)]
    assert [d.checks[0].rule for d in verdicts[:3]] == [RULE_GAINER] * 3
    assert all(d.verdict is Verdict.WATCH for d in verdicts[3:]) and spy.asked == 7
    assert verdicts[0].strategy == "spy"
    other_day = GainerGate(spy, [("ABCD", PRIOR[-1])], Decimal(5), CLOCK)
    assert other_day.evaluate(context(today, prior)).checks[0].rule == RULE_POOL


def test_gate_measures_the_post_market_from_the_day_s_own_close():
    """The bot's post-market list ranks by the change from today's regular close."""
    prior = [flat_bars("ABCD", d) for d in PRIOR]
    spy = Spy()
    gate = GainerGate(spy, [("ABCD", TODAY)], Decimal(5), CLOCK)
    regular = rising("ABCD", "10.00", "0.10", 10, "1000000")  # closes at 11.00, up 10%
    for i in range(len(regular)):
        gate.evaluate(context(regular[:i + 1], prior))
    asked = spy.asked

    evening = [replace(regular[-1], start=minute(TODAY, 400 + i), open=close, high=close,
                       low=close, close=close)
               for i, close in enumerate((Decimal("11.10"), Decimal("11.60")))]

    def at(count):
        return replace(context(evening[:count], prior), extended=True,
                       session_open=minute(TODAY, 390))

    assert gate.evaluate(at(1)).checks[0].rule == RULE_GAINER  # up 11% on the day, 1% since
    assert spy.asked == asked
    gate.evaluate(at(2))
    assert spy.asked == asked + 1

    # Without a regular bar of the day there is no base: refused, never the day before's close.
    blind = GainerGate(spy, [("ABCD", TODAY)], Decimal(5), CLOCK)
    (check,) = blind.evaluate(at(2)).checks
    assert (check.rule, check.note) == (RULE_PREVIOUS, "no regular close of the day")
    assert spy.asked == asked + 1


def test_gate_waits_for_the_dollar_volume_floor():
    prior = [flat_bars("ABCD", d, "20") for d in PRIOR]
    today = rising("ABCD", "20", "0.30", 10, "1000")  # up 15% but tiny volume
    gate = GainerGate(Spy(), [("ABCD", TODAY)], Decimal(5), CLOCK)
    assert gate.evaluate(context(today, prior)).verdict is Verdict.IGNORE
    # The floor is the strategy's own: a strategy with a lower one is asked.
    low = Spy(Decimal(1000))
    assert GainerGate(low, [("ABCD", TODAY)], Decimal(5), CLOCK).evaluate(
        context(today, prior)).verdict is Verdict.WATCH and low.asked == 1


def test_stats_interval_and_buckets():
    r = [Decimal(x) for x in ("1", "-1", "2", "-1")]
    s = stats(r)
    assert s["mean_r"] == Decimal("0.25") and s["profit_factor"] == Decimal("1.5")
    low, high = bootstrap_interval([r[:2], r[2:]], 500, 1, Decimal(95))
    assert low <= Decimal("0.25") <= high
    # One day per resample unit: two days give at most three distinct means.
    assert bootstrap_interval([r], 500, 1, Decimal(95)) is None


def test_holdout_start_is_the_last_share_of_sessions():
    from tickr.backtest.report import holdout_start

    days = [date(2026, 11, d) for d in (2, 3, 4, 5, 6, 9)]
    assert holdout_start(days, Decimal(50)) == date(2026, 11, 5)
    assert holdout_start(days, Decimal(33)) == date(2026, 11, 9)
    edges = (Decimal(5), Decimal(20))
    assert [price_bucket(Decimal(p), edges) for p in ("1", "5", "25")] == ["<5", "5-20", ">=20"]


STRATEGY = ("tickr.strategy.price_action_v1",
            ROOT / "strategies" / "price-action-v1" / "strategy.toml")


def history_of(symbol: str, days: list[date] = PRIOR) -> list[Bar]:
    return [b for d in days for b in flat_bars(symbol, d, "20", "3000")]


def riser(symbol: str, day: date = TODAY) -> list[Bar]:
    return rising(symbol, "20", "0.30", 30, "300000", day)


def rows(path) -> list[dict[str, str]]:
    with open(path) as handle:
        return list(csv.DictReader(handle))


def test_run_end_to_end(tmp_path):
    out, results = tmp_path / "data", tmp_path / "results"
    collapse = [Bar("ABCD", minute(TODAY, 30 + i), Decimal(29), Decimal(29), Decimal(15),
                    Decimal(15), Decimal(30000)) for i in range(5)]
    write_strategy_day(out, TODAY, {
        "ABCD": history_of("ABCD") + riser("ABCD") + collapse,
        "GAP": history_of("GAP", PRIOR[:-1]) + riser("GAP"),  # one session before it is missing
        "FELL": history_of("FELL") + flat_bars("FELL", TODAY, "15")})  # kept in the file as a loser
    run_backtest(cfg(), SETTINGS, _replay_settings(), out, results, *STRATEGY)
    trades = rows(results / "trades.csv")
    assert trades and trades[0]["symbol"] == "ABCD" and trades[0]["quantity"]
    assert rows(results / "skipped.csv") == [{
        "symbol": "GAP", "session_date": TODAY.isoformat(),
        "cause": f"SESSION_WITHOUT_BARS: {PRIOR[-1].isoformat()}"}]
    report = json.loads((results / "report.json").read_text())
    assert report["label"] == "simulated" and report["bot"]["trades"] == len(trades)
    assert report["pool"]["symbol_days"] == 2 and report["pool"]["replayed_symbol_days"] == 1
    assert (results / "report.md").read_text().startswith("# SIMULATED backtest")


def test_two_days_in_processes_of_their_own_give_the_same_as_one_worker(tmp_path):
    out = tmp_path / "data"
    earlier = [date(2026, 11, 5), *PRIOR[:-1]]
    write_strategy_day(out, PRIOR[-1], {"ABCD": history_of("ABCD", earlier)
                                        + riser("ABCD", PRIOR[-1])})
    write_strategy_day(out, TODAY, {"WXYZ": history_of("WXYZ") + riser("WXYZ")})
    for workers in (1, 2):
        run_backtest(cfg(), replace(SETTINGS, workers=workers), _replay_settings(), out,
                     tmp_path / str(workers), *STRATEGY)
    one, two = ({p.name: p.read_bytes() for p in (tmp_path / w).iterdir()} for w in "12")
    assert one == two and {t["symbol"] for t in rows(tmp_path / "1" / "trades.csv")} == {
        "ABCD", "WXYZ"}


def test_a_day_chosen_by_a_higher_rise_than_asked_refuses_the_run(tmp_path):
    write_strategy_day(tmp_path, TODAY, {"ABCD": history_of("ABCD") + riser("ABCD")},
                       min_high_percent=10.0)
    with pytest.raises(BacktestError, match="holds only stocks up 10.0%"):
        run_backtest(cfg(), SETTINGS, _replay_settings(), tmp_path, tmp_path / "r", *STRATEGY)


def test_a_folder_without_a_day_is_refused(tmp_path):
    with pytest.raises(BacktestError, match="no day of the backtest can be replayed"):
        run_backtest(cfg(), SETTINGS, _replay_settings(), tmp_path, tmp_path / "r", *STRATEGY)


def test_bot_view_applies_live_sizing_positions_and_the_daily_ceiling():
    from tickr.backtest.replay.engine import SimulatedTrade
    from tickr.types import ExitReason

    def trade(symbol, start, end, entry, exit_, quantity="40"):
        return SimulatedTrade("s", "1", symbol, TODAY, "x", minute(TODAY, start),
                              minute(TODAY, start), Decimal(entry), Decimal(entry) - 1,
                              minute(TODAY, end), Decimal(exit_), ExitReason.STOP, 1,
                              Decimal(quantity), Decimal(entry))

    trades = [trade("A", 0, 10, "10", "5"),        # -200
              trade("B", 5, 8, "10", "11"),        # overlaps A
              trade("C", 11, 12, "10", "8"),       # -80: net -280
              trade("D", 13, 14, "10", "9"),       # room 20: sized down to 20 shares, -20
              trade("E", 15, 16, "10", "9", "60"),  # planned loss 60 > 50
              trade("F", 17, 18, "100", "99", "30"),  # notional 3000 > 2500
              trade("G", 19, 20, "10", "9")]       # room 0 < min_daily_room_usd
    one_slot = cfg()
    one_slot = replace(one_slot, risk=replace(one_slot.risk, max_open_positions=1))
    view = bot_view(trades, one_slot)  # B overlaps A: refused with one slot
    assert view["trades"] == 3 and view["total_usd"] == Decimal(-300)
    assert view["sized_down_to_daily_room"] == 1
    assert view["refused"] == {"DAILY_CEILING": 1, "NOTIONAL_OVER_CAP": 1,
                               "PLANNED_LOSS_OVER_LIMIT": 1, "POSITION_OPEN": 1}


def test_last_sessions_are_calendar_sessions_ending_at_a_day_of_the_backtest():
    calendar = SessionCalendar.load(ROOT / "config" / "calendar")
    days = [date(2026, 10, 30), date(2026, 11, 6), TODAY]
    # Friday 11-13 back to Monday 11-09: five sessions, 11-06 is the sixth.
    assert last_sessions(calendar, days, 5, 30) == [date(2026, 11, d) for d in range(9, 14)]
    assert last_sessions(calendar, days, 1, 30) == [TODAY]
    assert last_sessions(calendar, days, 6, 30)[0] == date(2026, 11, 6)
    assert last_sessions(calendar, days, 1, 30, date(2026, 11, 6)) == [date(2026, 11, 6)]
    with pytest.raises(BacktestError, match="not a day of the backtest"):
        last_sessions(calendar, days, 1, 30, date(2026, 11, 5))
    for bad in (0, -1):
        with pytest.raises(BacktestError, match="positive"):
            last_sessions(calendar, days, bad, 30)


def test_a_bar_the_engine_refuses_skips_only_its_day(tmp_path):
    out, results = tmp_path / "data", tmp_path / "results"
    first = PRIOR[-1]  # BAD rises on two days; only TODAY has the bad print
    earlier = [date(2026, 11, 5), *PRIOR[:-1]]
    write_strategy_day(out, first, {"BAD": history_of("BAD", earlier) + riser("BAD", first)})
    bad = riser("BAD")
    cent = Decimal("0.01")  # its synthetic bid is not positive
    bad[10] = Bar("BAD", bad[10].start, cent, cent, cent, cent, Decimal(100))
    write_strategy_day(out, TODAY, {"ABCD": history_of("ABCD") + riser("ABCD"),
                                    "BAD": history_of("BAD") + bad})
    run_backtest(cfg(), SETTINGS, _replay_settings(), out, results, *STRATEGY)
    (skipped,) = rows(results / "skipped.csv")
    assert (skipped["symbol"], skipped["session_date"]) == ("BAD", TODAY.isoformat())
    assert skipped["cause"].startswith("REPLAY_REFUSED") and "synthetic bid" in skipped["cause"]
    traded = {(t["symbol"], t["session_date"]) for t in rows(results / "trades.csv")}
    assert ("BAD", first.isoformat()) in traded and ("BAD", TODAY.isoformat()) not in traded


def test_run_last_sessions_reports_its_window(tmp_path):
    out, results = tmp_path / "data", tmp_path / "results"
    old = date(2026, 10, 1)  # outside the window: never replayed, never reported as skipped
    write_strategy_day(out, old, {"OLD": riser("OLD", old)})
    write_strategy_day(out, TODAY, {"ABCD": history_of("ABCD") + riser("ABCD")})
    run_backtest(cfg(), SETTINGS, _replay_settings(), out, results, *STRATEGY, 3)
    report = json.loads((results / "report.json").read_text())
    assert report["last_sessions"] == {"requested": 3, "first": "2026-11-11",
                                       "last": TODAY.isoformat(),
                                       "sessions_without_replayed_days": 2}
    assert report["window"] == [TODAY.isoformat(), TODAY.isoformat()]
    assert report["pool"]["symbol_days"] == 1 and report["pool"]["skipped"] == {}
    text = (results / "report.md").read_text()
    assert "Last 3 sessions only: 2026-11-11 to 2026-11-13, 2 of them without" in text
    assert "wide by construction" in text
    # The Lab's summary (GET /lab/replay) reads this report.
    from tickr.api.lab_replay import summarize

    summary = summarize(report)
    assert (summary.first_day, summary.last_day, summary.sessions) == (
        date(2026, 11, 11), TODAY, 3)
    assert summary.sessions_without_replayed_days == 2 and summary.replayed_symbol_days == 1
    assert summary.bot_trades == report["bot"]["trades"] <= summary.trades


def test_the_holdout_splits_on_every_session_not_only_those_with_a_file(tmp_path):
    out, results = tmp_path / "data", tmp_path / "results"
    first = date(2026, 11, 2)
    write_strategy_day(out, first, {"OLD": riser("OLD", first)})
    write_strategy_day(out, TODAY, {"ABCD": history_of("ABCD") + riser("ABCD")})
    run_backtest(cfg(), SETTINGS, _replay_settings(), out, results, *STRATEGY)
    holdout = json.loads((results / "report.json").read_text())["holdout"]
    # The last 33% of the ten sessions 11-02 .. 11-13 is three: 11-11 .. 11-13.
    assert holdout["starts"] == "2026-11-11" and holdout["calendar_sessions"] == 10


@pytest.mark.parametrize(("day", "prior", "cause"), [
    (date(2026, 7, 2), [date(2026, 6, d) for d in (25, 26, 29, 30)] + [date(2026, 7, 1)],
     "no day of the backtest"),  # a sealed day is not even listed
    (date(2026, 8, 17), [date(2026, 8, d) for d in (10, 11, 12, 13, 14)],
     "sealed_window: 2026-08-10"),  # only its sessions before are sealed
])
def test_a_sealed_day_refuses_the_run_but_not_the_lab(tmp_path, capsys, day, prior, cause):
    from tickr.backtest.__main__ import main

    out = tmp_path / "data"
    write_strategy_day(out, day, {"ABCD": history_of("ABCD", prior) + riser("ABCD", day)})
    for step, code in (("run", 2), ("lab", 0)):
        assert main(["--config", str(ROOT / "config" / "bot.toml"), step, "--out", str(out),
                     "--results", str(tmp_path / step), "--strategy", STRATEGY[0], "--values",
                     str(STRATEGY[1])]) == code
        assert (tmp_path / step).exists() is (code == 0)
    assert f"backtest refused: {cause}" in capsys.readouterr().err
