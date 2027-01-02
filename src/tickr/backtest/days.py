"""Day files: one past session of the whole market, small enough to keep years of them.

`<folder>/YYYY-MM-DD.jsonl.gz` is gzipped JSON lines: the header (`DayHeader`), then one line per
stock kept (`Stock`), biggest rise first. The header stands alone at the top, so listing the days
reads one line of each file. A minute is six whole numbers, each price in 1/10000 dollar:

    minutes since the previous bar, close minus the previous close,
    open, high and low minus this close, shares

Beside it lies `YYYY-MM-DD.before.jsonl.gz` when the day can also be replayed with a strategy, which
needs a stock's sessions before the day: one line per stock of the day, in the same order, with the
bars of the regular sessions before it, packed the same way. Only that reader opens it.

Trades can be priced finer than that (a midpoint of two quotes): `on_grid` rounds them, and a price
written here must already be rounded. A minute without a trade has no bar. Times are minutes since
midnight in New York.

A day of the sealed exam window (config/research.toml) is refused when written and when read: the
backtest exists to choose rules, and a day used for choosing can no longer examine anything. Only
the two live commands pass `live=True` (the nightly fetch, which writes the newest days, and the
Lab, which replays them).
"""

from __future__ import annotations

import gzip
import json
import os
import re
import zlib
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, fields
from datetime import date
from pathlib import Path
from typing import Any

from tickr.backtest.errors import BacktestRefused
from tickr.backtest.files import write_whole
from tickr.research.sealed import SealedWindowRefused, load, refuse_sealed

# The folder of the days in the backtest's folder ([api] backtest_dir).
BACKTEST_DAYS = "days"
FORMAT = "tickr-backtest-day-v1"
SUFFIX = ".jsonl.gz"
BEFORE_SUFFIX = ".before.jsonl.gz"
NAME = re.compile(r"(\d{4}-\d{2}-\d{2})\.jsonl\.gz")
BEFORE_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})\.before\.jsonl\.gz")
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
    """Every stock that rose this far at any minute is in the file (see `whole_day`); the same for
    the two floors."""
    min_price_usd: float
    min_volume_usd: float
    whole_day: bool
    """False when the stocks were chosen by their daily bar, whose high knows the regular session
    only: one that rose this far only before or after it is missing."""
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


def pack(bars: Iterable[Bar]) -> list[int]:
    out: list[int] = []
    minute = close = 0
    for bar in bars:
        c = _units(bar.close)
        out += (bar.minute - minute, c - close, _units(bar.open) - c, _units(bar.high) - c,
                _units(bar.low) - c, bar.volume)
        minute, close = bar.minute, c
    return out


def unpack(numbers: Any) -> tuple[Bar, ...]:
    """The bars of `pack`; ValueError when the numbers are no bars."""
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
    return tuple(bars)


def _packed(stock: Stock) -> str:
    return json.dumps({"symbol": stock.symbol, "previous_close": stock.previous_close,
                       "close": stock.close, "bars": pack(stock.bars)}, separators=(",", ":"))


def _unpacked(raw: Any) -> Stock:
    if set(raw) != {f.name for f in fields(Stock)} or not isinstance(raw["symbol"], str) \
            or not raw["symbol"] or not _is_price(raw["previous_close"]) \
            or not _is_price(raw["close"]):
        raise ValueError("stock")
    return Stock(raw["symbol"], raw["previous_close"], raw["close"], unpack(raw["bars"]))


def day_path(folder: Path, day: date) -> Path:
    return folder / f"{day.isoformat()}{SUFFIX}"


def before_path(folder: Path, day: date) -> Path:
    return folder / f"{day.isoformat()}{BEFORE_SUFFIX}"


def refuse_sealed_day(day: date) -> None:
    try:
        refuse_sealed("backtest day", days=[day])
    except SealedWindowRefused as exc:
        raise BacktestRefused("sealed_window", day.isoformat()) from exc


def _write(path: Path, lines: list[str]) -> Path:
    """Writes the file whole or not at all: readers never see a partial day."""
    # No time stamp in the archive: the same day gives the same bytes.
    return write_whole(path, gzip.compress(("\n".join(lines) + "\n").encode("utf-8"), mtime=0))


def write_day(folder: Path, header: DayHeader, stocks: list[Stock], *, live: bool = False) -> Path:
    day = date.fromisoformat(header.day)
    if not live:
        refuse_sealed_day(day)
    return _write(day_path(folder, day), [json.dumps(asdict(header)), *map(_packed, stocks)])


Sessions = dict[date, tuple[Bar, ...]]
"""One stock's regular sessions before a day; a session without a trade has no entry."""


def write_before(folder: Path, day: date, stocks: list[tuple[str, Sessions]], *,
                 live: bool = False) -> Path:
    """`stocks`: every stock of the day's file, in its order."""
    if not live:
        for session in (day, *(d for _, sessions in stocks for d in sessions)):
            refuse_sealed_day(session)
    return _write(before_path(folder, day), [
        json.dumps({"symbol": symbol, "sessions": {d.isoformat(): pack(sessions[d])
                                                   for d in sorted(sessions)}},
                   separators=(",", ":")) for symbol, sessions in stocks])


def _lines(path: Path, day: date) -> Iterator[str]:
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            yield from handle
    except FileNotFoundError as exc:
        raise BacktestRefused("day_missing", day.isoformat()) from exc
    except (OSError, EOFError, UnicodeDecodeError, zlib.error) as exc:
        raise BacktestRefused("day_unreadable",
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
        raise BacktestRefused("day_unreadable", f"{day.isoformat()}: header") from exc
    raise BacktestRefused("day_unreadable", f"{day.isoformat()}: header")


def read_header(folder: Path, day: date, *, live: bool = False) -> DayHeader:
    if not live:
        refuse_sealed_day(day)
    return _header(next(_lines(day_path(folder, day), day), ""), day)


def each_stock(folder: Path, day: date, *, live: bool = False) -> Iterator[Stock]:
    """The stocks one at a time, so a reader need not hold the whole day. A file cut short or
    holding a stock twice is refused at its end, never read as another day."""
    if not live:
        refuse_sealed_day(day)
    lines = _lines(day_path(folder, day), day)
    header, seen, count = _header(next(lines, ""), day), set(), 0
    for line in lines:
        count += 1
        try:
            stock = _unpacked(json.loads(line))
        except (ValueError, TypeError, KeyError) as exc:
            raise BacktestRefused("day_unreadable", f"{day.isoformat()}: stock") from exc
        seen.add(stock.symbol)
        yield stock
    if not count == len(seen) == header.stocks:
        raise BacktestRefused("day_unreadable", f"{day.isoformat()}: stock count")


def each_with_before(folder: Path, day: date, *,
                     live: bool = False) -> Iterator[tuple[Stock, Sessions]]:
    """Each stock of the day with its sessions before it, one at a time. Both files must name the
    same stocks; a sealed session before the day is refused like a sealed day."""
    lines = _lines(before_path(folder, day), day)
    for stock in each_stock(folder, day, live=live):
        try:
            raw = json.loads(next(lines, ""))
            if set(raw) != {"symbol", "sessions"} or raw["symbol"] != stock.symbol:
                raise ValueError("stock")
            sessions = {date.fromisoformat(d): unpack(bars) for d, bars in raw["sessions"].items()}
            if any(d >= day for d in sessions):
                raise ValueError("session")
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise BacktestRefused("day_unreadable", f"{day.isoformat()}: before") from exc
        if not live:
            for session in sessions:
                refuse_sealed_day(session)
        yield stock, sessions
    if next(lines, None) is not None:
        raise BacktestRefused("day_unreadable", f"{day.isoformat()}: before")


def read_day(folder: Path, day: date) -> tuple[DayHeader, list[Stock]]:
    return read_header(folder, day), list(each_stock(folder, day))


def read_stock(folder: Path, day: date, symbol: str) -> Stock | None:
    """One stock without unpacking the others; None when the day does not hold it."""
    refuse_sealed_day(day)
    start = json.dumps({"symbol": symbol}, separators=(",", ":"))[:-1] + ","
    for line in _lines(day_path(folder, day), day):
        if line.startswith(start):
            try:
                return _unpacked(json.loads(line))
            except (ValueError, TypeError, KeyError) as exc:
                raise BacktestRefused("day_unreadable", f"{day.isoformat()}: stock") from exc
    return None


def _named(folder: Path, name: re.Pattern[str]) -> list[date]:
    try:
        found = [m[1] for m in map(name.fullmatch, os.listdir(folder)) if m]
        return sorted(map(date.fromisoformat, found))
    except FileNotFoundError:
        return []
    except ValueError as exc:
        raise BacktestRefused("day_unreadable", "a file name that is not a date") from exc


def _open(days: list[date], live: bool) -> list[date]:
    window, _ = load()
    return [d for d in days if live or window.first_sealed(d, d) is None]


def list_days(folder: Path) -> list[date]:
    """Days with a file, oldest first. A sealed day is not listed, whatever lies in the folder."""
    return _open(_named(folder, NAME), False)


def strategy_days(folder: Path, *, live: bool = False) -> list[date]:
    """Days a strategy can be replayed on: those with both files, oldest first. A sealed day is
    listed only for a live command."""
    both = set(_named(folder, NAME)) & set(_named(folder, BEFORE_NAME))
    return _open(sorted(both), live)
