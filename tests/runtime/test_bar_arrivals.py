"""The running bot's record of when each minute bar reached it: read back by the feed-arrival
report's own reader, and never able to disturb the bar lane."""

from __future__ import annotations

import datetime
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from tickr import cli, config
from tickr.calendar import NEW_YORK, SessionCalendar
from tickr.model import arrival
from tickr.runtime.bar_arrivals import ARRIVALS_ERROR, BarArrivals
from tickr.runtime.massive_market import BarSinks

ROOT = Path(__file__).resolve().parents[2]
NS = 10**9
AT = int(datetime.datetime(2026, 12, 7, 9, 31, 1, tzinfo=NEW_YORK).timestamp()) * NS


def bar(symbol="AAA", start_ns=AT - 61 * NS, close=1.1):
    return {"ev": "AM", "sym": symbol, "v": 10, "o": 1.0, "c": close, "h": 1.2, "l": 0.9,
            "s": start_ns // 10**6, "vw": 1.05, "av": 500}


def recorder(tmp_path, clock=lambda: AT):
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    errors: list[tuple[str, Exception]] = []
    return cfg, BarArrivals(cfg, lambda name, exc: errors.append((name, exc)), clock), errors


def test_bars_and_drops_read_back_with_their_receipts(tmp_path):
    cfg, log, errors = recorder(tmp_path, lambda: AT + 9 * NS)
    log.add(bar(), AT)
    log.add(bar(close=1.15), AT + NS)  # a correction is kept beside the first message
    log.down(AT + 2 * NS, "drop")
    log.gap(AT + 2 * NS, AT + 5 * NS, "drop")
    log.add(bar("BBB"), AT + 6 * NS)
    log.stop()
    paths = arrival.day_captures(cfg, "2026-12-07")
    assert [p.name for p in paths] == ["arrival-093101-bot.jsonl.gz"]
    got = arrival.read_captures(paths)
    assert got.syms == ["AAA", "AAA", "BBB"]
    assert list(got.received) == [AT, AT + NS, AT + 6 * NS]
    assert list(got.values["c"]) == [1.1, 1.15, 1.1]
    assert got.outages == [(AT + 2 * NS, AT + 6 * NS, "drop")]
    assert got.spans == [(AT, AT + 9 * NS)]
    assert (got.ends, got.truncated, got.unreadable, errors) == (["end"], 0, 0, [])


def test_a_drop_that_no_reconnect_ended_lasts_to_the_end_of_the_file(tmp_path):
    cfg, log, _ = recorder(tmp_path, lambda: AT + 9 * NS)
    log.add(bar(), AT)
    log.down(AT + 2 * NS, "closed")
    log.down(AT + 4 * NS, "refused")  # the reconnect failed: still the same drop
    log.stop()
    got = arrival.read_captures(arrival.day_captures(cfg, "2026-12-07"))
    assert got.outages == [(AT + 2 * NS, AT + 9 * NS, "closed")]


def test_the_report_counts_the_last_minute_of_a_day_the_bot_recorded(tmp_path):
    """The capture runs to its stop record, not to the last bar a second after the close."""
    day = SessionCalendar.load(ROOT / "config" / "calendar").day(datetime.date(2026, 12, 7))
    close = int(day.extended_close.timestamp()) * NS
    cfg, log, _ = recorder(tmp_path, lambda: close + 90 * NS)
    log.add(bar(), AT)
    log.add(bar(start_ns=close - 60 * NS), close + NS)
    log.stop()
    flat = pd.DataFrame({"ticker": ["AAA", "BBB"], "window_start": [close - 60 * NS] * 2,
                         "open": 1.0, "high": 1.2, "low": 0.9, "close": 1.1, "volume": 10})
    post = arrival.report(arrival.read_captures(arrival.day_captures(cfg, "2026-12-07")), flat,
                          day, cfg.massive.arrival_report_points_seconds)["sessions"]["post"]
    assert post["outside_capture"] == 0
    assert [post["points"][-1][k] for k in ("reference", "present", "never")] == [2, 1, 1]


def test_a_new_york_midnight_starts_a_new_file(tmp_path):
    cfg, log, _ = recorder(tmp_path, lambda: AT + 86_400 * NS)
    log.add(bar(), AT)
    log.add(bar("BBB"), AT + 86_400 * NS)
    log.stop()
    days = {d: arrival.read_captures(arrival.day_captures(cfg, d))
            for d in ("2026-12-07", "2026-12-08")}
    assert [d.syms for d in days.values()] == [["AAA"], ["BBB"]]
    assert [d.ends for d in days.values()] == [["day-end"], ["end"]]


def test_a_written_batch_is_in_the_file_before_the_next_one(tmp_path):
    """A killed bot keeps everything written: the file reads back without a stop record."""
    cfg, log, _ = recorder(tmp_path)
    log.add(bar(), AT)
    log.write()
    got = arrival.read_captures(arrival.day_captures(cfg, "2026-12-07"))
    assert (got.syms, got.ends, got.truncated) == (["AAA"], [], 1)
    log.stop()


def test_the_thread_writes_while_the_bot_runs(tmp_path, monkeypatch):
    cfg, log, _ = recorder(tmp_path)
    written = threading.Event()
    real = log.write

    def write():
        real()
        written.set()

    monkeypatch.setattr(log, "write", write)
    # the pace of the config, without waiting for it: the thread's first wait ends at once
    paces = []
    real_wait = log._done.wait

    def wait(seconds):
        paces.append(seconds)
        return real_wait() if len(paces) > 1 else False

    monkeypatch.setattr(log._done, "wait", wait)
    log.add(bar(), AT)
    log.start()
    assert written.wait(5)
    assert arrival.read_captures(arrival.day_captures(cfg, "2026-12-07")).syms == ["AAA"]
    log.stop()
    assert not log._thread.is_alive()
    assert paces == [float(cfg.massive.arrival_flush_seconds)] * 2
    got = arrival.read_captures(arrival.day_captures(cfg, "2026-12-07"))
    assert (got.syms, got.ends) == (["AAA"], ["end"])
    log.add(bar(), AT)  # after the stop: dropped, not kept in memory
    assert log._waiting == []


@pytest.mark.parametrize("enabled", [True, False])
def test_the_run_records_arrivals_only_while_the_switch_is_on(tmp_path, monkeypatch, enabled):
    """The run's bars slot with the switch on holds the record beside the bars and the totals,
    and the run's stream start and stop are the record's; off, it is not there at all."""
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    cfg = replace(cfg, massive=replace(cfg.massive, arrival_log_enabled=enabled))
    broker = SimpleNamespace(fence=object())
    monkeypatch.setattr(cli.registry, "adapter", lambda _: SimpleNamespace(
        bot_adapters=lambda *a: broker, app_key_endings=lambda _: None))
    adapters = cli._configured_run_adapters(cfg, lambda *a: None, lambda: None)
    assert adapters.live_fence is broker.fence
    sinks = adapters.stream_bars(SessionCalendar.load(ROOT / "config" / "calendar"))
    assert [type(s).__name__ for s in sinks.others] == ["GuardedTotals"] + (
        ["BarArrivals"] if enabled else [])
    adapters.on_feed(SimpleNamespace(
        ticks=SimpleNamespace(), stream=SimpleNamespace(bars_live_since=lambda at: at - NS)))
    now = time.time_ns()
    day = datetime.datetime.fromtimestamp(now / NS, NEW_YORK).date().isoformat()
    if enabled:  # `stop` alone would write the drop too: the start is the record's own
        assert adapters.start_stream == sinks.others[-1].start
    adapters.start_stream()
    writing = [t for t in threading.enumerate() if t.name == "bar-arrivals"]
    assert len(writing) == int(enabled)
    sinks.others[-1].gap(now, now + 1, "drop")
    adapters.stop_stream()
    files = arrival.day_captures(cfg, day)
    assert len(files) == int(enabled)
    if enabled:
        got = arrival.read_captures(files)
        assert got.ends == ["end"] and got.outages[0][2] == "drop"
        assert got.spans[0][0] == now + 1 - NS  # since when the run's own stream delivered


def test_every_message_drop_and_gap_reaches_all_three_sinks():
    seen = []

    def sink(name):
        return SimpleNamespace(add=lambda *a: seen.append((name, "add", a)),
                               down=lambda *a: seen.append((name, "down", a)),
                               gap=lambda *a: seen.append((name, "gap", a)),
                               refusal=lambda cutoff: name)

    sinks = BarSinks(sink("bars"), sink("totals"), sink("arrivals"))
    sinks.add({"sym": "AAA"}, AT)
    sinks.down(AT, "drop")
    sinks.gap(AT, AT + 1, "drop")
    assert [(n, what) for n, what, _ in seen] == [
        (n, what) for what in ("add", "down", "gap") for n in ("bars", "totals", "arrivals")]
    assert {a for _, what, a in seen if what == "gap"} == {(AT, AT + 1, "drop")}
    assert sinks.refusal(AT) == "bars"


def test_no_message_writes_no_file(tmp_path):
    cfg, log, errors = recorder(tmp_path)
    log.stop()
    assert arrival.day_captures(cfg, "2026-12-07") == [] and errors == []


def test_a_failed_write_is_told_once_and_never_reaches_the_lane(tmp_path):
    cfg, log, errors = recorder(tmp_path)
    folder = arrival.capture_folder(cfg, "2026-12-07")
    folder.parent.mkdir(parents=True)
    folder.write_text("in the way")  # the day's folder cannot be made
    log.add(bar(), AT)
    log.write()
    log.add(bar(), AT)
    log.write()
    log.stop()
    assert [(name, type(exc)) for name, exc in errors] == [(ARRIVALS_ERROR, FileExistsError)]
    assert log._waiting == [] and log.refusal(AT) is None
