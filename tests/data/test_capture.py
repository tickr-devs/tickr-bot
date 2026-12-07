from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
from md_helpers import NOW, OPEN, Screen, bars, quote, row, settings

from tickr import config
from tickr.data.base import FakeMarketData, ScreenerKind, StreamNotice, StreamTrade
from tickr.data.capture import (
    DISCOVERY_FILE,
    CapturedBarsDays,
    CaptureError,
    CaptureWriter,
    export_replay_bars,
    read_captured_bars,
)
from tickr.data.discovery import discover
from tickr.data.health import FanOut, StreamHealth
from tickr.replay.bars import load_bars
from tickr.runtime.market import StreamInbox
from tickr.types import Bar

ROOT = Path(__file__).resolve().parents[2]
DAY = "2026-11-13"


def lines(path: Path) -> list[dict]:
    return [json.loads(t) for t in path.read_text("utf-8").splitlines()]


def test_layout_from_config(tmp_path):
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    writer = CaptureWriter.from_config(cfg, "fake")
    path = writer.path(NOW.date(), "bars.jsonl")
    assert path == (tmp_path / cfg.run.data_dir / cfg.market_data.capture_dir
                    / cfg.environment_name / DAY / "bars.jsonl")


def test_records_are_strings_with_provider_and_receipt_time(tmp_path):
    w = CaptureWriter(tmp_path, "fake")
    w.screener([row(ScreenerKind.GAINERS, 1, "AAA")], "fake", NOW)
    w.quotes([quote("AAA")], "fake", "snapshot")
    w.on_quote(quote("AAA", bid="10.01"))
    w.bars(bars("AAA", 2), "fake", NOW)
    w.close()
    day = tmp_path / DAY
    s = lines(day / "screener.jsonl")[0]
    assert s["kind"] == "GAINERS" and s["fields"]["close"] == "10.00"
    assert s["provider"] == "fake" and s["receipt_time"] == NOW.isoformat()
    q = lines(day / "quotes.jsonl")
    assert [x["source"] for x in q] == ["snapshot", "stream"]
    assert q[1]["bid"] == "10.01" and q[0]["provider_time"].endswith("+00:00")
    b = lines(day / "bars.jsonl")
    assert b[0]["close"] == "10" and b[0]["provider"] == "fake"
    assert all(isinstance(v, str) for rec in b for v in rec.values())


def test_stream_notices_reach_capture_through_fan_out(tmp_path):
    w = CaptureWriter(tmp_path, "webull")
    inbox = StreamInbox()
    fan = FanOut(StreamHealth(timedelta(seconds=5)), inbox, w,
                 on_error=inbox.on_listener_error)
    fan.on_notice(StreamNotice(NOW, 1, 43, 7))
    w.close()
    assert lines(tmp_path / DAY / "notices.jsonl") == [
        {"type": "1001", "drop": 1, "rtt": 43, "sent": 7, "provider": "webull",
         "receipt_time": NOW.isoformat()}]
    assert inbox.take_events() == []


def test_ny_date_decides_the_folder(tmp_path):
    w = CaptureWriter(tmp_path, "fake")
    late = datetime(2026, 11, 14, 1, 0, tzinfo=UTC)  # 20:00 New York on the 13th
    w.quotes([quote("AAA", at=late)], "fake", "stream")
    w.quotes([quote("AAA", at=late + timedelta(hours=5))], "fake", "stream")
    w.close()
    assert (tmp_path / DAY / "quotes.jsonl").exists()
    assert (tmp_path / "2026-11-14" / "quotes.jsonl").exists()


def test_repeated_bars_written_once_revisions_kept(tmp_path):
    w = CaptureWriter(tmp_path, "fake")
    series = bars("AAA", 3)
    w.bars(series, "fake", NOW)
    w.bars(series, "fake", NOW + timedelta(minutes=1))
    revised = Bar("AAA", series[0].start, series[0].open, series[0].high, series[0].low,
                  series[0].close, series[0].volume + 1)
    w.bars([revised], "fake", NOW + timedelta(minutes=2))
    w.close()
    assert len(lines(tmp_path / DAY / "bars.jsonl")) == 4


def test_naive_time_refused(tmp_path):
    w = CaptureWriter(tmp_path, "fake")
    with pytest.raises(CaptureError):
        w.screener([row(ScreenerKind.GAINERS, 1, "A")], "fake", NOW.replace(tzinfo=None))


def test_export_loads_in_replay_and_last_revision_wins(tmp_path):
    w = CaptureWriter(tmp_path, "fake")
    series = bars("BBB", 2) + bars("AAA", 3)
    w.bars(series, "fake", NOW)
    revised = Bar("AAA", series[2].start, series[2].open, series[2].high, series[2].low,
                  series[2].close, series[2].volume + 5)
    w.bars([revised], "fake", NOW)
    w.close()
    captured = tmp_path / DAY / "bars.jsonl"
    # A restart re-writes an identical bar.
    captured.write_text(captured.read_text("utf-8") + captured.read_text("utf-8").splitlines()[0]
                        + "\n", "utf-8")
    out = tmp_path / "replay" / "day.jsonl"
    result = export_replay_bars(captured, out)
    assert (result.bars, result.duplicates, result.revised) == (5, 1, 1)
    loaded = load_bars([out])
    assert len(loaded["AAA"]) == 3 and len(loaded["BBB"]) == 2
    assert loaded["AAA"][0].volume == revised.volume


@pytest.mark.parametrize("text", ["{not json", '{"symbol": "A"}',
                                  '{"symbol":"A","start":"x","open":"1","high":"1","low":"1",'
                                  '"close":"1","volume":"1","provider":"p","receipt_time":"t"}'])
def test_export_refuses_malformed_lines(tmp_path, text):
    path = tmp_path / "bars.jsonl"
    path.write_text(text + "\n", "utf-8")
    with pytest.raises(CaptureError, match=":1:"):
        export_replay_bars(path, tmp_path / "out.jsonl")


def test_discovery_writes_through_capture(tmp_path):
    md = FakeMarketData("fake")
    md.set_screener(ScreenerKind.GAINERS, [row(ScreenerKind.GAINERS, 1, "AAA")])
    md.set_quote(quote("AAA"))
    md.add_bars(bars("AAA", 31))
    w = CaptureWriter(tmp_path, md.provider)
    result = discover(md, settings(), Screen(), OPEN, lambda: NOW, w)
    w.close()
    assert [c.instrument.symbol for c in result.candidates] == ["AAA"]
    day = tmp_path / DAY
    assert len(lines(day / "screener.jsonl")) == 1
    assert len(lines(day / "quotes.jsonl")) == 1
    assert len(lines(day / "bars.jsonl")) == 30  # the minute in progress is not captured


def test_discovery_pass_is_one_line_with_provider_and_end_time(tmp_path):
    writer = CaptureWriter(tmp_path, "webull")
    end = datetime(2026, 11, 13, 15, 0, 10, tzinfo=UTC)
    writer.discovery({"candidates": ["AAA"]}, end)
    writer.discovery({"candidates": []}, end)
    writer.close()
    lines = (tmp_path / "2026-11-13" / DISCOVERY_FILE).read_text().splitlines()
    assert [json.loads(line) for line in lines] == [
        {"candidates": ["AAA"], "provider": "webull", "receipt_time": "2026-11-13T15:00:10+00:00"},
        {"candidates": [], "provider": "webull", "receipt_time": "2026-11-13T15:00:10+00:00"}]


def _by_symbol(path: Path) -> dict[str, tuple[Bar, ...]]:
    """What a full read keeps, by symbol and start: the shared reader must give the same."""
    grouped: dict[str, list[Bar]] = {}
    for (symbol, _), bar in sorted(read_captured_bars(path, open_tail=True).bars.items()):
        grouped.setdefault(symbol, []).append(bar)
    return {symbol: tuple(found) for symbol, found in grouped.items()}


def test_shared_bars_read_on_as_the_file_grows(tmp_path):
    w = CaptureWriter(tmp_path, "fake")
    series = bars("BBB", 2) + bars("AAA", 3)
    w.bars(series[:3], "fake", NOW)
    captured = tmp_path / DAY / "bars.jsonl"
    reader = CapturedBarsDays()
    assert reader.by_symbol(captured, open_tail=True) == _by_symbol(captured)
    revised = Bar("BBB", series[0].start, series[0].open, series[0].high, series[0].low,
                  series[0].close, series[0].volume + 5)
    w.bars([*series[3:], revised], "fake", NOW)
    w.close()
    # A line the bot is still writing waits for its newline.
    with open(captured, "a", encoding="utf-8") as handle:
        handle.write('{"symbol": "CCC"')
    found = reader.by_symbol(captured, open_tail=True)
    assert found == _by_symbol(captured)
    assert len(found["AAA"]) == 3 and found["BBB"][0].volume == revised.volume
    assert "CCC" not in found


def test_shared_bars_read_a_replaced_file_anew(tmp_path):
    w = CaptureWriter(tmp_path, "fake")
    w.bars(bars("AAA", 3), "fake", NOW)
    w.close()
    captured = tmp_path / DAY / "bars.jsonl"
    reader = CapturedBarsDays()
    assert len(reader.by_symbol(captured, open_tail=True)["AAA"]) == 3
    first = captured.read_text("utf-8").splitlines()[0]
    replacement = tmp_path / "replacement.jsonl"
    replacement.write_text(first.replace('"AAA"', '"ZZZ"') + "\n", "utf-8")
    replacement.replace(captured)
    assert set(reader.by_symbol(captured, open_tail=True)) == {"ZZZ"}


def test_shared_bars_refuse_a_malformed_line_and_read_anew_after(tmp_path):
    w = CaptureWriter(tmp_path, "fake")
    w.bars(bars("AAA", 2), "fake", NOW)
    w.close()
    captured = tmp_path / DAY / "bars.jsonl"
    good = captured.read_text("utf-8")
    reader = CapturedBarsDays()
    reader.by_symbol(captured, open_tail=True)
    with open(captured, "a", encoding="utf-8") as handle:
        handle.write("{not json\n")
    with pytest.raises(CaptureError, match=":3:"):
        reader.by_symbol(captured, open_tail=True)
    captured.write_text(good, "utf-8")
    assert reader.by_symbol(captured, open_tail=True) == _by_symbol(captured)


def test_shared_bars_keep_each_equal_value_once_and_exactly_as_written(tmp_path):
    w = CaptureWriter(tmp_path, "fake")
    w.bars(bars("AAA", 3) + bars("BBB", 3), "fake", NOW)
    w.close()
    captured = tmp_path / DAY / "bars.jsonl"
    with open(captured, "a", encoding="utf-8") as handle:  # an equal price written another way
        first = json.loads(captured.read_text("utf-8").splitlines()[0])
        longer = first["close"] + ("0" if "." in first["close"] else ".0")
        handle.write(json.dumps({**first, "symbol": "CCC", "close": longer}) + "\n")
    found = CapturedBarsDays().by_symbol(captured, open_tail=False)
    assert found == _by_symbol(captured)
    a, b = found["AAA"][0], found["BBB"][0]
    assert a.start == b.start and a.start is b.start  # one datetime for the minute
    assert all(bar.symbol is found["AAA"][0].symbol for bar in found["AAA"])
    c = found["CCC"][0]
    assert c.close == a.close and str(c.close) == longer  # kept as written
    assert c.close is not a.close


def test_a_past_day_read_takes_over_todays_copy_of_the_same_file(tmp_path):
    w = CaptureWriter(tmp_path, "fake")
    w.bars(bars("AAA", 3), "fake", NOW)
    w.close()
    captured = tmp_path / DAY / "bars.jsonl"
    reader = CapturedBarsDays()
    today = reader.by_symbol(captured, open_tail=True)
    with open(captured, "a", encoding="utf-8") as handle:  # the last line, written in full now
        handle.write(captured.read_text("utf-8").splitlines()[0].replace('"AAA"', '"DDD"'))
    past = reader.by_symbol(captured, open_tail=False)  # after midnight: a past day
    assert reader._open is None and reader._closed is not None  # one copy, never two
    assert past["AAA"] == today["AAA"] and past["AAA"][0] is today["AAA"][0]
    assert past == _by_symbol(captured) | {"DDD": past["DDD"]}
    assert len(past["DDD"]) == 1  # read on to the end as a closed file


def test_a_past_day_read_of_another_file_leaves_todays_alone(tmp_path):
    w = CaptureWriter(tmp_path, "fake")
    w.bars(bars("AAA", 2), "fake", NOW)
    w.close()
    captured = tmp_path / DAY / "bars.jsonl"
    other = tmp_path / "other.jsonl"
    other.write_text(captured.read_text("utf-8"), "utf-8")
    reader = CapturedBarsDays()
    reader.by_symbol(captured, open_tail=True)
    reader.by_symbol(other, open_tail=False)
    assert reader._open is not None and reader._open.captured == captured


def test_releasing_the_past_day_keeps_todays_file(tmp_path):
    w = CaptureWriter(tmp_path, "fake")
    w.bars(bars("AAA", 2), "fake", NOW)
    w.close()
    captured = tmp_path / DAY / "bars.jsonl"
    other = tmp_path / "other.jsonl"
    other.write_text(captured.read_text("utf-8"), "utf-8")
    reader = CapturedBarsDays()
    reader.by_symbol(captured, open_tail=True)
    reader.by_symbol(other, open_tail=False)
    reader.release_past()
    assert reader._closed is None and reader._open is not None
    assert reader.by_symbol(other, open_tail=False) == _by_symbol(other)  # read again on ask


def trade(symbol: str = "AAA", price: str = "10.01") -> StreamTrade:
    return StreamTrade(symbol, D(price), D(40), "N", "RTH", NOW, "10:00:00", NOW)


def test_stream_trades_are_queued_by_the_stream_and_written_by_the_loop(tmp_path):
    w = CaptureWriter(tmp_path, "webull", ticks_buffer=2)
    inbox = StreamInbox()
    fan = FanOut(StreamHealth(timedelta(seconds=5)), inbox, w,
                 on_error=inbox.on_listener_error)
    for price in ("10.01", "10.02", "10.03"):  # the third finds the queue full
        fan.on_trade(trade(price=price))
    assert not (tmp_path / DAY / "ticks.jsonl").exists()  # nothing written on the stream thread
    w.flush_trades(NOW)
    w.flush_trades(NOW)  # nothing queued: nothing written, no event
    w.close()
    assert lines(tmp_path / DAY / "ticks.jsonl") == [
        {"symbol": "AAA", "price": p, "volume": "40", "side": "N", "session": "RTH",
         "provider_time": NOW.isoformat(), "clock_time": "10:00:00",
         "receipt_time": NOW.isoformat(), "provider": "webull"} for p in ("10.01", "10.02")]
    [dropped] = lines(tmp_path / DAY / "events.jsonl")
    assert dropped["event"] == "ticks-dropped" and dropped["count"] == "1"
    assert inbox.take_events() == []


def test_without_a_queue_a_trade_is_written_at_once(tmp_path):
    w = CaptureWriter(tmp_path, "webull")
    w.on_trade(trade())
    w.close()
    assert [t["price"] for t in lines(tmp_path / DAY / "ticks.jsonl")] == ["10.01"]


def test_malformed_trades_are_one_counted_event_per_flush(tmp_path):
    w = CaptureWriter(tmp_path, "webull", ticks_buffer=2)
    inbox = StreamInbox()
    fan = FanOut(StreamHealth(timedelta(seconds=5)), inbox, w,
                 on_error=inbox.on_listener_error)
    for _ in range(300):
        fan.on_trade_refused(ValueError("price"))
    w.flush_trades(NOW)
    w.flush_trades(NOW)  # nothing refused since: no event
    w.close()
    [refused] = lines(tmp_path / DAY / "events.jsonl")
    assert (refused["event"], refused["count"], refused["error"]) == (
        "ticks-refused", "300", "ValueError")
    assert inbox.take_events() == []  # nothing for the journal


def test_extended_bars_go_to_their_own_file_with_their_session(tmp_path):
    from tickr.data.base import ScreenerSession

    w = CaptureWriter(tmp_path, "fake")
    w.bars(bars("AAA", 2), "fake", NOW, session=ScreenerSession.PRE)
    w.close()
    assert not (tmp_path / DAY / "bars.jsonl").exists()
    written = lines(tmp_path / DAY / "bars-extended.jsonl")
    assert len(written) == 2 and {r["session"] for r in written} == {"PRE"}


def test_discovery_lists_go_to_the_flow_file_and_recorder_lists_to_their_own(tmp_path):
    from tickr.data.base import ScreenerSession

    w = CaptureWriter(tmp_path, "fake")
    w.screener([row(ScreenerKind.GAINERS, 1, "AAA")], "fake", NOW)
    w.screener([row(ScreenerKind.GAINERS, 1, "BBB")], "fake", NOW, session=ScreenerSession.PRE)
    w.recorded_screener([row(ScreenerKind.GAINERS, 1, "CCC")], "fake", NOW,
                        ScreenerSession.POST)
    w.close()
    passes = lines(tmp_path / DAY / "screener.jsonl")
    assert [(r["symbol"], r.get("session")) for r in passes] == [("AAA", None), ("BBB", "PRE")]
    recorded = lines(tmp_path / DAY / "screener-recorded.jsonl")
    assert [(r["symbol"], r["session"]) for r in recorded] == [("CCC", "POST")]


def test_whole_day_merges_the_extended_bars_and_keeps_the_regular_bar_of_a_shared_start(tmp_path):
    from tickr.data.base import ScreenerSession
    from tickr.data.capture import CapturedBarsDays

    w = CaptureWriter(tmp_path, "fake")
    regular = bars("AAA", 2)
    w.bars(regular, "fake", NOW)
    early = [Bar("AAA", b.start - timedelta(hours=5), b.open, b.high, b.low, b.close, b.volume)
             for b in regular]
    same = Bar("AAA", regular[0].start, D("1"), D("1"), D("1"), D("1"), D("1"))
    w.bars([*early, same], "fake", NOW, session=ScreenerSession.PRE)
    w.close()
    reader = CapturedBarsDays()
    found = reader.whole_day(tmp_path / DAY, open_tail=False)
    assert found is not None
    assert [b.start for b in found["AAA"]] == sorted(b.start for b in (*early, *regular))
    assert found["AAA"][2] == regular[0]  # the regular file's bar of a start in both
    assert reader.whole_day(tmp_path / "2000-01-01", open_tail=False) is None
    # Unchanged files: the same merged bars, not merged again.
    again = reader.whole_day(tmp_path / DAY, open_tail=False)
    assert again is not None and again["AAA"] is found["AAA"]


def test_whole_day_merges_again_when_a_part_of_a_symbol_grows(tmp_path):
    from tickr.data.base import ScreenerSession
    from tickr.data.capture import CapturedBarsDays

    def write(found: list[Bar], session: ScreenerSession | None = None) -> None:
        w = CaptureWriter(tmp_path, "fake")
        w.bars(found, "fake", NOW, session=session)
        w.close()

    regular = bars("AAA", 2)
    early = bars("AAA", 2, start=OPEN - timedelta(hours=5))
    write([*regular, *bars("BBB", 1)])
    write([*early, *bars("BBB", 1, start=OPEN - timedelta(hours=5))], ScreenerSession.PRE)
    reader = CapturedBarsDays()
    first = reader.whole_day(tmp_path / DAY, open_tail=True)
    assert first is not None

    # The extended part grows: the new pre-market bar sits in start order.
    later_early = bars("AAA", 1, close="11", start=OPEN - timedelta(hours=4))
    write(later_early, ScreenerSession.PRE)
    grown = reader.whole_day(tmp_path / DAY, open_tail=True)
    assert grown is not None
    assert [b.start for b in grown["AAA"]] == sorted(
        b.start for b in (*early, *later_early, *regular))
    assert grown["BBB"] is first["BBB"]  # unchanged parts: the kept merge

    # The regular part grows, with one bar at a start the extended file also holds.
    shared = Bar("AAA", later_early[0].start, D("12"), D("12"), D("12"), D("12"), D("1"))
    after = bars("AAA", 1, close="13", start=OPEN + timedelta(minutes=2))
    write([shared, *after])
    again = reader.whole_day(tmp_path / DAY, open_tail=True)
    assert again is not None
    assert [b.start for b in again["AAA"]] == sorted(
        b.start for b in (*early, *later_early, *regular, *after))
    assert shared in again["AAA"] and later_early[0] not in again["AAA"]
    assert again["BBB"] is first["BBB"]
