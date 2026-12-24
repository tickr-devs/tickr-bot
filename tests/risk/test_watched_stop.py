from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from baseline import load_baseline

from tickr.calendar import NEW_YORK
from tickr.risk.timers import WindowKind
from tickr.risk.watched_stop import (
    Watch,
    WatchState,
    book_refusal,
    regular_trail_limits,
    trailed_stop,
    watch,
    watch_limits,
)
from tickr.types import Quote

D = Decimal
CFG = load_baseline()
LIM = watch_limits(WindowKind.POST, CFG)
NOW = datetime(2026, 11, 16, 17, 0, tzinfo=NEW_YORK)
STOP = D("9.80")


def q(bid: str, ask: str, age: float = 1) -> Quote:
    t = NOW - timedelta(seconds=age)
    return Quote("ABCD", D(bid), D(ask), D(100), D(100), t, NOW)


def run(quotes, step: float = 1, *, stop: Decimal = STOP):
    state, out = WatchState(started=0.0), []
    for i, quote in enumerate(quotes):
        result = watch(stop, quote, NOW, (i + 1) * step, state, LIM)
        state = result.state
        out.append(result.verdict)
    return out, state


def test_limits_follow_the_window_and_the_regular_window_has_none() -> None:
    pre = watch_limits(WindowKind.PRE, CFG)
    assert pre.max_spread_ratio == CFG.session.premarket_max_spread_ratio
    assert LIM.confirm_checks == CFG.session.extended_stop_confirm_checks
    with pytest.raises(ValueError):
        watch_limits(WindowKind.REGULAR, CFG)


def test_a_breach_needs_consecutive_usable_checks() -> None:
    verdicts, _ = run([q("9.80", "9.82"), q("9.79", "9.81")])
    assert verdicts == [Watch.HOLD, Watch.BREACH]
    # A bid back above the stop resets the count.
    verdicts, state = run([q("9.80", "9.82"), q("9.85", "9.87"), q("9.80", "9.82")])
    assert verdicts == [Watch.HOLD] * 3 and state.breach_checks == 1


BROKEN = [q("0", "9.82"), q("9.80", "0"), q("9.80", "9.70"), q("9.00", "9.90"), None,
          q("9.80", "9.82", age=-3600)]


@pytest.mark.parametrize("bad", BROKEN)
def test_a_broken_book_neither_counts_nor_clears_a_breach(bad) -> None:
    assert run([bad])[0] == [Watch.HOLD]
    verdicts, state = run([q("9.80", "9.82"), bad, q("9.80", "9.82")])
    assert verdicts == [Watch.HOLD, Watch.HOLD, Watch.BREACH] and state.breach_checks == 2


@pytest.mark.parametrize("bad", [q("9.00", "9.90"), q("9.50", "0")])
def test_a_book_flapping_under_the_stop_is_exited(bad) -> None:
    verdicts, _ = run([q("9.50", "9.52"), bad] * 300)
    assert verdicts[:3] == [Watch.HOLD, Watch.HOLD, Watch.BREACH]
    # Even if every usable book needed more checks than come, the run ends blind in time.
    strict = replace(LIM, confirm_checks=10_000)
    state, out = WatchState(started=0.0), []
    for i, quote in enumerate([q("9.50", "9.52"), bad] * 300):
        result = watch(STOP, quote, NOW, float(i + 1), state, strict)
        state, out = result.state, out + [result.verdict]
    first = out.index(Watch.BLIND)
    assert first + 1 <= LIM.blind_seconds + 1


def test_a_quote_stamped_in_the_future_is_not_usable() -> None:
    ahead = q("9.90", "9.92", age=-(float(CFG.risk.max_clock_skew_seconds) + 1))
    assert "ahead of our clock" in str(book_refusal(ahead, NOW, LIM))
    assert book_refusal(q("9.90", "9.92", age=-0.1), NOW, LIM) is None


def test_an_unchanged_book_is_usable_whatever_its_age() -> None:
    """Massive sends a quote only when the NBBO changes, and the watch is served a book only from
    a live subscription on an up stream: an old provider time is an unchanged book."""
    assert LIM.max_quote_age_seconds is None
    assert book_refusal(q("9.90", "9.92", age=3000), NOW, LIM) is None
    verdicts, _ = run([q("9.70", "9.72", age=3000)] * 2)
    assert verdicts == [Watch.HOLD, Watch.BREACH]


def test_a_book_unchanged_for_long_above_the_stop_holds_past_the_blind_time() -> None:
    step = float(LIM.max_gap_seconds) / 2
    checks = int(LIM.blind_seconds / D(str(step))) * 10
    book = q("9.90", "9.92")
    verdicts, _ = run([book] * checks, step=step)
    assert set(verdicts) == {Watch.HOLD}


def test_the_regular_trail_keeps_its_quote_age() -> None:
    lim = regular_trail_limits(CFG)
    age = float(CFG.risk.max_quote_age_seconds) + 1
    assert "s old" in str(book_refusal(q("9.90", "9.92", age=age), NOW, lim))
    assert book_refusal(q("9.90", "9.92"), NOW, lim) is None


def test_blind_after_no_usable_book_for_the_blind_time() -> None:
    step = float(LIM.max_gap_seconds) / 2
    checks = int(LIM.blind_seconds / D(str(step))) + 1
    verdicts, state = run([q("9.90", "9.92")] + [None] * checks, step=step)
    assert verdicts[-1] is Watch.BLIND and Watch.BLIND not in verdicts[:-1]
    assert state.last_usable_bid == D("9.90")
    # Never a usable book at all: blind from the watch's start.
    verdicts, state = run([None] * (checks + 1), step=step)
    assert verdicts[-1] is Watch.BLIND and state.last_usable_bid is None


def test_with_the_stream_down_blind_waits_for_one_reconnect() -> None:
    assert LIM.stream_down_blind_seconds >= LIM.blind_seconds
    step = float(LIM.max_gap_seconds) / 2
    state = watch(STOP, q("9.90", "9.92"), NOW, 0.0, WatchState(started=0.0), LIM).state
    verdicts, mono = [], 0.0
    while mono <= float(LIM.stream_down_blind_seconds) + step:
        mono += step
        result = watch(STOP, None, NOW, mono, state, LIM, stream_down=True)
        state = result.state
        verdicts.append((mono, result.verdict))
    blind = [m for m, v in verdicts if v is Watch.BLIND]
    assert blind and blind[0] > float(LIM.stream_down_blind_seconds)


SAFE = WatchState(started=0.0, last_check=0.0, last_safe=0.0)
LONG = float(LIM.blind_seconds) * 2  # a gap longer than the blind time


def test_a_watch_gap_with_a_usable_book_above_the_stop_holds() -> None:
    result = watch(STOP, q("9.90", "9.92"), NOW, LONG, SAFE, LIM)
    assert result.verdict is Watch.HOLD and result.state.last_safe == LONG


def test_the_blind_clock_starts_at_the_check_after_a_gap_that_began_safe() -> None:
    result = watch(STOP, None, NOW, LONG, SAFE, LIM)
    assert result.verdict is Watch.HOLD
    blind = float(LIM.blind_seconds)
    assert watch(STOP, None, NOW, LONG + blind, result.state, LIM).verdict is Watch.HOLD
    assert watch(STOP, None, NOW, LONG + blind + 1, result.state, LIM).verdict is Watch.BLIND


def test_a_gap_after_a_check_without_a_book_counts_in_full() -> None:
    lost = watch(STOP, None, NOW, 1.0, SAFE, LIM)
    assert lost.verdict is Watch.HOLD
    assert watch(STOP, None, NOW, LONG, lost.state, LIM).verdict is Watch.BLIND


def test_a_book_under_the_stop_after_a_gap_counts_as_one_check() -> None:
    result = watch(STOP, q("9.80", "9.82"), NOW, LONG, SAFE, LIM)
    assert result.verdict is Watch.HOLD and result.state.breach_checks == 1
    waiting = WatchState(started=0.0, last_check=0.0, breach_checks=LIM.confirm_checks - 1)
    assert watch(STOP, q("9.80", "9.82"), NOW, LONG, waiting, LIM).verdict is Watch.BREACH


def test_prints_under_the_stop_during_a_gap_breach_without_a_book() -> None:
    prints = [(D("9.70"), NOW - timedelta(seconds=s)) for s in range(LIM.confirm_checks, 0, -1)]
    result = watch(STOP, None, NOW, LONG, SAFE, LIM, prints=prints, newest_print=prints[-1])
    assert result.verdict is Watch.BREACH


@pytest.mark.parametrize("quote", [None, q("9.80", "9.81"), q("0", "9.95")])
def test_after_an_outage_the_first_check_is_blind_without_a_usable_book_above_the_stop(
        quote) -> None:
    result = watch(STOP, quote, NOW, 0.0, WatchState(started=0.0, after_outage=True), LIM)
    assert result.verdict is Watch.BLIND
    assert "first check after a start" in result.cause
    assert not result.state.after_outage


def test_after_an_outage_a_usable_book_above_the_stop_holds() -> None:
    result = watch(STOP, q("9.90", "9.91"), NOW, 0.0,
                   WatchState(started=0.0, after_outage=True), LIM)
    assert result.verdict is Watch.HOLD
    assert result.state.last_safe == 0.0


def printed(price: str, seconds_ago: float) -> dict[str, Any]:
    """One print at `price`, `seconds_ago` old, arrived since the last check (and the newest)."""
    one = (D(price), NOW - timedelta(seconds=seconds_ago))
    return {"prints": [one], "newest_print": one}


def test_a_frozen_book_above_the_stop_breaches_on_a_live_trade_under_it() -> None:
    state, verdicts = WatchState(started=0.0), []
    for i in range(LIM.confirm_checks):
        result = watch(STOP, q("9.90", "9.91", age=60), NOW, i + 1.0, state, LIM,
                       **printed("9.70", LIM.confirm_checks - i))
        state = result.state
        verdicts.append(result.verdict)
    assert verdicts[-1] is Watch.BREACH
    assert "lowest of 1 new prints 9.70" in result.cause


def test_a_live_trade_above_the_stop_holds() -> None:
    result = watch(STOP, q("9.90", "9.91"), NOW, 1.0, WatchState(started=0.0), LIM,
                   newest_print=(D("9.85"), NOW))
    assert result.verdict is Watch.HOLD


def checks_with_trade(book_age: float, times: list[float]) -> list[Watch]:
    """One check per entry of `times` (the newest trade's age, s) at 9.70, under the stop."""
    state, verdicts = WatchState(started=0.0), []
    for i, age in enumerate(times):
        result = watch(STOP, q("9.90", "9.91", age=book_age), NOW, i + 1.0, state, LIM,
                       **printed("9.70", age))
        state = result.state
        verdicts.append(result.verdict)
    return verdicts


def test_one_print_under_the_stop_counts_once() -> None:
    assert Watch.BREACH not in checks_with_trade(1, [1.0] * (LIM.confirm_checks + 3))


def test_a_live_trade_under_the_stop_breaches_whatever_the_book_age() -> None:
    old = 3000.0
    times = [float(LIM.confirm_checks - i) for i in range(LIM.confirm_checks)]
    assert checks_with_trade(old, times)[-1] is Watch.BREACH


def test_one_print_under_a_usable_book_above_the_stop_holds_past_the_blind_time() -> None:
    step = float(LIM.max_gap_seconds) / 2
    checks = int(LIM.blind_seconds / D(str(step))) + 3
    state, verdicts = WatchState(started=0.0), []
    for i in range(checks):
        result = watch(STOP, q("9.90", "9.91"), NOW, (i + 1) * step, state, LIM,
                       **printed("9.70", 1))
        state = result.state
        verdicts.append(result.verdict)
    assert set(verdicts) == {Watch.HOLD}


def at(seconds_ago: float) -> datetime:
    return NOW - timedelta(seconds=seconds_ago)


def test_ticks_prints_at_distinct_times_under_the_stop_each_count() -> None:
    """A trade handed to the regular session: one ticks read with prints under the stop at
    `confirm_checks` different times confirms on its own, the book above it notwithstanding."""
    prints = [(D("9.70"), at(i + 1)) for i in range(LIM.confirm_checks)] + [(D("9.95"), at(0))]
    result = watch(STOP, q("9.90", "9.91"), NOW, 1.0, WatchState(started=0.0), LIM, prints=prints)
    assert result.verdict is Watch.BREACH


def test_ticks_prints_served_again_are_not_counted_again() -> None:
    prints = [(D("9.70"), at(5)), (D("9.95"), at(1))]
    state, verdicts = WatchState(started=0.0), []
    for i in range(LIM.confirm_checks + 3):
        result = watch(STOP, q("9.90", "9.91"), NOW, i + 1.0, state, LIM,
                       prints=prints)
        state = result.state
        verdicts.append(result.verdict)
    assert Watch.BREACH not in verdicts  # one print under the stop, one count


def test_ticks_prints_above_the_stop_with_a_book_above_hold() -> None:
    result = watch(STOP, q("9.90", "9.91"), NOW, 1.0, WatchState(started=0.0), LIM,
                   prints=[(D("9.85"), at(30))])
    assert result.verdict is Watch.HOLD


def test_ticks_prints_under_the_stop_in_two_reads_breach_across_a_read_with_nothing_new(
        ) -> None:
    """A read with nothing new (or a failed one: the feed then gives no prints either) is no
    evidence the symbol recovered: while its newest known print is under the stop the count is
    kept."""
    first, second = (D("9.70"), at(30)), (D("9.69"), at(10))
    passes = [([first], first), ([], first), ([second], second)]
    state, verdicts = WatchState(started=0.0), []
    for i, (prints, newest) in enumerate(passes):
        result = watch(STOP, q("9.90", "9.91"), NOW, i + 1.0, state, LIM,
                       prints=prints, newest_print=newest)
        state = result.state
        verdicts.append(result.verdict)
    assert verdicts[-1] is Watch.BREACH


def test_ticks_a_newer_print_above_the_stop_resets_the_count() -> None:
    first, up = (D("9.70"), at(30)), (D("9.95"), at(20))
    state = WatchState(started=0.0)
    state = watch(STOP, q("9.90", "9.91"), NOW, 1.0, state, LIM,
                  prints=[first], newest_print=first).state
    result = watch(STOP, q("9.90", "9.91"), NOW, 2.0, state, LIM,
                   prints=[up], newest_print=up)
    assert result.verdict is Watch.HOLD and result.state.breach_checks == 0


@pytest.mark.parametrize(("stop", "bid", "distance", "out"), [
    ("9.80", "10.50", "0.20", "10.30"),
    ("9.80", "10.00", "0.20", None),       # the bid less the distance is the stop itself
    ("10.30", "10.40", "0.20", None),      # never down
    ("9.80", "10.50", "0", None),          # no distance trails nothing
    ("9.80", "10.50", "-0.10", None),
    ("0.5000", "0.61234", "0.1", "0.5123"),  # rounded down to the increment under $1
    ("9.80", "10.509", "0.20", "10.30"),
])
def test_trailed_stop(stop: str, bid: str, distance: str, out: str | None) -> None:
    got = trailed_stop(D(stop), D(bid), D(distance))
    assert got == (None if out is None else D(out))
