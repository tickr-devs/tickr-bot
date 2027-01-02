"""Point-in-time gainer gate around a strategy: the strategy is asked only from the minute a
pool symbol would have been a discovery candidate, as live, never earlier.

For a (symbol, session) in the pool, the symbol is eligible from the first completed M1 bar at
which BOTH hold, using bars up to that bar only, in each trading window of the day on its own:
- close >= the close the live gainers list ranks against x (1 + `gainer_change_percent` / 100):
  the previous session's last M1 close, in the post-market the day's own regular close
  (data/massive_lists.py), without which the post-market is refused, and
- the wrapped strategy's `session_liquidity` rules pass on the session's bars so far (live,
  discovery applies them to the active strategy's candidates; the spread rules need a quote
  and are left to the strategy's own evaluation).
Once eligible, it stays eligible for the rest of the window (live, a WATCH symbol stays on
the stream). An open simulated position is always passed through, so the strategy can manage
it. Every other bar gets IGNORE with one recorded check and the strategy is not called.

The wrapper is a backtest device, not a strategy: it never changes what the strategy decides
when it is asked, and its decisions carry the wrapped strategy's name and version.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import date, datetime
from decimal import Decimal

from tickr.backtest.replay.clock import ClockFor
from tickr.risk.timers import WindowKind
from tickr.strategy import indicators as ind
from tickr.strategy.base import Check, Decision, Strategy, SymbolContext, Verdict
from tickr.types import Bar, Quote

PERCENT = Decimal(100)
ONE = Decimal(1)
RULE_POOL = "backtest_pool_day"
RULE_PREVIOUS = "backtest_previous_close"
RULE_GAINER = "backtest_gainer_eligible"


class GainerGate:
    def __init__(self, inner: Strategy, pool_days: Collection[tuple[str, date]],
                 change_percent: Decimal, clock_for: ClockFor) -> None:
        self.inner = inner
        self.name = inner.name
        self.version = inner.version
        self.series_needs = getattr(inner, "series_needs", None)
        self._pool = frozenset(pool_days)
        self._factor = ONE + change_percent / PERCENT
        self._clock_for = clock_for
        # Keyed by the window's open only: the backtest builds one gate per symbol
        # (backtest/run.py).
        self._since: dict[datetime, datetime] = {}
        self._scanned: dict[datetime, int] = {}  # window bars already found not eligible
        # The latest regular bar's day and close, which the post-market's list ranks against.
        self._regular: tuple[date, Decimal] | None = None
        self._post: dict[datetime, bool] = {}  # by the window's open: is it the post-market

    def _ignore(self, context: SymbolContext, check: Check) -> Decision:
        return Decision(self.name, self.version, context.symbol, Verdict.IGNORE, (check,))

    def _eligible_since(self, context: SymbolContext, base: Decimal) -> datetime | None:
        """Start of the first bar of the window at which the symbol became eligible, its change
        measured from `base`."""
        opened = context.session_open
        if opened is None:
            raise ValueError("the gainer gate needs the window's open (session_open)")
        known = self._since.get(opened)
        if known is not None:
            return known
        level = base * self._factor
        session = ind.current_session(context.bars)
        for i in range(self._scanned.get(opened, 0), len(session)):
            bar = session[i]
            if bar.close >= level and all(
                    c.passed for c in self.inner.session_liquidity(session[:i + 1])):
                self._since[opened] = bar.start
                return bar.start
        self._scanned[opened] = len(session)
        return None

    def _in_post_market(self, context: SymbolContext, day: date) -> bool:
        opened = context.session_open
        if not context.extended or opened is None:
            return False
        if opened not in self._post:
            window = self._clock_for(day).window_at(opened)
            self._post[opened] = window is not None and window.kind is WindowKind.POST
        return self._post[opened]

    def _ranked_against(self, context: SymbolContext, day: date) -> Decimal | str:
        """The close the live gainers list measures the change from in this window, or why there
        is none."""
        if self._in_post_market(context, day):
            if self._regular is None or self._regular[0] != day:
                return "no regular close of the day"
            return self._regular[1]
        if not context.prior_sessions or not context.prior_sessions[-1]:
            return "no previous session bars"
        return context.prior_sessions[-1][-1].close

    def quote_liquidity(self, quote: Quote) -> tuple[Check, ...]:
        return self.inner.quote_liquidity(quote)

    def session_liquidity(self, session_bars: Sequence[Bar]) -> tuple[Check, ...]:
        return self.inner.session_liquidity(session_bars)

    def evaluate(self, context: SymbolContext) -> Decision:
        if context.bars and not context.extended:
            self._regular = (ind.ny_date(context.bars[-1]), context.bars[-1].close)
        if context.position is not None or not context.bars:
            return self.inner.evaluate(context)
        day = ind.ny_date(context.bars[-1])
        if (context.symbol, day) not in self._pool:
            return self._ignore(context, Check(RULE_POOL, None, "is", None, False,
                                               "not a pool day"))
        base = self._ranked_against(context, day)
        if isinstance(base, str):
            return self._ignore(context, Check(RULE_PREVIOUS, None, "is", None, False, base))
        if self._eligible_since(context, base) is None:
            change = (context.bars[-1].close / base - ONE) * PERCENT
            return self._ignore(context, Check(RULE_GAINER, change, ">=",
                                               (self._factor - ONE) * PERCENT, False,
                                               "change vs the list's base close; strategy's "
                                               "session liquidity"))
        return self.inner.evaluate(context)
