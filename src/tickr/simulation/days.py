"""Day files: one past session of the whole market, small enough to keep years of them.

`<folder>/YYYY-MM-DD.jsonl.gz` is gzipped JSON lines: the header (`DayHeader`), then one line per
stock kept (`Stock`), biggest rise first. The header stands alone at the top, so listing the days
reads one line of each file. A minute is six whole numbers, each price in 1/10000 dollar:

    minutes since the previous bar, close minus the previous close,
    open, high and low minus this close, shares

Trades can be priced finer than that (a midpoint of two quotes): `on_grid` rounds them, and a price
written here must already be rounded. A minute without a trade has no bar. Times are minutes since
midnight in New York.

A day of the sealed exam window (config/research.toml) is refused when written and when read: the
simulation exists to choose rules, and a day used for choosing can no longer examine anything.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import zlib
from collections.abc import Iterator
from dataclasses import asdict, dataclass, fields
from datetime import date
from pathlib import Path
from typing import Any

from tickr.research.sealed import SealedWindowRefused, load, refuse_sealed
from tickr.simulation.errors import SimulationRefused
from tickr.simulation.files import write_whole

FORMAT = "tickr-simulation-day-v1"
SUFFIX = ".jsonl.gz"
NAME = re.compile(r"(\d{4}-\d{2}-\d{2})\.jsonl\.gz")
# Prices are kept in 1/10000 dollar, the finest step of a US stock quote.
PRICE_UNITS = 10_000
FIELDS_PER_BAR = 6
MINUTES_PER_DAY = 24 * 60


@dataclass(frozen=True, slots=True)
class Bar:
    """One traded minute: `minute` is its start, so the bar is known one minute later."""

    minute: int
    open: float
    high: float
    low: float
    close: float
    volume: int


@dataclass(frozen=True)
class DayHeader:
    format: str
    day: str
    previous_day: str
    open_minute: int
    close_minute: int
    rose: int
    """Stocks of the whole market that closed above the previous close, kept in the file or not."""
    fell: int
    unchanged: int
    split_skipped: int
    """Stocks left out because a split took effect that day: the previous close is on another
    scale."""
    min_high_percent: float
    """Every stock that rose this far at any minute is in the file; the same for the two floors."""
    min_price_usd: float
    min_volume_usd: float
    stocks: int


@dataclass(frozen=True)
class Stock:
    symbol: str
    previous_close: float
    close: float
    """Close of the last regular minute traded; of the last minute of all when the stock did not
    trade in regular hours (halted through them, say)."""
    bars: tuple[Bar, ...]

    @property
    def change_percent(self) -> float:
        return (self.close / self.previous_close - 1) * 100


def _units(price: float) -> int:
    return round(price * PRICE_UNITS)


def on_grid(price: float) -> float:
    """The price as a day file keeps it."""
    return _units(price) / PRICE_UNITS


def _is_price(raw: Any) -> bool:
    return type(raw) in (int, float) and 0 < raw < float("inf")


def _packed(stock: Stock) -> str:
    out: list[int] = []
    minute = close = 0
    for bar in stock.bars:
        c = _units(bar.close)
        out += (bar.minute - minute, c - close, _units(bar.open) - c, _units(bar.high) - c,
                _units(bar.low) - c, bar.volume)
        minute, close = bar.minute, c
    return json.dumps({"symbol": stock.symbol, "previous_close": stock.previous_close,
                       "close": stock.close, "bars": out}, separators=(",", ":"))


def _unpacked(raw: Any) -> Stock:
    if set(raw) != {f.name for f in fields(Stock)} or not isinstance(raw["symbol"], str) \
            or not raw["symbol"] or not _is_price(raw["previous_close"]) \
            or not _is_price(raw["close"]):
        raise ValueError("stock")
    numbers = raw["bars"]
    if not isinstance(numbers, list) or not numbers or len(numbers) % FIELDS_PER_BAR \
            or not all(type(n) is int for n in numbers):
        raise ValueError("bars")
    bars = []
    minute = close = 0
    for at in range(0, len(numbers), FIELDS_PER_BAR):
        step, move, o, h, low, volume = numbers[at:at + FIELDS_PER_BAR]
        minute, close = minute + step, close + move
        if (at and step <= 0) or not 0 <= minute < MINUTES_PER_DAY or volume < 0 \
                or close + low <= 0 or low > min(o, 0) or h < max(o, 0):
            raise ValueError("bars")
        bars.append(Bar(minute, (close + o) / PRICE_UNITS, (close + h) / PRICE_UNITS,
                        (close + low) / PRICE_UNITS, close / PRICE_UNITS, volume))
    return Stock(raw["symbol"], raw["previous_close"], raw["close"], tuple(bars))


def day_path(folder: Path, day: date) -> Path:
    return folder / f"{day.isoformat()}{SUFFIX}"


def refuse_sealed_day(day: date) -> None:
    try:
        refuse_sealed("simulation day", days=[day])
    except SealedWindowRefused as exc:
        raise SimulationRefused("sealed_window", day.isoformat()) from exc


def write_day(folder: Path, header: DayHeader, stocks: list[Stock]) -> Path:
    """Writes the file whole or not at all: readers never see a partial day."""
    day = date.fromisoformat(header.day)
    refuse_sealed_day(day)
    text = "\n".join([json.dumps(asdict(header)), *map(_packed, stocks)]) + "\n"
    # No time stamp in the archive: the same day gives the same bytes.
    return write_whole(day_path(folder, day), gzip.compress(text.encode("utf-8"), mtime=0))


def _lines(folder: Path, day: date) -> Iterator[str]:
    try:
        with gzip.open(day_path(folder, day), "rt", encoding="utf-8") as handle:
            yield from handle
    except FileNotFoundError as exc:
        raise SimulationRefused("day_missing", day.isoformat()) from exc
    except (OSError, EOFError, UnicodeDecodeError, zlib.error) as exc:
        raise SimulationRefused("day_unreadable",
                                f"{day.isoformat()}: {type(exc).__name__}") from exc


def _header(line: str, day: date) -> DayHeader:
    try:
        raw = json.loads(line)
        if set(raw) == {f.name for f in fields(DayHeader)} and all(
                type(raw[f.name]).__name__ == f.type
                and (f.type == "str" or 0 <= raw[f.name] < float("inf"))
                for f in fields(DayHeader)):
            header = DayHeader(**raw)
            if header.format == FORMAT and header.day == day.isoformat() \
                    and date.fromisoformat(header.previous_day) < day:
                return header
    except (ValueError, TypeError) as exc:
        raise SimulationRefused("day_unreadable", f"{day.isoformat()}: header") from exc
    raise SimulationRefused("day_unreadable", f"{day.isoformat()}: header")


def read_header(folder: Path, day: date) -> DayHeader:
    refuse_sealed_day(day)
    return _header(next(_lines(folder, day), ""), day)


def each_stock(folder: Path, day: date) -> Iterator[Stock]:
    """The stocks one at a time, so a reader need not hold the whole day. A file cut short is
    refused at its end, never read as a quieter day."""
    refuse_sealed_day(day)
    lines = _lines(folder, day)
    header, seen = _header(next(lines, ""), day), set()
    for line in lines:
        try:
            stock = _unpacked(json.loads(line))
        except (ValueError, TypeError, KeyError) as exc:
            raise SimulationRefused("day_unreadable", f"{day.isoformat()}: stock") from exc
        seen.add(stock.symbol)
        yield stock
    if len(seen) != header.stocks:
        raise SimulationRefused("day_unreadable", f"{day.isoformat()}: stock count")


def read_day(folder: Path, day: date) -> tuple[DayHeader, list[Stock]]:
    stocks = list(each_stock(folder, day))
    header = read_header(folder, day)
    if len(stocks) != header.stocks:
        raise SimulationRefused("day_unreadable", f"{day.isoformat()}: a stock twice")
    return header, stocks


def read_stock(folder: Path, day: date, symbol: str) -> Stock | None:
    """One stock without unpacking the others; None when the day does not hold it."""
    refuse_sealed_day(day)
    start = json.dumps({"symbol": symbol}, separators=(",", ":"))[:-1] + ","
    for line in _lines(folder, day):
        if line.startswith(start):
            try:
                return _unpacked(json.loads(line))
            except (ValueError, TypeError, KeyError) as exc:
                raise SimulationRefused("day_unreadable", f"{day.isoformat()}: stock") from exc
    return None


def list_days(folder: Path) -> list[date]:
    """Days with a file, oldest first. A sealed day is not listed, whatever lies in the folder."""
    window, _ = load()
    try:
        names = [m[1] for m in map(NAME.fullmatch, os.listdir(folder)) if m]
        days = sorted(date.fromisoformat(name) for name in names)
    except FileNotFoundError:
        return []
    except ValueError as exc:
        raise SimulationRefused("day_unreadable", "a file name that is not a date") from exc
    return [d for d in days if window.first_sealed(d, d) is None]
