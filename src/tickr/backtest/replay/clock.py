"""One day's clock of a replay: the bot's own trading windows of a New York date.

The CLI builds it from `config/bot.toml [session]` plus the session calendar with
`risk.timers.trading_windows`, the function the live bot uses, so the pre-market, the regular
session, the post-market, the hand-overs between them, half days and closures come from the same
source. A date the calendar refuses (weekend, holiday, outside coverage) refuses the replay: bars
on such a day are bad data.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from tickr.backtest.replay.errors import ReplayError
from tickr.calendar import CalendarRefused, SessionCalendar
from tickr.config import SessionConfig
from tickr.risk.timers import TradingWindow, WindowKind, trading_windows, window_at
from tickr.types import Bar, TradingSession

ONE_DAY = timedelta(days=1)


@dataclass(frozen=True)
class SessionClock:
    """The day's trading windows, in time order. `extended_strategies`: the strategies asked
    outside the regular session, None = every one (a recorded decision, which the bot already
    took). `entries_refused` names why no entry may be taken."""

    windows: tuple[TradingWindow, ...]
    extended_strategies: frozenset[str] | None = None
    entries_refused: str | None = None

    def window_at(self, instant: datetime) -> TradingWindow | None:
        return window_at(self.windows, instant)

    def asks(self, strategy: str, window: TradingWindow) -> bool:
        """True when the bot runs `strategy` in `window`."""
        return (window.kind is WindowKind.REGULAR or self.extended_strategies is None
                or strategy in self.extended_strategies)

    def flatten_of(self, window: TradingWindow) -> datetime:
        """When a trade entered in `window` is closed: the flatten of the first window from it on
        that does not hand its trades over."""
        later = self.windows[self.windows.index(window):]
        return next(w.flatten for w in later if w.flatten is not None)

    def regular(self, bars: Sequence[Bar]) -> tuple[Bar, ...]:
        """The regular session's bars: what the bot keeps as a symbol's history."""
        return tuple(b for b in bars if (w := self.window_at(b.start)) is not None
                     and w.kind is WindowKind.REGULAR)


ClockFor = Callable[[date], SessionClock]


def calendar_clock(calendar: SessionCalendar, session: SessionConfig,
                   extended_strategies: Collection[str] | None = None) -> ClockFor:
    """Clock per NY date from the calendar and bot.toml: `[session]`, and for strategies that are
    asked anew `[strategy] extended_hours_strategies`."""
    asked = None if extended_strategies is None else frozenset(extended_strategies)

    def clock_for(ny_date: date) -> SessionClock:
        try:
            day = calendar.day(ny_date)
            windows = trading_windows(day, session)
        except CalendarRefused as exc:
            raise ReplayError(f"calendar refuses {ny_date.isoformat()}: {exc}") from exc
        refused = None
        if day.half_day and not session.half_days_enabled:
            refused = "half day: trading disabled"
        return SessionClock(windows, asked, refused)

    return clock_for


def fixed_clock(zone: ZoneInfo, regular_open: time, last_entry: time, flatten: time) -> ClockFor:
    """One window with the same wall-clock times every day, from `regular_open` to midnight
    (tests and ad-hoc runs without a calendar)."""

    def clock_for(ny_date: date) -> SessionClock:
        def at(wall: time) -> datetime:
            return datetime.combine(ny_date, wall, zone)

        opens, last, flat = at(regular_open), at(last_entry), at(flatten)
        if not opens < last <= flat:
            raise ReplayError(
                "session clock must satisfy regular_open < last_entry <= flatten: "
                f"{opens.isoformat()} / {last.isoformat()} / {flat.isoformat()}"
            )
        midnight = datetime.combine(ny_date + ONE_DAY, time(), zone)
        return SessionClock((TradingWindow(
            WindowKind.REGULAR, opens, opens, last, flat, midnight, TradingSession.REGULAR,
            Decimal(1)),))

    return clock_for
