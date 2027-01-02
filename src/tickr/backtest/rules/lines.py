"""What the rules read of one stock: its bars as columns, the indicator lines and the conditions.

Index `i` is the i-th traded minute. Every line at `i` uses bars 0..i only, so a condition at `i` is
known when minute `i` ends. A line is calculated when a rule first asks for it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from math import sqrt
from operator import ge, gt, le

from tickr.backtest.rules.book import EntryRules, LineSettings
from tickr.backtest.rules.days import Stock

# Decimals at which a sum of prices is exact again: without rounding, a price that did not move can
# come out above its own average.
EXACT_DIGITS = 9


class Lines:
    def __init__(self, stock: Stock, settings: LineSettings, open_minute: int) -> None:
        self.stock = stock
        self.settings = settings
        self.opening_end = open_minute + settings.opening_minutes
        self._open_minute = open_minute
        bars = stock.bars
        self.minute = [b.minute for b in bars]
        self.open = [b.open for b in bars]
        self.high = [b.high for b in bars]
        self.low = [b.low for b in bars]
        self.close = [b.close for b in bars]
        self.volume = [b.volume for b in bars]

    @cached_property
    def traded(self) -> list[float]:
        """Money traded so far: close x shares of each minute."""
        out, total = [], 0.0
        for price, shares in zip(self.close, self.volume, strict=True):
            total += price * shares
            out.append(total)
        return out

    @cached_property
    def vwap(self) -> list[float]:
        out, paid, shares = [], 0.0, 0
        for h, low, c, v in zip(self.high, self.low, self.close, self.volume, strict=True):
            paid += (h + low + c) / 3 * v
            shares += v
            out.append(paid / shares if shares else c)
        return out

    @staticmethod
    def _average(values: list[float], minutes: int) -> list[float]:
        """Exponential average, started at the first value."""
        weight, value, out = 2 / (minutes + 1), values[0], []
        for v in values:
            value += (v - value) * weight
            out.append(value)
        return out

    @cached_property
    def fast(self) -> list[float]:
        return self._average(self.close, self.settings.fast_minutes)

    @cached_property
    def slow(self) -> list[float]:
        return self._average(self.close, self.settings.slow_minutes)

    @cached_property
    def rsi(self) -> list[float]:
        """Wilder's RSI of the closes; 50 until the price has moved."""
        n, up, down, before, out = self.settings.rsi_minutes, 0.0, 0.0, self.close[0], []
        for price in self.close:
            up = (up * (n - 1) + max(price - before, 0)) / n
            down = (down * (n - 1) + max(before - price, 0)) / n
            out.append(100 * up / (up + down) if up + down else 50.0)
            before = price
        return out

    @cached_property
    def macd(self) -> list[float]:
        fast = self._average(self.close, self.settings.macd_fast_minutes)
        slow = self._average(self.close, self.settings.macd_slow_minutes)
        return [a - b for a, b in zip(fast, slow, strict=True)]

    @cached_property
    def macd_signal(self) -> list[float]:
        return self._average(self.macd, self.settings.macd_signal_minutes)

    @cached_property
    def adx(self) -> list[float]:
        """Wilder's ADX, below zero while the sellers are the stronger side."""
        n, out = self.settings.adx_minutes, [0.0]
        up = down = span = strength = 0.0
        for i in range(1, len(self.close)):
            high, low, before = self.high[i], self.low[i], self.close[i - 1]
            rise, fall = high - self.high[i - 1], self.low[i - 1] - low
            up += (rise if rise > fall and rise > 0 else 0.0) - up / n
            down += (fall if fall > rise and fall > 0 else 0.0) - down / n
            span += max(high - low, abs(high - before), abs(low - before)) - span / n
            both = up + down if span else 0.0
            strength = (strength * (n - 1) + (100 * abs(up - down) / both if both else 0.0)) / n
            out.append(strength if up > down else -strength)
        return out

    @cached_property
    def upper_band(self) -> list[float | None]:
        """Upper Bollinger band; None until it has its full length."""
        n, out = self.settings.band_minutes, []
        for i in range(len(self.close)):
            if i + 1 < n:
                out.append(None)
                continue
            last = self.close[i + 1 - n:i + 1]
            middle = sum(last) / n
            spread = sqrt(sum((v - middle) ** 2 for v in last) / n)
            out.append(round(middle + self.settings.band_deviations * spread, EXACT_DIGITS))
        return out

    @cached_property
    def usual(self) -> list[float]:
        """Average shares of the minutes before this one; 0 for the first."""
        n, total, out = self.settings.usual_minutes, 0, []
        for i, shares in enumerate(self.volume):
            out.append(total / min(i, n) if i else 0.0)
            total += shares - (self.volume[i - n] if i >= n else 0)
        return out

    @cached_property
    def opening_high(self) -> float | None:
        """Highest price of the opening range; None when nothing traded in it."""
        return max((h for t, h in zip(self.minute, self.high, strict=True)
                    if self._open_minute <= t < self.opening_end), default=None)


@dataclass(frozen=True)
class Condition:
    """One entry rule on one stock: it holds when `compare(value(i), limit(i))`. The two numbers
    are what the apps show beside it; None means it cannot be judged yet, so it does not hold."""

    key: str
    value: Callable[[int], float | None]
    limit: Callable[[int], float | None]
    compare: Callable[[float, float], bool]

    def holds(self, i: int) -> bool:
        value = self.value(i)
        limit = self.limit(i)
        return value is not None and limit is not None and self.compare(value, limit)


def conditions(x: Lines, rules: EntryRules) -> list[Condition]:
    """The conditions that are on, in the order the apps list them."""
    close, before = x.close, x.stock.previous_close
    at_close = close.__getitem__
    out = [
        Condition("rise_percent", lambda i: (close[i] / before - 1) * 100,
                  lambda i: rules.rise_percent, ge),
        Condition("price_usd", at_close, lambda i: rules.price_usd, ge),
        Condition("traded_usd", x.traded.__getitem__, lambda i: rules.traded_usd, ge),
    ]
    if (n := rules.new_high_minutes) is not None:
        high = x.high
        out.append(Condition("new_high_minutes", at_close,
                             lambda i: max(high[i - n:i]) if i >= n else None, gt))
    if rules.above_opening_range:
        top, end, minute = x.opening_high, x.opening_end, x.minute
        out.append(Condition("above_opening_range", at_close,
                             lambda i: top if minute[i] >= end else None, gt))
    if rules.above_vwap:
        out.append(Condition("above_vwap", at_close, x.vwap.__getitem__, gt))
    if rules.trend_up:
        out.append(Condition("trend_up", x.fast.__getitem__, x.slow.__getitem__, gt))
    if (times := rules.volume_times) is not None:
        usual, volume = x.usual, x.volume
        out.append(Condition("volume_times",
                             lambda i: volume[i] / usual[i] if usual[i] else None,
                             lambda i: times, ge))
    if (far := rules.max_above_vwap_percent) is not None:
        vwap = x.vwap
        out.append(Condition("max_above_vwap_percent", lambda i: (close[i] / vwap[i] - 1) * 100,
                             lambda i: far, le))
    if (most := rules.max_rsi) is not None:
        out.append(Condition("max_rsi", x.rsi.__getitem__, lambda i: most, le))
    if rules.macd_up:
        macd = x.macd
        # Before this minute the averages still follow the first close more than the price.
        ready = x.settings.macd_slow_minutes + x.settings.macd_signal_minutes - 2
        out.append(Condition("macd_up", lambda i: macd[i] if i >= ready else None,
                             x.macd_signal.__getitem__, gt))
    if (least := rules.min_adx) is not None:
        adx, settled = x.adx, 2 * x.settings.adx_minutes
        out.append(Condition("min_adx", lambda i: adx[i] if i >= settled else None,
                             lambda i: least, ge))
    if rules.above_band:
        out.append(Condition("above_band", at_close, x.upper_band.__getitem__, gt))
    return out
