"""Whether the bot's trading day keeps the server busy, by the session calendar."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from tickr.calendar import CalendarCause, CalendarRefused, SessionCalendar

NO_SESSION = (CalendarCause.WEEKEND, CalendarCause.HOLIDAY)


def trading_until(calendar: Path, now: datetime) -> datetime | None:
    """The extended close of the trading day `now` is in; None outside one. A calendar that cannot
    say raises `CalendarRefused`."""
    try:
        day = SessionCalendar.load(calendar).day_at(now)
    except CalendarRefused as exc:
        if exc.cause in NO_SESSION:
            return None
        raise
    return day.extended_close if day.in_trading_day(now) else None
