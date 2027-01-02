"""Shared fakes for backtest tests: a scripted history source and bar builders."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from baseline import load_baseline

from tickr.backtest.days import BACKTEST_DAYS, FORMAT, DayHeader, Stock, write_before, write_day
from tickr.backtest.days import Bar as DayBar
from tickr.backtest.massive import ACTIVE, DailyBar, Instrument, InstrumentPage
from tickr.calendar import SessionCalendar, ny_date_of
from tickr.types import Bar

ROOT = Path(__file__).resolve().parents[2]
NY = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")


def cfg():
    """The baseline config (tests/baseline.py): price-action-v3 is the active strategy."""
    return load_baseline()


def calendar() -> SessionCalendar:
    c = cfg()
    return SessionCalendar.load((c.root / c.session.calendar_file).parent)


def row(symbol: str, sub="CS", exchange="XNAS", currency="USD", iid=None, status=ACTIVE):
    return Instrument(iid or f"id-{symbol}", symbol, exchange, currency, sub, status)


def minute(day: date, index: int) -> datetime:
    return (datetime.combine(day, time(9, 30), NY) + timedelta(minutes=index)).astimezone(UTC)


def flat_bars(symbol: str, day: date, price: str = "10", volume: str = "1000",
              count: int = 390) -> list[Bar]:
    p = Decimal(price)
    return [Bar(symbol, minute(day, i), p, p, p, p, Decimal(volume)) for i in range(count)]


@dataclass
class FakeHistory:
    """`traded`: each session's daily bars by symbol; `adjusted`: the sessions whose split-adjusted
    bars differ from them."""

    pages: dict
    traded: dict[date, dict[str, DailyBar]]
    minutes: dict[str, list[Bar]]
    adjusted: dict[date, dict[str, DailyBar]] = field(default_factory=dict)
    requests: int = 0

    def __post_init__(self):
        self.calls: list[tuple] = []

    def instruments(self, sub_category: str, key: str | None) -> InstrumentPage:
        self.requests += 1
        self.calls.append(("instruments", sub_category, key))
        return self.pages[key]

    def market_day(self, day: date, adjusted: bool) -> dict[str, DailyBar]:
        self.requests += 1
        self.calls.append(("daily", day, adjusted))
        return (self.adjusted if adjusted and day in self.adjusted else self.traded)[day]

    def minute_bars(self, symbol: str, start: datetime, end: datetime) -> list[Bar]:
        self.requests += 1
        self.calls.append(("minutes", symbol, start, end))
        return sorted((b for b in self.minutes.get(symbol, []) if start <= b.start < end),
                      key=lambda b: b.start)


def daily_bar(symbol: str, high: str = "10", close: str = "10", volume: str = "1000000",
              ) -> DailyBar:
    return DailyBar(symbol, Decimal(10), Decimal(high), min(Decimal(10), Decimal(close)),
                    Decimal(close), Decimal(volume))


def packed(bars: Iterable[Bar]) -> tuple[DayBar, ...]:
    return tuple(DayBar(at.hour * 60 + at.minute, *map(float, (b.open, b.high, b.low, b.close)),
                        int(b.volume))
                 for b in bars for at in [b.start.astimezone(NY)])


def write_strategy_day(root: Path, day: date, stocks: dict[str, list[Bar]],
                       previous_close: float = 20.0, *, live: bool = True,
                       min_high_percent: float = 5.0) -> None:
    """Both files of one day from each stock's bars: those of `day`, and of the sessions before."""
    days, before = [], []
    for symbol, bars in stocks.items():
        by_day: dict[date, list[Bar]] = {}
        for bar in bars:
            by_day.setdefault(ny_date_of(bar.start), []).append(bar)
        own = packed(by_day.pop(day))
        days.append(Stock(symbol, previous_close, own[-1].close, own))
        before.append((symbol, {d: packed(found) for d, found in by_day.items()}))
    folder = root / BACKTEST_DAYS
    write_before(folder, day, before, live=live)
    write_day(folder, DayHeader(FORMAT, day.isoformat(), (day - timedelta(days=1)).isoformat(),
                                570, 960, 1, 0, 0, 0, min_high_percent, 1.0, 1e6, True,
                                len(days)), days, live=live)
