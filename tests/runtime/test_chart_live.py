"""The chart's live minutes on the bot's side (runtime/chart_live.py)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr import config
from tickr.api import contract as api
from tickr.runtime.chart_live import (
    CHART_LIVE_FAILED,
    CHART_LIVE_LAGGING,
    CHART_TRADES,
    ChartBars,
    ChartLiveFile,
    ChartMinutes,
    wanted,
)
from tickr.runtime.massive_feed import BotTicks

ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 11, 17, 15, 0, tzinfo=UTC)  # 10:00 New York, regular session
NS = 10**9


def trade(symbol: str, price: str, at: datetime, size: int = 100,
          conditions: str | None = None) -> dict:
    row = {"ticker": symbol, "price": float(price), "size": size,
           "sip_timestamp": int(at.timestamp() * NS)}
    if conditions is not None:
        row["conditions"] = conditions
    return row


def am(symbol: str, start: datetime, o: str, h: str, low: str, c: str, v: int) -> dict:
    return {"ev": "AM", "sym": symbol, "s": int(start.timestamp() * 1000), "o": float(o),
            "h": float(h), "l": float(low), "c": float(c), "v": v}


def minutes(keep: int = 3, regular: bool | None = True) -> ChartMinutes:
    chart = ChartMinutes(keep, lambda at: regular)
    chart.watch(frozenset({"ABCD"}))
    return chart


def only(chart: ChartMinutes, now: datetime) -> tuple[api.LiveMinute, ...]:
    (symbol,) = chart.snapshot(now)
    return symbol.minutes


def test_trades_fold_into_the_minute_in_progress():
    chart = minutes()
    chart.trades([trade("ABCD", "10.00", T0 + timedelta(seconds=1)),
                  trade("ABCD", "10.20", T0 + timedelta(seconds=5), 50),
                  trade("ABCD", "9.90", T0 + timedelta(seconds=9)),
                  trade("ABCD", "10.05", T0 + timedelta(seconds=30), 10),
                  trade("WXYZ", "3.00", T0 + timedelta(seconds=31))])  # not charted
    (minute,) = only(chart, T0 + timedelta(seconds=40))
    assert (minute.start, minute.open, minute.high, minute.low, minute.close, minute.volume,
            minute.final) == (T0, D("10.00"), D("10.20"), D("9.90"), D("10.05"), D(260), False)


def test_a_trade_that_sets_no_price_counts_its_size_only():
    chart = minutes()
    chart.trades([trade("ABCD", "10.00", T0 + timedelta(seconds=1)),
                  trade("ABCD", "12.00", T0 + timedelta(seconds=2), 300, "37"),  # odd lot
                  trade("ABCD", "13.00", T0 + timedelta(seconds=3), 500, "15")])  # no price
    (minute,) = only(chart, T0 + timedelta(seconds=4))
    assert (minute.high, minute.close, minute.volume) == (D("10.00"), D("10.00"), D(400))


def test_a_minute_with_only_non_price_trades_is_not_shown_and_unknown_sessions_are_left_out():
    chart = minutes()
    chart.trades([trade("ABCD", "12.00", T0 + timedelta(seconds=2), 300, "37")])
    assert only(chart, T0 + timedelta(seconds=3)) == ()
    unknown = minutes(regular=None)
    unknown.trades([trade("ABCD", "10.00", T0 + timedelta(seconds=1))])
    assert only(unknown, T0 + timedelta(seconds=3)) == ()
    assert unknown.counts["trade_session_unknown"] == 1


def test_the_stream_bar_replaces_the_folded_minute_and_is_final():
    chart = minutes()
    chart.trades([trade("ABCD", "10.00", T0 + timedelta(seconds=1))])
    chart.bar(am("ABCD", T0, "10.01", "10.40", "9.80", "10.30", 9000))
    chart.trades([trade("ABCD", "11.00", T0 + timedelta(seconds=59))])  # late: the bar stands
    chart.trades([trade("ABCD", "10.35", T0 + timedelta(seconds=61))])
    closed, forming = only(chart, T0 + timedelta(seconds=62))
    assert (closed.open, closed.high, closed.close, closed.volume, closed.final) == (
        D("10.01"), D("10.40"), D("10.30"), D(9000), True)
    assert (forming.start, forming.close, forming.final) == (T0 + timedelta(minutes=1),
                                                             D("10.35"), False)


def test_only_the_newest_closed_minutes_are_kept_and_a_late_old_message_is_dropped():
    chart = minutes(keep=2)
    for i in range(5):
        chart.trades([trade("ABCD", f"10.{i}0", T0 + timedelta(minutes=i, seconds=1))])
    kept = only(chart, T0 + timedelta(minutes=4, seconds=2))
    assert [m.start for m in kept] == [T0 + timedelta(minutes=m) for m in (2, 3, 4)]
    chart.bar(am("ABCD", T0, "1", "1", "1", "1", 1))  # long gone
    assert only(chart, T0 + timedelta(minutes=4, seconds=2)) == kept
    # Past the next minute's start the newest one counts as closed, still two kept.
    later = only(chart, T0 + timedelta(minutes=5, seconds=1))
    assert [m.start for m in later] == [T0 + timedelta(minutes=m) for m in (3, 4)]


def test_a_symbol_that_leaves_loses_its_minutes():
    chart = minutes()
    chart.trades([trade("ABCD", "10.00", T0 + timedelta(seconds=1))])
    chart.watch(frozenset({"WXYZ"}))
    assert chart.snapshot(T0 + timedelta(seconds=2)) == (api.LiveSymbolMinutes("WXYZ", ()),)


def test_an_unreadable_message_never_reaches_the_lane():
    chart = minutes()
    chart.trades([{"ticker": "ABCD", "price": "x"}])
    chart.bar({"sym": "ABCD", "s": "soon"})
    assert chart.counts["trades_failed"] == 1 and chart.counts["bars_failed"] == 1


class Sink:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def add(self, message, arrived) -> None:
        self.calls.append(("add", message["sym"]))

    def down(self, down, cause) -> None:
        self.calls.append(("down", cause))

    def gap(self, down, up, cause) -> None:
        self.calls.append(("gap", cause))

    def refusal(self, cutoff):
        return "inner"


def test_the_bars_slot_reaches_the_run_s_sink_unchanged():
    inner, chart = Sink(), minutes()
    bars = ChartBars(inner, chart)
    bars.add(am("ABCD", T0, "1", "2", "1", "2", 5), 0.0)
    bars.add({"sym": "ABCD", "s": "soon"}, 0.0)  # the chart refuses it, the run's sink decides
    bars.down(1, "drop")
    bars.gap(1, 2, "drop")
    assert inner.calls == [("add", "ABCD"), ("add", "ABCD"), ("down", "drop"), ("gap", "drop")]
    assert bars.refusal(0) == "inner"
    assert [m.final for m in only(chart, T0 + timedelta(seconds=30))] == [True]


def test_bot_ticks_hand_trade_rows_to_the_chart_not_quotes():
    ticks, chart = BotTicks(), minutes()
    ticks.chart = chart
    ticks.add("trades", [trade("ABCD", "10.00", T0 + timedelta(seconds=1))], 0, "stream")
    ticks.add("quotes", [{"ticker": "ABCD", "bid_price": 9, "ask_price": 11,
                          "sip_timestamp": int(T0.timestamp() * NS)}], 0, "stream")
    (minute,) = only(chart, T0 + timedelta(seconds=2))
    assert minute.close == D("10.00")


def test_wants_take_the_recent_asks_and_refuse_a_bad_or_too_large_list():
    wants = api.ChartWantsV1(T0, (api.ChartWant("ABCD", T0 - timedelta(seconds=10)),
                                  api.ChartWant("OLD", T0 - timedelta(seconds=31))))
    assert wanted(wants, T0, timedelta(seconds=30), 1) == {"ABCD"}
    with pytest.raises(ValueError, match="chart ticker"):
        wanted(api.ChartWantsV1(T0, (api.ChartWant("../x", T0),)), T0, timedelta(seconds=30), 5)
    many = api.ChartWantsV1(T0, (api.ChartWant("AAA", T0), api.ChartWant("BBB", T0)))
    with pytest.raises(ValueError, match="more than 1"):
        wanted(many, T0, timedelta(seconds=30), 1)


class Feed:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.lag = 0.0

    def tick_lag_seconds(self, now_ns):
        return self.lag

    def follow(self, symbols):
        self.calls.append(("follow", symbols))

    def want_trades(self, asker, symbols):
        self.calls.append(("trades", asker, symbols))


@pytest.fixture
def cfg(tmp_path):
    return config.load(ROOT / "config" / "bot.toml", root=tmp_path)


def wants_path(cfg) -> Path:
    path = cfg.root / cfg.run.data_dir / cfg.chart.live_dir / "wants.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def test_the_thread_follows_the_wanted_symbols_and_writes_their_minutes(cfg):
    now = [T0]
    feed, chart = Feed(), ChartMinutes(cfg.chart.live_closed_minutes, lambda at: True)
    thread = ChartLiveFile(cfg, chart, feed, lambda: now[0])
    minutes_path = wants_path(cfg).parent / "minutes.json"
    assert thread.pass_once()  # nothing charted: an empty file, its time says the thread runs
    assert feed.calls == [] and api.read_chart_live(minutes_path) == api.ChartLiveV1(T0, ())
    api.write_chart_wants(wants_path(cfg), api.ChartWantsV1(T0, (api.ChartWant("ABCD", T0),)))
    assert thread.pass_once()
    assert feed.calls == [("trades", CHART_TRADES, {"ABCD"}), ("follow", {"ABCD"})]
    chart.trades([trade("ABCD", "10.00", T0 + timedelta(seconds=1))])
    now[0] = T0 + timedelta(seconds=2)
    assert thread.pass_once()
    written = api.read_chart_live(minutes_path)
    assert written.written_at == now[0]
    assert [s.symbol for s in written.symbols] == ["ABCD"]
    assert written.symbols[0].minutes[0].close == D("10.00")
    assert feed.calls[-1] == ("follow", {"ABCD"})  # kept asked for every pass
    # The ask lapses: its trades go at once, the file is written empty.
    now[0] = T0 + timedelta(seconds=float(cfg.chart.live_want_seconds) + 1)
    assert thread.pass_once()
    assert feed.calls[-1] == ("trades", CHART_TRADES, frozenset())
    assert api.read_chart_live(minutes_path).symbols == ()


def test_an_unreadable_wants_file_is_no_wants_and_a_failure_for_the_loop(cfg):
    feed, chart = Feed(), ChartMinutes(cfg.chart.live_closed_minutes, lambda at: True)
    thread = ChartLiveFile(cfg, chart, feed, lambda: T0)
    api.write_chart_wants(wants_path(cfg), api.ChartWantsV1(T0, (api.ChartWant("ABCD", T0),)))
    assert thread.pass_once()
    wants_path(cfg).write_text("{", "utf-8")
    assert thread.pass_once()  # the symbols go: the file is written empty
    assert feed.calls[-1] == ("trades", CHART_TRADES, frozenset())
    thread.pass_once()  # the same failure again is not reported twice
    engine = Engine()
    thread.journal_failures(engine)  # type: ignore[arg-type]
    thread.journal_failures(engine)  # type: ignore[arg-type]
    assert engine.store.rows == [(CHART_LIVE_FAILED, {"error": "ContractError"})]
    # A good pass ends the stretch: the next failure is journaled again.
    api.write_chart_wants(wants_path(cfg), api.ChartWantsV1(T0, ()))
    thread.pass_once()
    wants_path(cfg).write_text("{", "utf-8")
    thread.pass_once()
    thread.journal_failures(engine)  # type: ignore[arg-type]
    assert [kind for kind, _ in engine.store.rows] == [CHART_LIVE_FAILED] * 2


class Store:
    def __init__(self) -> None:
        self.rows: list[tuple[str, dict]] = []

    def transaction(self):
        from contextlib import nullcontext
        return nullcontext()

    def append(self, kind, body, run_id):
        self.rows.append((kind, body))


class Engine:
    def __init__(self) -> None:
        self.store = Store()
        self.run_id = "r1"


def test_a_failed_write_keeps_the_old_file_and_is_journaled_once(cfg, monkeypatch):
    feed, chart = Feed(), ChartMinutes(cfg.chart.live_closed_minutes, lambda at: True)
    now = [T0]
    thread = ChartLiveFile(cfg, chart, feed, lambda: now[0])
    minutes_path = wants_path(cfg).parent / "minutes.json"
    assert thread.pass_once()

    def full(path, document):
        raise OSError("no space left on device")

    monkeypatch.setattr(api, "write_chart_live", full)
    now[0] = T0 + timedelta(seconds=1)
    assert not thread.pass_once()
    assert not thread.pass_once()
    monkeypatch.undo()
    assert api.read_chart_live(minutes_path).written_at == T0  # the old file
    engine = Engine()
    thread.journal_failures(engine)  # type: ignore[arg-type]
    assert engine.store.rows == [(CHART_LIVE_FAILED, {"error": "OSError"})]


def test_a_lagging_stream_drops_the_chart_until_it_catches_up(cfg):
    feed, chart = Feed(), ChartMinutes(cfg.chart.live_closed_minutes, lambda at: True)
    thread = ChartLiveFile(cfg, chart, feed, lambda: T0)
    api.write_chart_wants(wants_path(cfg), api.ChartWantsV1(T0, (api.ChartWant("ABCD", T0),)))
    thread.pass_once()
    assert feed.calls == [("trades", CHART_TRADES, {"ABCD"}), ("follow", {"ABCD"})]
    feed.calls.clear()
    feed.lag = float(cfg.chart.live_max_lag_seconds) + 1
    thread.pass_once()
    thread.pass_once()  # still lagging: nothing followed, nothing journaled twice
    assert feed.calls == [("trades", CHART_TRADES, frozenset())]
    minutes_path = wants_path(cfg).parent / "minutes.json"
    assert api.read_chart_live(minutes_path).symbols == ()
    feed.lag = 0.0
    thread.pass_once()
    assert feed.calls[-2:] == [("trades", CHART_TRADES, {"ABCD"}), ("follow", {"ABCD"})]
    engine = Engine()
    thread.journal_failures(engine)  # type: ignore[arg-type]
    assert engine.store.rows == [(CHART_LIVE_LAGGING, {"lag_seconds": f"{feed.lag + 3:.1f}"})]
