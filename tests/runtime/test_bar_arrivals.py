"""The running bot's record of when each minute bar reached it: read back by the feed-arrival
report's own reader, and never able to disturb the bar lane."""

from __future__ import annotations

import datetime
from pathlib import Path

from tickr import config
from tickr.calendar import NEW_YORK
from tickr.model import arrival
from tickr.runtime.bar_arrivals import ARRIVALS_ERROR, BarArrivals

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


def test_a_new_york_midnight_starts_a_new_file(tmp_path):
    cfg, log, _ = recorder(tmp_path, lambda: AT + 86_400 * NS)
    log.add(bar(), AT)
    log.add(bar("BBB"), AT + 86_400 * NS)
    log.stop()
    days = {d: arrival.read_captures(arrival.day_captures(cfg, d))
            for d in ("2026-12-07", "2026-12-08")}
    assert [d.syms for d in days.values()] == [["AAA"], ["BBB"]]
    assert [d.ends for d in days.values()] == [["day-end"], ["end"]]


def test_the_thread_writes_while_the_bot_runs_and_stop_ends_the_file(tmp_path):
    cfg, log, _ = recorder(tmp_path)
    log.start()
    log.add(bar(), AT)
    log.stop()
    assert arrival.read_captures(arrival.day_captures(cfg, "2026-12-07")).syms == ["AAA"]
    log.add(bar(), AT)  # after the stop: dropped, not kept in memory
    assert log._waiting == []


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
