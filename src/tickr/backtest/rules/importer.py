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
built on the close of an older day. Days that already have their files are skipped, so a stopped
import goes on where it ended.

Beside each day goes the file of the sessions before it (`days`), which a strategy's replay needs,
when every one of them has a minute file and is open: a day near the start of the minute files or
after a sealed range gets none, and the import says so. Such a day is built again, with both files,
by the first import that finds the missing sessions. A damaged minute file stops the import,
whichever day needs it. A session before a stock's split is left out of that stock's history,
because its prices are on another scale.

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
    Bar,
    DayHeader,
    Sessions,
    Stock,
    before_path,
    day_path,
    on_grid,
    pack,
    unpack,
    write_before,
    write_day,
)
from tickr.backtest.errors import BacktestRefused
from tickr.backtest.rules.settings import DaySettings
from tickr.calendar import NEW_YORK
from tickr.research.sealed import load, refuse_sealed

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


def _find(folder: Path, day: date) -> Path | None:
    name = f"{day.isoformat()}.csv.gz"
    paths = (folder / name, folder / f"{day:%Y}" / f"{day:%m}" / name)
    return next((p for p in paths if p.is_file()), None)


def _bars_file(folder: Path, day: date) -> Path:
    if (path := _find(folder, day)) is None:
        raise BacktestRefused("bars_missing", day.isoformat())
    return path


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


def regular_bars(settings: DaySettings, day: date,
                 bars: dict[str, list[Bar]]) -> dict[str, list[Bar]]:
    """The bars of regular hours, for the stocks that traded in them."""
    end = settings.early_close if day in settings.early_closes else settings.regular_close
    found = {s: [b for b in rows if settings.regular_open <= b.minute < end]
             for s, rows in bars.items()}
    return {s: rows for s, rows in found.items() if rows}


def closes(settings: DaySettings, day: date, bars: dict[str, list[Bar]]) -> dict[str, float]:
    """Close of the last regular minute traded, for the stocks that traded in regular hours."""
    return {s: rows[-1].close for s, rows in regular_bars(settings, day, bars).items()}


@dataclass(frozen=True)
class _Session:
    closes: dict[str, float]
    packed: dict[str, str]
    """Each stock's regular bars as JSON text: several sessions of the whole market are held at
    once, and as `Bar`s they would take many times the memory."""


def _session(settings: DaySettings, day: date, bars: dict[str, list[Bar]]) -> _Session:
    regular = regular_bars(settings, day, bars)
    return _Session({s: rows[-1].close for s, rows in regular.items()},
                    {s: json.dumps(pack(rows), separators=(",", ":"))
                     for s, rows in regular.items()})


def _history_days(settings: DaySettings, folder: Path, known: list[date], day: date,
                  count: int) -> list[date]:
    """The `count` sessions before the day, oldest first, at least one as the nightly step writes;
    none at all when one is sealed, has no file, or is older than the list of early closes."""
    at, count = known.index(day), max(count, 1)
    found = known[max(at - count, 0):at]
    window, _ = load()
    readable = len(found) == count and found[0] >= settings.first_day and all(
        window.first_sealed(d, d) is None and _find(folder, d) is not None for d in found)
    return found if readable else []


def _histories(held: dict[date, _Session], wanted: list[date], day: date, stocks: list[Stock],
               splits: frozenset[tuple[str, date]]) -> list[tuple[str, Sessions]]:
    split = {s: at for s, at in sorted(splits) if wanted[0] < at <= day}  # the latest of each

    def of(symbol: str) -> Sessions:
        return {d: unpack(json.loads(held[d].packed[symbol])) for d in wanted
                if symbol in held[d].packed and d >= split.get(symbol, d)}
    return [(s.symbol, of(s.symbol)) for s in stocks]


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
                history_sessions: int, say: Callable[[str], None]) -> int:
    """Writes the missing files of first..last; returns how many days it wrote."""
    known = sessions()

    def history_of(day: date) -> list[date]:
        return _history_days(settings, inputs.bars, known, day, history_sessions)

    wanted = [(b, d) for b, d in plan(settings, first, last)
              if not day_path(out, d).exists()
              or (not before_path(out, d).exists() and history_of(d))]
    keep, splits = read_types(inputs.types), read_splits(inputs.splits)

    def read(day: date) -> dict[str, list[Bar]]:
        return read_bars(inputs.bars, day, keep, settings.first_minute, settings.end_minute)

    held: dict[date, _Session] = {}
    for before, day in wanted:
        history = history_of(day)
        needed = {before, *history}
        held = {d: s for d, s in held.items() if d in needed}
        for d in sorted(needed - held.keys()):
            held[d] = _session(settings, d, read(d))
        bars = read(day)
        header, stocks = build_day(settings, before, day, held[before].closes, bars,
                                   (s for s, d in splits if d == day))
        if not stocks:
            raise BacktestRefused("bars_unreadable", f"{day}: no stock to keep")
        # The day's own file marks the day as done: an older one goes first, the new one comes last,
        # so a stop in between leaves a day that the next import builds again.
        day_path(out, day).unlink(missing_ok=True)
        if history:
            write_before(out, day, _histories(held, history, day, stocks, splits))
        else:  # one left by an earlier import belongs to another build of the day
            before_path(out, day).unlink(missing_ok=True)
        write_day(out, header, stocks)
        say(f"{day}: {header.stocks} stocks, {header.rose} rose, {header.fell} fell"
            + ("" if history else ", no sessions before it: for rules only"))
        held[day] = _session(settings, day, bars)
    return len(wanted)
