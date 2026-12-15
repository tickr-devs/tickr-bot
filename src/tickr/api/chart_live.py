"""GET /chart/live?symbol=: the newest minutes of one symbol from the bot's stream, laid by the
apps over GET /chart's 1m candles, which come from Massive's REST a minute or two behind
(runtime/chart_live.py has the bot's side, docs/api.md "GET /chart/live").

Each answer records that the symbol is asked for now and writes `<[chart] live_dir>/wants.json`
when the symbol is new there or its last write is `live_write_seconds` old, so the bot follows a
symbol while an app watches it and drops it `live_want_seconds` after the last ask. A new symbol
past `live_max_symbols` charted at once is refused (unavailable) until one lapses. The answer is
the bot's `minutes.json` as last written, placed in the sessions by the calendar as /chart's
candles are; a file older than `live_stale_seconds` (the bot stopped) is refused, never served
as live."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from tickr.api import contract
from tickr.api.causes import safe_cause
from tickr.api.chart import CHART_SESSIONS, CHART_SYMBOL, POST, PRE, REGULAR, ChartRefused
from tickr.api.contract import ChartBarV1, ChartLiveResponseV1, LiveMinute
from tickr.calendar import CalendarRefused, SessionCalendar
from tickr.config import Config

WANTS_FILE = "wants.json"  # one name with runtime.chart_live
MINUTES_FILE = "minutes.json"
MINUTE = timedelta(minutes=1)


@dataclass(frozen=True)
class LiveChartSettings:
    wants_path: Path
    minutes_path: Path
    write_every: timedelta
    want_for: timedelta
    most: int
    stale: timedelta
    calendar_dir: Path

    @classmethod
    def from_config(cls, cfg: Config) -> LiveChartSettings:
        chart = cfg.chart
        folder = cfg.root / cfg.run.data_dir / chart.live_dir
        return cls(wants_path=folder / WANTS_FILE, minutes_path=folder / MINUTES_FILE,
                   write_every=timedelta(seconds=float(chart.live_write_seconds)),
                   want_for=timedelta(seconds=float(chart.live_want_seconds)),
                   most=chart.live_max_symbols,
                   stale=timedelta(seconds=float(chart.live_stale_seconds)),
                   calendar_dir=(cfg.root / cfg.session.calendar_file).parent)


def minute_of(instant: datetime) -> datetime:
    return instant.replace(second=0, microsecond=0)


def placed(calendar: SessionCalendar, minute: LiveMinute) -> ChartBarV1 | None:
    """The minute as a 1m candle in its part of the day; None when it lies outside the
    calendar's sessions."""
    day = calendar.day_at(minute.start)
    if not day.premarket_open <= minute.start < day.extended_close:
        return None
    part = (PRE if minute.start < day.regular_open
            else REGULAR if minute.start < day.regular_close else POST)
    return ChartBarV1(minute.start, minute.open, minute.high, minute.low, minute.close,
                      minute.volume, extended=part != REGULAR, session=CHART_SESSIONS[part])


class LiveCharts:
    """Answers GET /chart/live (module text). Thread safe: the asked-for symbols and the wants
    file under one lock."""

    def __init__(self, settings: LiveChartSettings) -> None:
        self.settings = settings
        self._lock = threading.Lock()
        self._asked: dict[str, datetime] = {}
        self._written: datetime | None = None
        self._calendar: SessionCalendar | None = None

    def _ask(self, symbol: str, now: datetime) -> None:
        """Record the ask; write the wants file when the symbol is new or the last write is
        `write_every` old. ChartRefused when a new symbol is one past `most`."""
        settings = self.settings
        with self._lock:
            self._asked = {s: at for s, at in self._asked.items()
                           if now - at <= settings.want_for}
            new = symbol not in self._asked
            if new and len(self._asked) >= settings.most:
                raise ChartRefused("unavailable", f"{settings.most} symbols are charted live "
                                   "at once; this one is served when one of them lapses")
            self._asked[symbol] = now
            if new or self._written is None or now - self._written >= settings.write_every:
                wants = tuple(contract.ChartWant(s, at) for s, at in sorted(self._asked.items()))
                settings.wants_path.parent.mkdir(parents=True, exist_ok=True)
                contract.write_chart_wants(settings.wants_path,
                                           contract.ChartWantsV1(now, wants))
                self._written = now

    def _calendar_(self) -> SessionCalendar:
        with self._lock:
            if self._calendar is None:
                self._calendar = SessionCalendar.load(self.settings.calendar_dir)
            return self._calendar

    def answer(self, symbol: str, now: datetime) -> ChartLiveResponseV1:
        """The symbol's newest minutes, or ChartRefused (bad_request, unavailable)."""
        if not CHART_SYMBOL.match(symbol):
            raise ChartRefused("bad_request", f"symbol {symbol!r} is not an upper-case US ticker")
        try:
            self._ask(symbol, now)
        except OSError as exc:
            raise ChartRefused("unavailable",
                               f"the charted symbols could not be written ({safe_cause(exc)})"
                               ) from None
        try:
            document = contract.read_chart_live(self.settings.minutes_path)
        except FileNotFoundError:
            raise ChartRefused("unavailable",
                               "the bot has not written its chart minutes") from None
        except (contract.ContractError, OSError) as exc:
            raise ChartRefused("unavailable",
                               f"chart minutes file is invalid ({safe_cause(exc)})") from None
        if now - document.written_at > self.settings.stale:
            raise ChartRefused("unavailable", "the bot's chart minutes are not current (it is "
                               "not running or cannot write them)")
        minutes = next((s.minutes for s in document.symbols if s.symbol == symbol), ())
        try:
            calendar = self._calendar_()
            candles = [c for c in (placed(calendar, m) for m in minutes) if c is not None]
        except CalendarRefused as exc:
            raise ChartRefused("unavailable", f"calendar: {safe_cause(exc)}") from None
        current = minute_of(now)
        forming = next((c for c in candles if c.start == current), None)
        closed = tuple(c for c in candles if c.start < current)
        return ChartLiveResponseV1(served_at=now, symbol=symbol, written_at=document.written_at,
                                   closed=closed, forming=forming,
                                   forming_ends_at=current + MINUTE)
