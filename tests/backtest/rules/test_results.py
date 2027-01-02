"""Totals over several days."""

from __future__ import annotations

import pytest

from tickr.backtest.rules.engine import DayResult, Trade
from tickr.backtest.rules.results import summarise


def day(name: str, *nets: float) -> DayResult:
    trades = tuple(Trade(f"S{i}", 570, 571, 10, 1, 600 + i, 10 + n, "stop", slippage_usd=0.5,
                         net_usd=n) for i, n in enumerate(nets))
    return DayResult(name, trades, (), sum(nets))


def test_the_totals_of_several_days():
    found = summarise([day("2024-01-04", -30, 5), day("2024-01-03", 10, 20, -5), day("2024-01-05")],
                      best_left_out=3)
    assert (found.days, found.days_in_plus, found.buys, found.won) == (3, 1, 5, 3)
    assert (found.net_usd, found.gained_usd, found.lost_usd) == (0, 35, 35)
    assert found.slippage_usd == 2.5
    # 10, 30, 25 on the 3rd, then -5 and 0 on the 4th: from 30 down to -5.
    assert found.deepest_fall_usd == 35
    assert found.without_best_usd == -35
    assert [c[2] for c in found.curve] == [10, 30, 25, -5, 0]
    assert found.curve[0][:2] == ("2024-01-03", 600)


def test_no_trades_is_zero_everywhere():
    found = summarise([day("2024-01-03")], best_left_out=3)
    assert found.net_usd == found.deepest_fall_usd == found.without_best_usd == pytest.approx(0)
    assert found.curve == ()
