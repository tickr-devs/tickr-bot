"""Chart bars from Massive's REST aggregates (`MassiveHistory`), for the chart feed only.

`history_bars(symbol, span, end, count)` of the `MarketData` protocol, read from
`/v2/aggs/ticker/<symbol>/range/1/<minute|day>/<from>/<to>` on `[massive] api_host` through
the model's REST client (`tickr.model.massive.Reference`: the key by its variable NAME, sent only
in the request header, a next page only to the same https host), with the chart's own timeout
(`[chart] read_timeout_seconds`) and `[chart] bars_per_request` as the page size. It never opens
a WebSocket: Massive allows one stocks socket per account, and the bot holds it.

- M1: unadjusted minute bars (a settled chart day is cached for good, so its bars must never be
  rescaled), every session of the day. The window asked is the `count` minutes before `end`, so
  it holds at most `count` bars. Each bar is labelled PRE, RTH or ATH by the session calendar
  (half days included); a bar outside the day's sessions (a print before 04:00 or after 20:00
  ET), or on a day the calendar refuses, is left out: no chart day holds it.
- D: split-adjusted daily bars of the `count` calendar days before `end` (at most `count` bars),
  without a session label. A settled day's bar starts at New York midnight of its date. A fresh
  day's bar comes stamped 21:00 ET of the evening before, and keeps that stamp into the next
  day (Monday's was still stamped Sunday 21:00 at 04:20 ET on Tuesday). Both stamps fall on the
  bar's own date in UTC, so a bar stamped the evening before is moved to New York midnight of
  its UTC date, when that is a trading day whose pre-market has opened and no settled bar of
  that date came. Any other bar not at midnight names no date it can be placed on and is left
  out, never shown on a wrong day.

Bars start strictly before `end` and come oldest first, at most `count` of them. A failed or
unreadable read is `HistoryUnavailable` with one cause; nothing is retried.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from tickr.calendar import NEW_YORK, CalendarRefused, MarketDay, SessionCalendar, ny_date_of
from tickr.config import Config
from tickr.data.base import BarSpan, MarketDataError, SessionBar
from tickr.model.errors import ModelRefused
from tickr.model.massive import MS_PER_S, Reference
from tickr.types import Bar

PROVIDER = "massive"
PRE, REGULAR, POST = "PRE", "RTH", "ATH"  # the labels api/chart.py checks
# Massive aggregate timespans per bar size, and whether the bars are split-adjusted.
TIMESPANS: Mapping[BarSpan, tuple[str, str, timedelta]] = {
    BarSpan.M1: ("minute", "false", timedelta(minutes=1)),
    BarSpan.D: ("day", "true", timedelta(days=1)),
}
# Massive aggregate row keys: o, h, l, c, v and t = the bar's start in Unix ms.
PRICE_KEYS = ("o", "h", "l", "c")


class HistoryUnavailable(MarketDataError):
    """A chart bars read from Massive failed or answered rows it could not read."""

    def __init__(self, cause: str, detail: str) -> None:
        super().__init__(f"{cause}: {detail}")
        self.cause = cause
        self.detail = detail


def _decimal(row: Mapping[str, Any], key: str) -> Decimal:
    value = row[key]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(key)
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError(key)
    return number


def bar_of(symbol: str, row: Any) -> Bar:
    """One Massive aggregate row -> Bar; TypeError, KeyError or ValueError if malformed."""
    if not isinstance(row, dict):
        raise TypeError("row")
    start = row["t"]
    if isinstance(start, bool) or not isinstance(start, int):
        raise TypeError("t")
    o, h, low, c = (_decimal(row, k) for k in PRICE_KEYS)
    return Bar(symbol, datetime.fromtimestamp(start / MS_PER_S, UTC), o, h, low, c,
               _decimal(row, "v"))


class MassiveHistory:
    """`history_bars` and `provider` of `MarketData`, as the chart feed uses them."""

    def __init__(self, cfg: Config, reference: Reference | None = None,
                 calendar: Callable[[], SessionCalendar] | None = None) -> None:
        # The chart's own timeout, and its bars_per_request as the page size, so one read is
        # one request that ends before the API stops waiting ([chart] feed_answer_timeout_seconds).
        # A second page is refused (reference_incomplete), never followed: count <= the page.
        chart_reads = replace(cfg.massive, http_timeout_seconds=cfg.chart.read_timeout_seconds,
                              page_limit=cfg.chart.bars_per_request, max_pages=1)
        self.reference = reference or Reference(replace(cfg, massive=chart_reads))
        folder = (cfg.root / cfg.session.calendar_file).parent
        self._load_calendar = calendar or (lambda: SessionCalendar.load(folder))
        self._calendar: SessionCalendar | None = None

    @property
    def provider(self) -> str:
        return PROVIDER

    def history_bars(self, symbol: str, span: BarSpan, end: datetime,
                     count: int) -> list[SessionBar]:
        if end.tzinfo is None or end.utcoffset() is None:
            raise ValueError(f"naive end time {end!r}")
        timespan, adjusted, step = TIMESPANS[span]
        first = end - step * count
        path = (f"/v2/aggs/ticker/{urllib.parse.quote(symbol, safe='')}/range/1/{timespan}/"
                f"{int(first.timestamp() * MS_PER_S)}/{int(end.timestamp() * MS_PER_S) - 1}")
        try:
            rows = self.reference.listing(path, {"adjusted": adjusted, "sort": "asc"})
        except ModelRefused as exc:
            raise HistoryUnavailable(exc.cause, f"{symbol} {span.value} bars") from None
        try:
            bars = sorted((bar_of(symbol, row) for row in rows), key=lambda b: b.start)
        except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
            raise HistoryUnavailable("aggregates_unreadable",
                                     f"{symbol} {span.value} bars ({type(exc).__name__})") \
                from None
        kept = [b for b in bars if first <= b.start < end][-count:]
        if span is BarSpan.D:
            return [SessionBar(b, None) for b in self._dated(kept, end)]
        labelled = [(b, self._label(b.start)) for b in kept]
        return [SessionBar(b, label) for b, label in labelled if label is not None]

    def _dated(self, bars: list[Bar], end: datetime) -> list[Bar]:
        """Daily bars at New York midnight, each on the date its stamp names (module
        docstring); a bar that names no date it can be placed on is left out. Two bars
        stamped in one evening both stay: the chart refuses two bars on one date."""
        settled = {ny_date_of(b.start) for b in bars if _at_ny_midnight(b.start)}
        dated = []
        for bar in bars:
            if _at_ny_midnight(bar.start):
                dated.append(bar)
                continue
            day = bar.start.astimezone(UTC).date()
            if day not in settled and self._stamped_the_evening_before(bar.start, day, end):
                dated.append(replace(bar, start=datetime.combine(day, time(), NEW_YORK)))
        return dated

    def _stamped_the_evening_before(self, start: datetime, day: date, end: datetime) -> bool:
        """Whether `start` lies in the New York day before `day` and `day` is a trading day
        whose pre-market has opened by `end`."""
        if ny_date_of(start) != day - timedelta(days=1):
            return False
        try:
            return end >= self._day(day).premarket_open
        except CalendarRefused:
            return False

    def _day(self, day: date) -> MarketDay:
        """The calendar's trading day (CalendarRefused on a weekend or holiday); a calendar that
        cannot be loaded refuses the read."""
        try:
            if self._calendar is None:
                self._calendar = self._load_calendar()
        except CalendarRefused as exc:
            raise HistoryUnavailable("calendar_unavailable", exc.cause.value) from None
        return self._calendar.day(day)

    def _label(self, start: datetime) -> str | None:
        """PRE, RTH or ATH by the calendar; None outside the day's sessions or on a day the
        calendar refuses (weekend, holiday). A calendar that cannot be loaded refuses the read."""
        try:
            day = self._day(ny_date_of(start))
        except CalendarRefused:
            return None
        if not day.premarket_open <= start < day.extended_close:
            return None
        if start < day.regular_open:
            return PRE
        return REGULAR if start < day.regular_close else POST


def _at_ny_midnight(start: datetime) -> bool:
    """Whether a daily bar starts at New York midnight, the start of the date it stands for."""
    local = start.astimezone(NEW_YORK)
    return local == local.replace(hour=0, minute=0, second=0, microsecond=0)
