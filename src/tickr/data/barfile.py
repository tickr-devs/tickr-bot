"""Load completed M1 bars from JSONL files.

One JSON object per line with exactly the keys `symbol`, `start`, `open`, `high`, `low`,
`close`, `volume`. `start` is ISO-8601 with an explicit UTC offset of zero; prices and volume
are JSON strings parsed as Decimal (floats are refused because they lose precision). Blank
lines are ignored. Any other deviation is a `BarFileError` naming the file, line and cause.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from tickr.archive import open_text
from tickr.types import Bar

BAR_KEYS = frozenset({"symbol", "start", "open", "high", "low", "close", "volume"})
PRICE_KEYS = ("open", "high", "low", "close")


class BarFileError(Exception):
    """A bar file is malformed. `path` and `line` point at the first offending record."""

    def __init__(self, path: str, line: int, cause: str) -> None:
        super().__init__(f"{path}:{line}: {cause}")
        self.path = path
        self.line = line
        self.cause = cause


class Known:
    """Values already read, by the text they were written as, so a file that repeats them parses
    each text once and its bars share one object per text."""

    def __init__(self) -> None:
        self.decimals: dict[str, Decimal] = {}
        self.starts: dict[str, datetime] = {}
        self.symbols: dict[str, str] = {}


def _decimal(path: str, line: int, key: str, raw: object, known: Known) -> Decimal:
    if not isinstance(raw, str):
        raise BarFileError(path, line, f"{key} must be a string, got {type(raw).__name__}")
    value = known.decimals.get(raw)
    if value is not None:
        return value
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise BarFileError(path, line, f"{key} is not a decimal: {raw!r}") from exc
    if not value.is_finite():
        raise BarFileError(path, line, f"{key} is not finite: {raw!r}")
    known.decimals[raw] = value
    return value


def _start(path: str, line: int, raw: object, known: Known) -> datetime:
    if not isinstance(raw, str):
        raise BarFileError(path, line, "start must be an ISO-8601 string")
    if raw in known.starts:
        return known.starts[raw]
    try:
        start = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise BarFileError(path, line, f"start is not ISO-8601: {raw!r}") from exc
    if start.tzinfo is None or start.utcoffset() != timedelta(0):
        raise BarFileError(path, line, f"start must be UTC with an explicit offset: {raw!r}")
    if start.second != 0 or start.microsecond != 0:
        raise BarFileError(path, line, f"start is not on a whole minute: {raw!r}")
    known.starts[raw] = start
    return start


def parse_bar(path: str, line: int, text: str) -> Bar:
    try:
        record = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BarFileError(path, line, f"invalid JSON: {exc.msg}") from exc
    if not isinstance(record, dict):
        raise BarFileError(path, line, "record is not a JSON object")
    return bar_from_record(path, line, record)


def bar_from_record(path: str, line: int, record: dict[str, object],
                    known: Known | None = None) -> Bar:
    """The bar of one decoded line (`parse_bar` without the JSON step), refused the same way. A
    reader of many lines passes one `known` for them all."""
    known = known or Known()
    if record.keys() != BAR_KEYS:
        keys = set(record)
        missing = sorted(BAR_KEYS - keys)
        unknown = sorted(keys - BAR_KEYS)
        raise BarFileError(path, line, f"keys mismatch: missing={missing} unknown={unknown}")
    symbol = record["symbol"]
    if not isinstance(symbol, str) or not symbol or symbol != symbol.strip():
        raise BarFileError(path, line, f"symbol is not a non-empty string: {symbol!r}")
    opened, high, low, close = (_decimal(path, line, key, record[key], known)
                                for key in PRICE_KEYS)
    volume = _decimal(path, line, "volume", record["volume"], known)
    if opened <= 0 or high <= 0 or low <= 0 or close <= 0:
        raise BarFileError(path, line, "prices must be positive")
    if volume < 0:
        raise BarFileError(path, line, "volume must not be negative")
    if high < opened or high < close or high < low:
        raise BarFileError(path, line, "high is below open, close or low")
    if low > opened or low > close:
        raise BarFileError(path, line, "low is above open or close")
    return Bar(known.symbols.setdefault(symbol, symbol),
               _start(path, line, record["start"], known), opened, high, low, close, volume)


def load_bars(paths: Iterable[Path]) -> dict[str, tuple[Bar, ...]]:
    """Read every file and return bars per symbol, oldest first.

    Within one symbol, starts must be strictly increasing across all files in the given order
    (duplicates and out-of-order bars are refused, never sorted or merged silently).
    """
    by_symbol: dict[str, list[Bar]] = {}
    where: dict[str, tuple[str, int]] = {}
    for path in paths:
        name = str(path)
        with open_text(path) as handle:  # plain or archived (.gz)
            for number, text in enumerate(handle, start=1):
                if not text.strip():
                    continue
                bar = parse_bar(name, number, text)
                series = by_symbol.setdefault(bar.symbol, [])
                if series and bar.start <= series[-1].start:
                    prev_file, prev_line = where[bar.symbol]
                    raise BarFileError(
                        name,
                        number,
                        f"{bar.symbol} bar at {bar.start.isoformat()} is not after the bar "
                        f"at {series[-1].start.isoformat()} ({prev_file}:{prev_line})",
                    )
                series.append(bar)
                where[bar.symbol] = (name, number)
    return {symbol: tuple(bars) for symbol, bars in by_symbol.items()}
