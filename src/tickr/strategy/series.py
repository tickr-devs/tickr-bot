"""One symbol's bars as running indicator state: each bar is folded in once, and the values a
strategy reads (EMA, ATR, session VWAP, session dollar volume, relative volume, the latest bars)
come out without walking the history again.

`SymbolSeries` gives exactly the values of the functions in `tickr.strategy.indicators` over the
same bars: the same Decimal operations in the same order, only kept between bars instead of
recomputed (tests/strategy/test_series.py checks equality on random bars). So a strategy that
reads a series decides the same whether the series was kept and appended one completed minute at
a time (the bot; the replay, and the backtest and research that run through it) or built from a
whole bar list at once (`SymbolSeries.of`: a strategy whose context carries no series, or one
that does not cover its needs).

What a series keeps is what the strategy asked for in its `SeriesNeeds`: the EMA and ATR
periods it reads, how many latest bars (of any session) and latest bars of the current session
its setups look at, and the prior sessions' cumulative volume by minute for relative volume.
Older bars are folded into the state and not kept. The prior sessions are kept as one summed
cumulative-volume profile (one number per distinct bar time of those sessions, a few hundred),
so a series is some tens of kilobytes whatever the history length.

The current session is the trailing bars that share the New York date of the latest bar
(`indicators.current_session`): its sums restart when a bar of a new date is appended.

A bar of another symbol, or one that does not start after the latest, makes the series
inconsistent (`consistent` False, for good): the strategy refuses on that, as it does on a bar
list out of order.
"""

from __future__ import annotations

import bisect
import copy
from array import array
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, time
from decimal import Decimal

from tickr.strategy.indicators import NEW_YORK, THREE, TWO, ZERO
from tickr.types import Bar


@dataclass(frozen=True)
class SeriesNeeds:
    """What a strategy reads of a series."""

    ema_periods: tuple[int, ...]
    """EMA lengths over the closes of every bar (history included)."""
    atr_periods: tuple[int, ...]
    """Wilder ATR lengths over every bar (history included)."""
    tail_bars: int
    """Latest bars kept, of any session (the setups' windows)."""
    session_tail_bars: int
    """Latest bars of the current session kept."""
    volume_sessions: int = 0
    """Prior sessions relative volume averages over (0: relative volume not read)."""

    def covers(self, other: SeriesNeeds) -> bool:
        """True when a series kept for these needs serves `other` too."""
        return (set(other.ema_periods) <= set(self.ema_periods)
                and set(other.atr_periods) <= set(self.atr_periods)
                and other.tail_bars <= self.tail_bars
                and other.session_tail_bars <= self.session_tail_bars
                and other.volume_sessions in (0, self.volume_sessions))


class _Ema:
    __slots__ = ("alpha", "value")

    def __init__(self, period: int) -> None:
        self.alpha = TWO / (period + 1)
        self.value: Decimal | None = None

    def add(self, close: Decimal) -> None:
        prev = self.value
        self.value = close if prev is None else prev + (close - prev) * self.alpha


class _Atr:
    """`indicators.atr_series`: the simple average of the first `period` true ranges, then
    Wilder's smoothing."""

    __slots__ = ("period", "seen", "first_sum", "value")

    def __init__(self, period: int) -> None:
        self.period = period
        self.seen = 0
        self.first_sum = ZERO
        self.value: Decimal | None = None

    def add(self, true_range: Decimal) -> None:
        self.seen += 1
        if self.seen < self.period:
            self.first_sum += true_range
            return
        if self.value is None:
            self.value = (self.first_sum + true_range) / self.period
        else:
            self.value = (self.value * (self.period - 1) + true_range) / self.period


WHOLE_LIMIT = 2**63  # a signed 64-bit array item holds whole numbers below this


@dataclass(frozen=True)
class _Profile:
    """The prior sessions' cumulative volume by New York time, summed over the sessions that
    relative volume averages: `sums[i]` is `sum(cumulative_volume_until(session, times[i]) for
    session in used)`, the numerator `indicators.relative_volume` divides by their count, for
    every time a bar of a used session starts at (in microseconds of the day). Between two such
    times the sum is the earlier one's; before the first it is zero. One entry per distinct bar
    time, so a series keeps a few hundred numbers instead of the sessions' bars."""

    times: array[int]
    sums: array[int] | tuple[Decimal, ...]
    """Whole numbers written without exponent (as stock volumes are) as integers, 8 bytes each;
    anything else as the Decimals themselves."""

    @classmethod
    def of(cls, sessions: Sequence[Sequence[Bar]]) -> _Profile:
        per_session = []
        for bars in sessions:
            # each session's volume by time, in time order (a bar list out of order sums the
            # same whole-number volumes, Decimal addition being exact for them)
            timed = sorted((_micros(bar.start.astimezone(NEW_YORK).time()), bar.volume)
                           for bar in bars)
            times, volumes, total = [], [], ZERO
            for at, volume in timed:
                total += volume
                times.append(at)
                volumes.append(total)
            per_session.append((times, volumes))
        every = sorted({at for times, _ in per_session for at in times})
        sums = []
        for at in every:
            total = ZERO
            for times, volumes in per_session:
                index = bisect.bisect_right(times, at)
                total += volumes[index - 1] if index else ZERO
            sums.append(total)
        whole = all(v.as_tuple().exponent == 0 and abs(v) < WHOLE_LIMIT for v in sums)
        return cls(array("q", every), array("q", (int(v) for v in sums)) if whole
                   else tuple(sums))

    def until(self, at: time) -> Decimal:
        """The sum over the used sessions of their volume at or before `at`."""
        index = bisect.bisect_right(self.times, _micros(at))
        if not index:
            return ZERO
        value = self.sums[index - 1]
        return value if isinstance(value, Decimal) else Decimal(value)


def _micros(at: time) -> int:
    """Microseconds since midnight: orders New York times as `time` comparison does."""
    return ((at.hour * 60 + at.minute) * 60 + at.second) * 1_000_000 + at.microsecond


class SymbolSeries:
    """Running state of one symbol's bars (module text). Not thread safe: one owner appends."""

    def __init__(self, symbol: str, needs: SeriesNeeds,
                 prior_sessions: Sequence[Sequence[Bar]] = ()) -> None:
        self.symbol = symbol
        self.needs = needs
        self.prior_count = len(prior_sessions)
        used = needs.volume_sessions
        self._profile = (_Profile.of(prior_sessions[-used:])
                         if used and len(prior_sessions) >= used else None)
        self.count = 0
        self.consistent = True
        self._emas = {p: _Ema(p) for p in needs.ema_periods}
        self._atrs = {p: _Atr(p) for p in needs.atr_periods}
        self._tail: deque[Bar] = deque(maxlen=needs.tail_bars)
        self._session_tail: deque[Bar] = deque(maxlen=needs.session_tail_bars)
        self._session_date: date | None = None
        self._session_time: time | None = None  # New York time of the latest bar
        self.session_count = 0
        self.session_volume = ZERO
        self.session_dollar_volume = ZERO
        self._session_price_volume = ZERO

    @classmethod
    def of(cls, symbol: str, bars: Iterable[Bar], prior_sessions: Sequence[Sequence[Bar]],
           needs: SeriesNeeds) -> SymbolSeries:
        """A series of `bars` (oldest first) with the prior sessions for relative volume."""
        series = cls(symbol, needs, prior_sessions)
        series.extend(bars)
        return series

    def copy(self) -> SymbolSeries:
        """An independent series in the same state (the prior sessions' profiles are shared:
        they never change)."""
        twin = copy.copy(self)
        twin._emas = {p: copy.copy(e) for p, e in self._emas.items()}
        twin._atrs = {p: copy.copy(a) for p, a in self._atrs.items()}
        twin._tail = deque(self._tail, maxlen=self._tail.maxlen)
        twin._session_tail = deque(self._session_tail, maxlen=self._session_tail.maxlen)
        return twin

    def extend(self, bars: Iterable[Bar]) -> None:
        for bar in bars:
            self.append(bar)

    def append(self, bar: Bar) -> None:
        """Fold in the next completed bar."""
        previous = self._tail[-1] if self._tail else None
        if bar.symbol != self.symbol or (previous is not None and bar.start <= previous.start):
            self.consistent = False
        if previous is None:
            true_range = bar.high - bar.low
        else:
            prev_close = previous.close
            true_range = max(bar.high - bar.low, abs(bar.high - prev_close),
                             abs(bar.low - prev_close))
        for ema in self._emas.values():
            ema.add(bar.close)
        for atr in self._atrs.values():
            atr.add(true_range)
        local = bar.start.astimezone(NEW_YORK)
        if local.date() != self._session_date:
            self._session_date = local.date()
            self._session_tail.clear()
            self.session_count = 0
            self.session_volume = ZERO
            self.session_dollar_volume = ZERO
            self._session_price_volume = ZERO
        self._session_time = local.time()
        self.session_count += 1
        self.session_volume += bar.volume
        self.session_dollar_volume += bar.close * bar.volume
        self._session_price_volume += (bar.high + bar.low + bar.close) / THREE * bar.volume
        self._session_tail.append(bar)
        self._tail.append(bar)
        self.count += 1

    # --- reads ------------------------------------------------------------------------------

    @property
    def last(self) -> Bar:
        return self._tail[-1]

    def tail(self) -> tuple[Bar, ...]:
        """The latest `needs.tail_bars` bars (fewer when the series is shorter), oldest first."""
        return tuple(self._tail)

    def session_tail(self) -> tuple[Bar, ...]:
        """The latest `needs.session_tail_bars` bars of the current session, oldest first."""
        return tuple(self._session_tail)

    def ema(self, period: int) -> Decimal | None:
        """`indicators.ema_series(closes, period)[-1]`; None before the first bar."""
        return self._emas[period].value

    def atr(self, period: int) -> Decimal | None:
        """`indicators.atr_series(bars, period)[-1]`; None before `period` bars."""
        return self._atrs[period].value

    def vwap(self) -> Decimal | None:
        """`indicators.vwap_series(current session)[-1]`; None while its volume is zero."""
        if self.session_volume <= ZERO:
            return None
        return self._session_price_volume / self.session_volume

    def relative_volume(self, sessions: int) -> Decimal | None:
        """`indicators.relative_volume(current session, prior sessions, sessions)`, for the
        `needs.volume_sessions` sessions (ValueError for another count)."""
        if sessions != self.needs.volume_sessions:
            raise ValueError(f"kept for {self.needs.volume_sessions} sessions, {sessions} asked")
        if self.session_count == 0 or self._profile is None:
            return None
        assert self._session_time is not None
        average = self._profile.until(self._session_time) / sessions
        if average <= ZERO:
            return None
        return self.session_volume / average
