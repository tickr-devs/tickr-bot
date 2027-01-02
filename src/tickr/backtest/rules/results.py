"""What several backtested days add up to."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from tickr.backtest.rules.engine import DayResult


@dataclass(frozen=True)
class Summary:
    days: int
    days_in_plus: int
    buys: int
    won: int
    net_usd: float
    gained_usd: float
    """Sum of the trades that made money."""
    lost_usd: float
    """Sum of the others, as a number above zero."""
    slippage_usd: float
    """Already taken from `net_usd`."""
    deepest_fall_usd: float
    """Largest fall of the running total from its highest point, counted at each sale."""
    without_best_usd: float
    """Net without the `best_left_out` trades that made most: what is left
    when the luckiest did not come."""
    curve: tuple[tuple[str, int, float], ...]
    """(day, minute of the sale, running total), one per trade."""


def summarise(results: Sequence[DayResult], best_left_out: int) -> Summary:
    """`best_left_out` is [results] best_left_out."""
    total = top = fall = 0.0
    curve = []
    for result in sorted(results, key=lambda r: r.day):
        for trade in sorted(result.trades, key=lambda t: (t.sell_minute, t.symbol)):
            total += trade.net_usd
            top = max(top, total)
            fall = max(fall, top - total)
            curve.append((result.day, trade.sell_minute, total))
    nets = sorted((t.net_usd for r in results for t in r.trades), reverse=True)
    return Summary(
        days=len(results), days_in_plus=sum(r.net_usd > 0 for r in results),
        buys=len(nets), won=sum(n > 0 for n in nets), net_usd=total,
        gained_usd=sum(n for n in nets if n > 0), lost_usd=-sum(n for n in nets if n < 0),
        slippage_usd=sum(t.slippage_usd for r in results for t in r.trades),
        deepest_fall_usd=fall,
        without_best_usd=total - sum(max(n, 0) for n in nets[:best_left_out]),
        curve=tuple(curve))
