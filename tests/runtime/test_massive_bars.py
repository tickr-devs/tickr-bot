"""The bot's bars from the Massive stream (runtime.massive_bars): recorded AM messages, holes
at start and after a drop repaired from REST aggregates, sessions, refusals."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest

from tickr import config
from tickr.calendar import SessionCalendar
from tickr.data.base import ScreenerSession, SymbolReadsRefused, SymbolsRefused
from tickr.model.errors import ModelRefused
from tickr.model.features.incremental import tape_frame
from tickr.runtime.massive_bars import AM_KEYS, BarsRefused, StreamBars, _bar

ROOT = Path(__file__).resolve().parents[2]
CFG = config.load(ROOT / "config" / "bot.toml")
CALENDAR = SessionCalendar.load(ROOT / "config" / "calendar")
# Monday 2026-12-07: pre-market from 09:00Z (04:00 ET), regular 14:30Z-21:00Z.
PRE_OPEN = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
NS = 10**9
MINUTE_MS = 60_000


def ms(at: datetime) -> int:
    return int(at.timestamp() * 1000)


def ns(at: datetime) -> int:
    return int(at.timestamp()) * NS


def am(symbol: str, start: datetime, close: float, volume: int = 100) -> dict[str, Any]:
    """An AM message as Massive sends it (recorded shape: ev, sym, v, av, op, vw, o, c, h, l,
    a, z, s, e)."""
    return {"ev": "AM", "sym": symbol, "v": volume, "av": volume, "op": close, "vw": close,
            "o": close, "c": close, "h": close + 0.02, "l": close - 0.02, "a": close, "z": 1,
            "s": ms(start), "e": ms(start) + MINUTE_MS}


class Rest:
    """Massive REST aggregates: the rows of one symbol, served by the asked range."""

    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {}
        self.calls: list[tuple[str, int, int]] = []
        self.fail = False
        self.failing: set[str] = set()  # symbols whose reads fail

    def put(self, symbol: str, start: datetime, close: float) -> None:
        self.rows.setdefault(symbol, []).append(
            {"v": 7, "vw": close, "o": close, "c": close, "h": close, "l": close,
             "t": ms(start), "n": 1})

    def listing(self, path: str, query: dict[str, str]) -> list[dict[str, Any]]:
        assert query == {"adjusted": "false", "sort": "asc"}
        found = re.fullmatch(r"/v2/aggs/ticker/([^/]+)/range/1/minute/(\d+)/(\d+)", path)
        assert found is not None
        symbol, first, last = found.group(1), int(found.group(2)), int(found.group(3))
        self.calls.append((symbol, first, last))
        if self.fail or symbol in self.failing:
            raise ModelRefused("http_failed", "TimeoutError")
        return [r for r in self.rows.get(symbol, []) if first <= r["t"] <= last]


class Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> int:
        return ns(self.at)


def make(at: datetime, known: frozenset[str] = frozenset({"AAA", "BBB"})
         ) -> tuple[StreamBars, Rest, Clock]:
    rest, clock = Rest(), Clock(at)
    return StreamBars(CFG, CALENDAR, known.__contains__, reference=rest, clock=clock), rest, clock


def test_start_is_a_hole_until_settled_then_rest_and_stream_join() -> None:
    start = PRE_OPEN + timedelta(hours=1)  # 05:00 ET
    bars, rest, clock = make(start)
    for minute in range(3):
        rest.put("AAA", PRE_OPEN + timedelta(minutes=minute), 1.0 + minute)
    with pytest.raises(BarsRefused) as no_bar:
        bars.bars(["AAA"], 10, session=ScreenerSession.PRE)
    assert no_bar.value.cause == "bars_gap" and bars.refusal(None) == "bars_gap"
    first = start  # the first minute the stream sends after the start
    bars.add(am("AAA", first, 5.0), ns(start) + NS)
    assert bars.refusal(None) is None
    clock.at = first + timedelta(seconds=70)  # minute ended 10 s ago: not settled
    with pytest.raises(BarsRefused):
        bars.bars(["AAA"], 10, session=ScreenerSession.PRE)
    rest.put("AAA", first, 5.5)  # REST holds the start's minute too
    bars.add(am("AAA", first + timedelta(minutes=1), 6.0), ns(first) + 61 * NS)
    clock.at = first + timedelta(seconds=80)
    got = bars.bars(["AAA"], 10, session=ScreenerSession.PRE)
    assert [b.close for b in got] == [D("1.0"), D("2.0"), D("3.0"), D("5.5"), D("6.0")]
    assert rest.calls == [("AAA", ms(PRE_OPEN), ms(first))]
    bars.add(am("AAA", first + timedelta(minutes=2), 7.0), ns(first) + 121 * NS)
    assert bars.bars(["AAA"], 2, session=ScreenerSession.PRE)[-1].close == D("7.0")
    assert len(rest.calls) == 1  # kept from the stream now


def test_unknown_symbol_is_refused_whole() -> None:
    bars, _, _ = make(PRE_OPEN + timedelta(hours=1))
    with pytest.raises(SymbolsRefused):
        bars.bars(["AAA", "ZZZ"], 5)
    with pytest.raises(SymbolsRefused):
        bars.bars_before(["ZZZ"], PRE_OPEN, 5)


def both(bars: StreamBars, rest: Rest, symbol: str, at: datetime, close: float,
         arrived: int) -> None:
    """One minute as the stream sends it and as REST holds it afterwards."""
    bars.add(am(symbol, at, close), arrived)
    rest.put(symbol, at, close)


def started(at: datetime) -> tuple[StreamBars, Rest, Clock]:
    """A StreamBars whose start hole is settled and AAA kept."""
    bars, rest, clock = make(at)
    both(bars, rest, "AAA", at, 1.0, ns(at) + NS)
    clock.at = at + timedelta(minutes=2)
    bars.bars(["AAA"], 1, session=ScreenerSession.PRE)
    return bars, rest, clock


def test_a_drop_refuses_until_repaired_and_rest_replaces_the_range() -> None:
    t0 = PRE_OPEN + timedelta(hours=2)
    bars, rest, clock = started(t0)
    bars.add(am("AAA", t0 + timedelta(minutes=1), 2.0), ns(t0) + 61 * NS)
    down = ns(t0) + 90 * NS
    bars.down(down, "ConnectionClosed")
    with pytest.raises(BarsRefused):
        bars.bars(["AAA"], 5, session=ScreenerSession.PRE)
    up = down + 40 * NS
    bars.gap(down, up, "ConnectionClosed")
    assert bars.refusal(None) == "bars_gap"  # no bar since it came back
    back = t0 + timedelta(minutes=3)
    bars.add(am("AAA", back, 4.0), up + NS)
    for minute, close in ((1, 2.5), (2, 3.0), (3, 4.5)):
        rest.put("AAA", t0 + timedelta(minutes=minute), close)
    clock.at = back + timedelta(seconds=90)
    got = bars.bars(["AAA"], 10, session=ScreenerSession.PRE)
    assert [b.close for b in got] == [D("1.0"), D("2.5"), D("3.0"), D("4.5")]
    assert rest.calls[-1] == ("AAA", ms(t0 + timedelta(minutes=1)), ms(back))
    calls = len(rest.calls)
    bars.bars(["AAA"], 10, session=ScreenerSession.PRE)
    assert len(rest.calls) == calls  # repaired once


def test_a_failed_repair_refuses_and_the_next_read_tries_again() -> None:
    t0 = PRE_OPEN + timedelta(hours=1)
    bars, rest, clock = make(t0)
    both(bars, rest, "AAA", t0, 1.0, ns(t0) + NS)
    clock.at = t0 + timedelta(minutes=2)
    rest.fail = True
    with pytest.raises(BarsRefused) as failed:
        bars.bars(["AAA"], 5, session=ScreenerSession.PRE)
    assert failed.value.cause == "bars_backfill_failed"
    rest.fail = False
    assert [b.close for b in bars.bars(["AAA"], 5, session=ScreenerSession.PRE)] == [D("1.0")]


def test_sessions_split_the_day() -> None:
    t0 = datetime(2026, 12, 7, 14, 29, tzinfo=UTC)  # 09:29 ET
    bars, rest, clock = make(t0)
    both(bars, rest, "AAA", t0, 1.0, ns(t0) + NS)
    both(bars, rest, "AAA", t0 + timedelta(minutes=1), 2.0, ns(t0) + 61 * NS)
    clock.at = t0 + timedelta(minutes=3)
    assert [b.close for b in bars.bars(["AAA"], 5, session=ScreenerSession.PRE)] == [D("1.0")]
    assert [b.close for b in bars.bars(["AAA"], 5)] == [D("2.0")]
    assert bars.bars(["AAA"], 5, session=ScreenerSession.POST) == []


def test_a_symbol_not_asked_before_gets_its_whole_day_from_the_stream() -> None:
    """Every symbol's bars are kept from the stream all day: a first read takes them, and only
    the start hole (before the first bar received) is read from REST."""
    t0 = PRE_OPEN + timedelta(hours=1)
    bars, rest, clock = make(t0)
    rest.put("BBB", PRE_OPEN, 0.5)
    for minute in range(10):
        at = t0 + timedelta(minutes=minute)
        bars.add(am("BBB", at, 1.0 + minute), ns(at) + 61 * NS)
    clock.at = t0 + timedelta(minutes=10, seconds=10)
    got = bars.bars(["BBB"], 20, session=ScreenerSession.PRE)
    assert [b.close for b in got] == [D("0.5"), *(D(str(1.0 + m)) for m in range(10))]
    assert rest.calls == [("BBB", ms(PRE_OPEN), ms(t0))]


def test_a_bar_from_the_tape_equals_the_one_from_the_message() -> None:
    """Whole numbers stay whole ("5", not "5.0"), a later bar of a minute replaces it, and a
    minute that arrives late goes in its place."""
    t0 = PRE_OPEN + timedelta(hours=1)
    bars, _, clock = make(t0)
    message = {**am("BBB", t0, 2.5, volume=300), "o": 2, "h": 3, "l": 1.25, "c": 2.5}
    bars.add(message, ns(t0) + 61 * NS)
    third = am("BBB", t0 + timedelta(minutes=2), 4.0)
    bars.add(third, ns(t0) + 181 * NS)
    second = am("BBB", t0 + timedelta(minutes=1), 3.0)
    bars.add(am("BBB", t0 + timedelta(minutes=1), 9.0), ns(t0) + 121 * NS)
    bars.add(second, ns(t0) + 122 * NS)  # replaces 9.0
    clock.at = t0 + timedelta(minutes=4)
    got = bars.bars(["BBB"], 10, session=ScreenerSession.PRE)
    assert got == [_bar("BBB", m["s"], m, AM_KEYS) for m in (message, second, third)]
    assert str(got[0].open) == "2" and str(got[0].low) == "1.25" and str(got[0].volume) == "300"


def test_history_reads_go_out_in_parallel_in_the_symbols_order() -> None:
    bars, rest, _ = make(PRE_OPEN + timedelta(hours=1), frozenset({"AAA", "BBB", "CCC"}))
    before = datetime(2026, 12, 4, 14, 30, tzinfo=UTC)  # Friday 09:30 ET
    for symbol, close in (("AAA", 1.0), ("BBB", 2.0), ("CCC", 3.0)):
        rest.put(symbol, before, close)
    got = bars.bars_before(["CCC", "AAA", "BBB"], before + timedelta(minutes=1), 5)
    assert [(b.symbol, b.close) for b in got] == [("CCC", D("3.0")), ("AAA", D("1.0")),
                                                   ("BBB", D("2.0"))]
    assert sorted(c[0] for c in rest.calls) == ["AAA", "BBB", "CCC"]


def test_one_symbols_failed_history_read_refuses_it_alone() -> None:
    bars, rest, _ = make(PRE_OPEN + timedelta(hours=1), frozenset({"AAA", "BBB", "CCC"}))
    before = datetime(2026, 12, 4, 14, 30, tzinfo=UTC)  # Friday 09:30 ET
    for symbol, close in (("AAA", 1.0), ("BBB", 2.0), ("CCC", 3.0)):
        rest.put(symbol, before, close)
    rest.failing = {"BBB"}
    with pytest.raises(SymbolReadsRefused) as refused:
        bars.bars_before(["CCC", "BBB", "AAA"], before + timedelta(minutes=1), 5)
    assert [(b.symbol, b.close) for b in refused.value.rows] == [("CCC", D("3.0")),
                                                                 ("AAA", D("1.0"))]
    assert list(refused.value.refused) == ["BBB"]
    assert refused.value.refused["BBB"].startswith("bars_backfill_failed")


def test_a_new_day_drops_yesterday() -> None:
    t0 = PRE_OPEN + timedelta(hours=1)
    bars, rest, clock = started(t0)
    tomorrow = t0 + timedelta(days=1)
    clock.at = tomorrow + timedelta(seconds=61)  # the stream sends a minute after it ends
    both(bars, rest, "AAA", tomorrow, 9.0, ns(clock.at))
    clock.at = tomorrow + timedelta(minutes=2)
    got = bars.bars(["AAA"], 5, session=ScreenerSession.PRE)
    assert [b.close for b in got] == [D("9.0")]


def test_an_unreadable_message_ends_the_lane() -> None:
    bars, _, _ = make(PRE_OPEN)
    with pytest.raises(ModelRefused):
        bars.add({"ev": "AM", "sym": "AAA"}, 0)
    with pytest.raises(ModelRefused):
        bars.add({**am("AAA", PRE_OPEN, 1.0), "c": "x"}, 0)


def test_bars_before_keeps_regular_session_bars_before_end() -> None:
    bars, rest, _ = make(PRE_OPEN)
    friday = datetime(2026, 12, 4, tzinfo=UTC)
    for at, close in ((friday.replace(hour=14, minute=29), 1.0),  # 09:29 ET: pre-market
                      (friday.replace(hour=14, minute=30), 2.0),
                      (friday.replace(hour=20, minute=59), 3.0),
                      (friday.replace(hour=21, minute=0), 4.0)):  # 16:00 ET: post-market
        rest.put("AAA", at, close)
    end = datetime(2026, 12, 7, 14, 30, tzinfo=UTC)
    got = bars.bars_before(["AAA"], end, 5)
    assert [b.close for b in got] == [D("2.0"), D("3.0")]
    assert [b.close for b in bars.bars_before(["AAA"], end, 1)] == [D("3.0")]
    first = rest.calls[0][1]
    assert first == ms(end - timedelta(days=CFG.massive.bars_before_lookback_days))
    with pytest.raises(ValueError):
        bars.bars_before(["AAA"], end.replace(tzinfo=None), 1)


def test_the_clock_turns_the_day_not_a_bar() -> None:
    t0 = PRE_OPEN + timedelta(hours=1)
    bars, rest, clock = started(t0)
    clock.at = PRE_OPEN + timedelta(days=1, seconds=30)  # Tuesday 04:00:30 ET, no bar yet
    assert bars.bars(["AAA"], 10, session=ScreenerSession.PRE) == []  # never Monday's


def test_a_bar_stamped_ahead_of_the_clock_is_dropped() -> None:
    t0 = PRE_OPEN + timedelta(hours=1)
    bars, rest, clock = started(t0)
    bars.add(am("ZZZ", t0 + timedelta(days=3), 1.0), ns(clock.at))
    bars.add(am("AAA", t0 + timedelta(minutes=2), 5.5), ns(clock.at))
    clock.at = t0 + timedelta(minutes=5)
    got = bars.bars(["AAA"], 10, session=ScreenerSession.PRE)
    assert [b.close for b in got] == [D("1.0"), D("5.5")]
    assert bars.counts["bars_not_today"] == 1 and bars.refusal(None) is None


def test_a_delivered_bar_stays_when_rest_lacks_its_minute() -> None:
    t0 = PRE_OPEN + timedelta(hours=1)
    bars, rest, clock = make(t0)
    bars.add(am("AAA", t0, 5.0), ns(t0) + NS)  # REST does not hold it yet
    clock.at = t0 + timedelta(seconds=80)
    assert [b.close for b in bars.bars(["AAA"], 10, session=ScreenerSession.PRE)] == [D("5.0")]
    down = ns(clock.at)
    bars.down(down, "closed")
    bars.gap(down, down + NS, "closed")
    back = t0 + timedelta(minutes=3)
    bars.add(am("AAA", back, 6.0), down + 2 * NS)  # the edge minute, REST lacks it too
    clock.at = back + timedelta(seconds=80)
    got = bars.bars(["AAA"], 10, session=ScreenerSession.PRE)
    assert [b.close for b in got] == [D("5.0"), D("6.0")]


def test_session_bars_are_read_from_where_the_caller_is() -> None:
    """Only the bars after the caller's position are built while nothing before it changed; a
    replaced or late minute changes the revision and the whole span is read again; a minute
    not ended by `until` is not served."""
    t0 = PRE_OPEN + timedelta(hours=1)
    bars, _, clock = make(t0)
    for minute in range(3):
        at = t0 + timedelta(minutes=minute)
        bars.add(am("BBB", at, 1.0 + minute), ns(at) + 61 * NS)
    clock.at = t0 + timedelta(minutes=4)
    first = bars.session_bars(["BBB"], t0, t0 + timedelta(minutes=2), {})["BBB"]
    assert (first.count, first.first, [b.close for b in first.bars]) == (2, 0, [D("1.0"),
                                                                              D("2.0")])
    since = {"BBB": (first.revision, first.count)}
    later = bars.session_bars(["BBB"], t0, t0 + timedelta(minutes=3), since)["BBB"]
    assert (later.revision, later.count, later.first) == (first.revision, 3, 2)
    assert [b.close for b in later.bars] == [D("3.0")]
    bars.add(am("BBB", t0 + timedelta(minutes=1), 2.5), ns(t0) + 200 * NS)  # a revised minute
    again = bars.session_bars(["BBB"], t0, t0 + timedelta(minutes=3),
                              {"BBB": (later.revision, later.count)})["BBB"]
    assert again.revision != later.revision and again.first == 0
    assert [b.close for b in again.bars] == [D("1.0"), D("2.5"), D("3.0")]
    same = bars.session_bars(["BBB"], t0, t0 + timedelta(minutes=3),
                             {"BBB": (again.revision, again.count)})["BBB"]
    assert (same.first, same.bars) == (3, ())
    assert bars.session_bars(["AAA"], t0, clock_time(clock), {})["AAA"].count == 0


def clock_time(clock: Clock) -> datetime:
    return clock.at


def test_the_feature_read_is_one_consistent_read_of_the_day() -> None:
    """The model's read (`feature_read`, framed by `tape_frame`): the bars of a span, the
    count before it and a revision that only a change that is not an append moves; another day
    refuses; the day's turn moves the revision and starts empty."""
    bars, _, clock = make(PRE_OPEN - timedelta(minutes=5))
    day = "2026-12-07"
    bars.add(am("AAA", PRE_OPEN, 1.0), ns(clock.at))
    bars.add(am("BBB", PRE_OPEN, 2.5, volume=7), ns(clock.at))
    bars.add(am("AAA", PRE_OPEN + timedelta(minutes=1), 1.1), ns(clock.at))
    parts, before, revision = bars.feature_read(day, 0, ms(PRE_OPEN) + 2 * MINUTE_MS)
    whole = tape_frame(parts)
    assert (before, revision) == (0, 0)
    assert list(whole.columns) == ["ticker", "volume", "open", "close", "high", "low",
                                   "window_start"]
    assert whole.ticker.tolist() == ["AAA", "AAA", "BBB"] and str(whole.volume.dtype) == "int64"
    assert str(whole.close.dtype) == "float64"
    assert whole.window_start.tolist()[:2] == [ns(PRE_OPEN), ns(PRE_OPEN) + 60 * NS]
    span, before, _ = bars.feature_read(day, ms(PRE_OPEN) + MINUTE_MS, 2**62, ["AAA", "ZZZ"])
    assert [p[0] for p in span] == ["AAA"] and before == 2
    bars.add(am("BBB", PRE_OPEN + timedelta(minutes=1), 2.6), ns(clock.at))  # an append
    assert bars.feature_read(day, 2**62, 2**62, [])[1:] == (4, 0)
    bars.add(am("AAA", PRE_OPEN, 1.05), ns(clock.at))  # a corrected bar
    assert bars.feature_read(day, 2**62, 2**62, [])[1:] == (4, 1)
    with pytest.raises(ModelRefused) as e:
        bars.feature_read("2026-12-08", 0, 2**62)
    assert e.value.cause == "live_day_mismatch"
    clock.at = PRE_OPEN + timedelta(days=1)
    turned, before, revision = bars.feature_read("2026-12-08", 0, 2**62)
    assert turned == [] and before == 0 and revision == 2


def test_the_whole_market_is_repaired_once_and_a_failed_read_leaves_only_its_symbol() -> None:
    """Bars live at 04:00: the bot's start is no hole of the day, a later drop is one until every
    symbol asked for, traded or not, was read for it."""
    bars, rest, clock = make(PRE_OPEN - timedelta(minutes=30))
    clock.at = PRE_OPEN + timedelta(minutes=2)
    both(bars, rest, "AAA", PRE_OPEN, 1.0, ns(PRE_OPEN) + 61 * NS)
    assert bars.market_refusal() == "bars_gap"
    bars.void_until(ns(PRE_OPEN))
    assert bars.market_refusal() is None
    down, back = PRE_OPEN + timedelta(minutes=2), PRE_OPEN + timedelta(minutes=4)
    bars.down(ns(down), "ConnectionError")
    rest.put("BBB", PRE_OPEN + timedelta(minutes=2), 3.0)
    assert bars.repair_market(["AAA", "BBB"]) == "bars_gap" and rest.calls == []
    bars.gap(ns(down), ns(back), "ConnectionError")
    both(bars, rest, "AAA", back, 2.0, ns(back) + 61 * NS)
    clock.at = back + timedelta(minutes=2)
    rest.failing = {"BBB"}
    assert bars.repair_market(["AAA", "BBB"]) == "bars_backfill_failed"
    assert bars.market_refusal() == "bars_gap"
    rest.failing = set()
    assert bars.repair_market(["AAA", "BBB"]) is None and bars.market_refusal() is None
    span = (ms(PRE_OPEN), ms(back))
    assert sorted(rest.calls) == [("AAA", *span), ("BBB", *span), ("BBB", *span)]
    assert [b.close for b in bars.bars(["BBB"], 5, session=ScreenerSession.PRE)] == [D("3.0")]
    bars.down(ns(clock.at), "ConnectionError")
    assert bars.market_refusal() == "bars_gap"
