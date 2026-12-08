"""The bot's bars from the Massive stream (runtime.massive_bars): recorded AM messages, holes
at start and after a drop repaired from REST aggregates, sessions, refusals."""

from __future__ import annotations

import dataclasses
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest

from tickr import config
from tickr.calendar import SessionCalendar
from tickr.data.base import ScreenerSession, SymbolsRefused
from tickr.model.errors import ModelRefused
from tickr.runtime.massive_bars import BarsRefused, StreamBars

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
        if self.fail:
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


def test_only_recent_minutes_are_kept_for_symbols_not_asked() -> None:
    t0 = PRE_OPEN + timedelta(hours=1)
    bars, rest, clock = make(t0)
    for minute in range(10):
        at = t0 + timedelta(minutes=minute)
        bars.add(am("BBB", at, 1.0 + minute), ns(at) + 61 * NS)
    clock.at = t0 + timedelta(minutes=10, seconds=10)
    got = bars.bars(["BBB"], 20, session=ScreenerSession.PRE)
    # REST (empty here) up to the settled minute 8; the stream's last 5 minutes fill what REST
    # lacks
    assert [b.close for b in got] == [D(str(6.0 + m)) for m in range(5)]
    assert rest.calls == [("BBB", ms(PRE_OPEN), ms(t0 + timedelta(minutes=8)))]


def test_a_new_day_drops_yesterday() -> None:
    t0 = PRE_OPEN + timedelta(hours=1)
    bars, rest, clock = started(t0)
    tomorrow = t0 + timedelta(days=1)
    both(bars, rest, "AAA", tomorrow, 9.0, ns(tomorrow))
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


def test_kept_symbols_are_bounded_least_recently_read_out() -> None:
    t0 = PRE_OPEN + timedelta(hours=1)
    cfg = dataclasses.replace(CFG, massive=dataclasses.replace(CFG.massive, bars_kept_symbols=2))
    rest, clock = Rest(), Clock(t0)
    bars = StreamBars(cfg, CALENDAR, lambda s: True, reference=rest, clock=clock)
    bars.add(am("AAA", t0, 1.0), ns(t0) + NS)
    clock.at = t0 + timedelta(minutes=2)
    for symbol in ("AAA", "BBB", "AAA", "CCC"):
        bars.bars([symbol], 1, session=ScreenerSession.PRE)
    assert set(bars._kept) == {"AAA", "CCC"}  # BBB was read least recently
    calls = len(rest.calls)
    bars.bars(["BBB"], 1, session=ScreenerSession.PRE)
    assert len(rest.calls) == calls + 1  # read again from REST


def test_a_symbol_in_its_first_read_is_never_evicted() -> None:
    t0 = PRE_OPEN + timedelta(hours=1)
    cfg = dataclasses.replace(CFG, massive=dataclasses.replace(CFG.massive, bars_kept_symbols=1))
    rest, clock = Rest(), Clock(t0)
    bars = StreamBars(cfg, CALENDAR, lambda s: True, reference=rest, clock=clock)
    bars.add(am("AAA", t0, 1.0), ns(t0) + NS)
    clock.at = t0 + timedelta(minutes=2)
    bars.bars(["AAA"], 1, session=ScreenerSession.PRE)
    listing = rest.listing

    def slow(path: str, query: dict[str, str]) -> list[dict[str, Any]]:
        if "/XXX/" in path:  # another reader ends while XXX's REST read is out
            bars.bars(["BBB"], 1, session=ScreenerSession.PRE)
            assert "XXX" in bars._kept
        return listing(path, query)

    rest.listing = slow  # type: ignore[method-assign]
    bars.bars(["XXX"], 1, session=ScreenerSession.PRE)
    assert "XXX" in bars._ready


def test_a_symbol_forgotten_during_its_repair_is_refused_then_read_afresh() -> None:
    t0 = PRE_OPEN + timedelta(hours=1)
    cfg = dataclasses.replace(CFG, massive=dataclasses.replace(CFG.massive, bars_kept_symbols=1))
    rest, clock = Rest(), Clock(t0)
    bars = StreamBars(cfg, CALENDAR, lambda s: True, reference=rest, clock=clock)
    both(bars, rest, "AAA", t0, 1.0, ns(t0) + NS)
    clock.at = t0 + timedelta(minutes=2)
    bars.bars(["AAA"], 5, session=ScreenerSession.PRE)
    down = ns(clock.at)
    bars.down(down, "closed")
    bars.gap(down, down + NS, "closed")
    both(bars, rest, "AAA", t0 + timedelta(minutes=3), 2.0, down + 2 * NS)
    clock.at = t0 + timedelta(minutes=5)
    listing = rest.listing

    def racing(path: str, query: dict[str, str]) -> list[dict[str, Any]]:
        if "/AAA/" in path and "BBB" not in bars._kept:  # another read forgets AAA meanwhile
            bars.bars(["BBB"], 1, session=ScreenerSession.PRE)
        return listing(path, query)

    rest.listing = racing  # type: ignore[method-assign]
    with pytest.raises(BarsRefused):
        bars.bars(["AAA"], 5, session=ScreenerSession.PRE)
    rest.listing = listing  # type: ignore[method-assign]
    got = bars.bars(["AAA"], 5, session=ScreenerSession.PRE)  # a fresh first read
    assert [b.close for b in got] == [D("1.0"), D("2.0")]
