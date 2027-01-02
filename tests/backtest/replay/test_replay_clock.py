from __future__ import annotations

from datetime import date, datetime

import pytest

from tickr.backtest.replay.engine import SignalOutcome, replay
from tickr.backtest.replay.errors import ReplayError
from tickr.backtest.replay.steps import session_clock

from .conftest import BOT_TOML, FLAT, NY, enter, series


def test_normal_day_clock_comes_from_bot_toml_and_calendar():
    clock = session_clock(BOT_TOML)(date(2026, 11, 10))
    def at(hour, minute=0):
        return datetime(2026, 11, 10, hour, minute, tzinfo=NY)

    assert [(w.opens, w.last_entry, w.flatten) for w in clock.windows] == [
        (at(4), at(9, 30), None), (at(9, 30), at(16), None), (at(16), at(19, 43), at(19, 49))]
    assert {clock.flatten_of(w) for w in clock.windows} == {at(19, 49)}
    assert clock.extended_strategies == {"price-action-v3"}
    assert session_clock(BOT_TOML, recorded=True)(date(2026, 11, 10)).extended_strategies is None
    assert clock.entries_refused is None


def test_half_day_refuses_entries_when_disabled(settings, scripted):
    half_day = date(2026, 11, 27)
    clock_for = session_clock(BOT_TOML)
    clock = clock_for(half_day)
    assert clock.windows[1].closes == datetime(2026, 11, 27, 13, tzinfo=NY)
    assert clock.entries_refused == "half day: trading disabled"
    strategy = scripted({0: enter("10.00", "10.10", "9.80")})
    bars = series("10:00", [FLAT, FLAT], day=half_day)
    result = replay(lambda: strategy, {"ABC": bars}, settings, clock_for, None)
    (signal,) = result.signals
    assert (signal.outcome, signal.cause) == (SignalOutcome.REJECTED, "half day: trading disabled")


@pytest.mark.parametrize("day", [date(2026, 11, 26), date(2026, 11, 14), date(2028, 6, 1)])
def test_bars_on_a_day_the_calendar_refuses_refuse_the_replay(settings, scripted, day):
    bars = series("10:00", [FLAT], day=day)
    with pytest.raises(ReplayError, match="calendar refuses"):
        replay(lambda: scripted({}), {"ABC": bars}, settings, session_clock(BOT_TOML), None)
