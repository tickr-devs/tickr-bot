"""Builds the day files (`days`) from whole-market minute files.

Inputs, all in the formats of Massive's files:

- `--bars`: a folder of minute_aggs day files `YYYY-MM-DD.csv.gz` (ticker, volume, open, close,
  high, low, window_start in nanoseconds; raw prices), also below `YYYY/MM/`;
- `--splits`: JSON lines with `ticker`, `execution_date`, `split_from`, `split_to`;
- `--types`: a CSV whose `ticker` column lists the stocks to keep (common stocks and ADRs); funds,
  warrants and units are not in it.

The previous close is the close of the last regular minute traded on the previous session. It can
differ by cents from the official auction close, which the minute files do not hold. Prices are
rounded to the step of the day files when read, before anything is chosen or computed from them.

A session whose file, or whose previous session's file, is missing stops the import: a day is never
built on the close of an older day. Days that already have a file are skipped, so a stopped
import goes on where it ended.

    python -m tickr.backtest rules-import --bars DIR --splits FILE --types FILE \\
        --from 2024-01-03 --to 2024-12-31 --out DIR
"""

from __future__ import annotations

import csv
import gzip
import json
import math
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path

from tickr.backtest.days import (
    FORMAT,
    SUFFIX,
    Bar,
    DayHeader,
    Stock,
    on_grid,
    write_day,
)
from tickr.backtest.errors import BacktestRefused
from tickr.backtest.rules.settings import DaySettings
from tickr.calendar import NEW_YORK
from tickr.research.sealed import refuse_sealed

COLUMNS = frozenset({"ticker", "volume", "open", "close", "high", "low", "window_start"})
NS_PER_MINUTE = 60 * 10**9
# The training's list of US sessions (early closes are in it as sessions).
SESSIONS_FILE = (Path(__file__).resolve().parents[2]
                 / "model" / "features" / "pinned" / "trading-days.txt")


@dataclass(frozen=True)
class Inputs:
    bars: Path
    splits: Path
    types: Path


def sessions() -> list[date]:
    rows = SESSIONS_FILE.read_text("utf-8").splitlines()
    return [date.fromisoformat(r.strip()) for r in rows if r.strip() and not r.startswith("#")]


def plan(settings: DaySettings, first: date, last: date) -> list[tuple[date, date]]:
    """(previous session, day) of each session of first..last that gets a file."""
    if first > last or first < settings.first_day:
        raise BacktestRefused("range_invalid", f"{first}..{last}")
    refuse_sealed("--from..--to", first=first, last=last)
    known = sessions()
    if last > known[-1]:
        raise BacktestRefused("range_invalid", f"sessions are known up to {known[-1]}")
    pairs = [(before, day) for before, day in zip(known, known[1:], strict=False)
             if first <= day <= last and day not in settings.early_closes]
    # The previous session's file is an input too: its closes go into the day file.
    refuse_sealed("previous session", days=[before for before, _ in pairs])
    return pairs


def _bars_file(folder: Path, day: date) -> Path:
    name = f"{day.isoformat()}.csv.gz"
    for path in (folder / name, folder / f"{day:%Y}" / f"{day:%m}" / name):
        if path.is_file():
            return path
    raise BacktestRefused("bars_missing", day.isoformat())


def bar_of(minute: int, prices: list[float], volume: float) -> Bar:
    """Open, high, low and close on the grid of the day files; ValueError when they are no bar."""
    if not all(map(math.isfinite, (*prices, volume))):
        raise ValueError("not finite")
    o, h, low, c = map(on_grid, prices)
    if volume < 0 or not 0 < low <= min(o, c) or not max(o, c) <= h:
        raise ValueError("not a bar")
    return Bar(minute, o, h, low, c, round(volume))


def read_bars(folder: Path, day: date, keep: frozenset[str], first: int,
              end: int) -> dict[str, list[Bar]]:
    """Bars of first <= minute < end by ticker, in time order. A row that is not a bar of this day
    refuses the file."""
    path = _bars_file(folder, day)
    midnight = int(datetime.combine(day, time(), NEW_YORK).timestamp()) * 10**9
    found: dict[str, list[Bar]] = {}
    try:
        with gzip.open(path, "rt", encoding="utf-8", newline="") as handle:
            rows = csv.reader(handle)
            head = next(rows, [])
            if not COLUMNS <= set(head):
                raise BacktestRefused("bars_unreadable", f"{day}: columns")
            t, v, o, c, h, lo, w = (head.index(k) for k in (
                "ticker", "volume", "open", "close", "high", "low", "window_start"))
            for row in rows:
                if row[t] not in keep:
                    continue
                minute, rest = divmod(int(row[w]) - midnight, NS_PER_MINUTE)
                bar = bar_of(minute, [float(row[k]) for k in (o, h, lo, c)], float(row[v]))
                if rest or not 0 <= minute < 24 * 60:
                    raise BacktestRefused("bars_unreadable", f"{day}: {row[t]}")
                if first <= minute < end:
                    found.setdefault(row[t], []).append(bar)
    except (OSError, EOFError, zlib.error, ValueError, IndexError) as exc:
        raise BacktestRefused("bars_unreadable", f"{day}: {type(exc).__name__}") from exc
    for symbol, bars in found.items():
        bars.sort(key=lambda b: b.minute)
        if any(a.minute == b.minute for a, b in zip(bars, bars[1:], strict=False)):
            raise BacktestRefused("bars_unreadable", f"{day}: {symbol} has a minute twice")
    return found


def read_types(path: Path) -> frozenset[str]:
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            names = frozenset(row["ticker"] for row in csv.DictReader(handle))
    except (OSError, UnicodeDecodeError, KeyError) as exc:
        raise BacktestRefused("types_unreadable", type(exc).__name__) from exc
    if not names:
        raise BacktestRefused("types_unreadable", "no ticker")
    return names


def read_splits(path: Path) -> frozenset[tuple[str, date]]:
    """(ticker, day) of every split that changes the price scale."""
    found = set()
    try:
        with open(path, encoding="utf-8") as handle:
            for line in filter(str.strip, handle):
                row = json.loads(line)
                if float(row["split_from"]) != float(row["split_to"]):
                    found.add((row["ticker"], date.fromisoformat(row["execution_date"])))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise BacktestRefused("splits_unreadable", type(exc).__name__) from exc
    return frozenset(found)


def closes(settings: DaySettings, day: date, bars: dict[str, list[Bar]]) -> dict[str, float]:
    """Close of the last regular minute traded, for the stocks that traded in regular hours."""
    end = settings.early_close if day in settings.early_closes else settings.regular_close
    last = {s: [b.close for b in rows if settings.regular_open <= b.minute < end]
            for s, rows in bars.items()}
    return {s: rows[-1] for s, rows in last.items() if rows}


def kept_stocks(settings: DaySettings, stocks: Iterable[Stock]) -> list[Stock]:
    """The stocks a day file holds: every one that rose far enough and the deepest falls, above the
    floors of price and volume; biggest rise first."""
    big = [s for s in stocks
           if max(b.high for b in s.bars) >= settings.min_price_usd
           and sum(b.close * b.volume for b in s.bars) >= settings.min_volume_usd]
    rising = [s for s in big if (max(b.high for b in s.bars) / s.previous_close - 1) * 100
              >= settings.min_high_percent]
    falling = sorted((s for s in big if s.close < s.previous_close),
                     key=lambda s: (s.change_percent, s.symbol))[:settings.losers_kept]
    return sorted({s.symbol: s for s in rising + falling}.values(),
                  key=lambda s: (-s.change_percent, s.symbol))


def header_of(settings: DaySettings, before: date, day: date, *, rose: int, fell: int,
              unchanged: int, split_skipped: int, whole_day: bool, stocks: int) -> DayHeader:
    return DayHeader(
        format=FORMAT, day=day.isoformat(), previous_day=before.isoformat(),
        open_minute=settings.regular_open, close_minute=settings.regular_close,
        rose=rose, fell=fell, unchanged=unchanged, split_skipped=split_skipped,
        min_high_percent=settings.min_high_percent, min_price_usd=settings.min_price_usd,
        min_volume_usd=settings.min_volume_usd, whole_day=whole_day, stocks=stocks)


def build_day(settings: DaySettings, before: date, day: date, previous: dict[str, float],
              bars: dict[str, list[Bar]], split: Iterable[str]) -> tuple[DayHeader, list[Stock]]:
    now, skipped = closes(settings, day, bars), set(split) & set(bars) & set(previous)
    stocks = [Stock(s, previous[s], now.get(s, rows[-1].close), tuple(rows))
              for s, rows in bars.items() if s in previous and s not in skipped]
    kept = kept_stocks(settings, stocks)
    rose = sum(s.close > s.previous_close for s in stocks)
    fell = sum(s.close < s.previous_close for s in stocks)
    return header_of(settings, before, day, rose=rose, fell=fell,
                     unchanged=len(stocks) - rose - fell, split_skipped=len(skipped),
                     whole_day=True, stocks=len(kept)), kept


def import_days(settings: DaySettings, inputs: Inputs, first: date, last: date, out: Path,
                say: Callable[[str], None]) -> int:
    """Writes the missing day files of first..last; returns how many it wrote."""
    wanted = [(b, d) for b, d in plan(settings, first, last)
              if not (out / f"{d.isoformat()}{SUFFIX}").exists()]
    keep, splits = read_types(inputs.types), read_splits(inputs.splits)
    held: tuple[date, dict[str, float]] | None = None
    for before, day in wanted:
        if held is None or held[0] != before:
            held = before, closes(settings, before, read_bars(
                inputs.bars, before, keep, settings.first_minute, settings.end_minute))
        bars = read_bars(inputs.bars, day, keep, settings.first_minute, settings.end_minute)
        header, stocks = build_day(settings, before, day, held[1], bars,
                                   (s for s, d in splits if d == day))
        if not stocks:
            raise BacktestRefused("bars_unreadable", f"{day}: no stock to keep")
        write_day(out, header, stocks)
        say(f"{day}: {header.stocks} stocks, {header.rose} rose, {header.fell} fell")
        held = day, closes(settings, day, bars)
    return len(wanted)
