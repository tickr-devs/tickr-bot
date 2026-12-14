"""One-off quotes from Massive REST: the last NBBO of each symbol asked, one request per symbol
(`[massive] last_quote_path`), for the manual probe commands (`tickr probe-*`, `tickr
check-quote`) and, in `tickr run`, for a bot-watched symbol whose live stream subscription has
no book yet (runtime.extended_watch). Every other quote the bot uses comes from the Massive
stream (runtime.massive_market).

A quote without a positive bid and ask, a size or a time, or with the bid above the ask, is
refused (`MarketDataError`), never filled in. The field names (`p`/`P` bid/ask, `s`/`S` sizes)
are read from Massive's documentation; no answer has been recorded yet. Sizes are kept as
Massive gives them. The API key goes in the request header only.
"""

from __future__ import annotations

import json
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from tickr.config import Config
from tickr.data.base import MarketDataError
from tickr.model import massive
from tickr.model.errors import ModelRefused
from tickr.types import Quote

# A quote that is not a firm regular book, on the stream (runtime.massive_feed) and here:
# indicators 2, 4, 8 and condition 20 (the converter's usable-quote rule).
QUOTE_BAD_INDICATORS = frozenset({2, 4, 8})
QUOTE_BAD_CONDITION = 20

PROVIDER = "massive"
NANOSECONDS_PER_SECOND = 1_000_000_000


class MassiveLastQuote:
    """`snapshot(symbols)`: the last NBBO quote of each symbol, in their order."""

    def __init__(self, cfg: Config, opener: massive.Opener | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC),
                 timeout_seconds: int | None = None) -> None:
        """`timeout_seconds`: of one read, `[massive] http_timeout_seconds` when None."""
        self._m = cfg.massive
        self._opener = opener or massive._open
        self._now = now
        self._timeout = cfg.massive.http_timeout_seconds if timeout_seconds is None else (
            timeout_seconds)

    @property
    def provider(self) -> str:
        return PROVIDER

    def snapshot(self, symbols: Sequence[str]) -> list[Quote]:
        return [self._one(symbol) for symbol in dict.fromkeys(symbols)]

    def _one(self, symbol: str) -> Quote:
        m = self._m
        url = (f"https://{m.api_host}{m.last_quote_path}"
               f"{urllib.parse.quote(symbol, safe='')}")
        headers = {"Authorization": "Bearer " + massive.credential(m.api_key_variable)}
        try:
            body = massive._get(self._opener, url, headers, self._timeout)
        except ModelRefused as exc:
            raise MarketDataError(f"last quote of {symbol}: {exc.cause}") from exc
        received = self._now()
        try:
            page = json.loads(body)
        except json.JSONDecodeError as exc:
            raise MarketDataError(f"last quote of {symbol}: not JSON") from exc
        row = page.get("results") if isinstance(page, dict) else None
        if not isinstance(row, dict):
            raise MarketDataError(f"last quote of {symbol}: no results")
        return quote_of(symbol, row, received)


def quote_of(symbol: str, row: Mapping[str, Any], received: datetime) -> Quote:
    """The `Quote` of one last-NBBO row (`p`/`P` bid/ask, `s`/`S` sizes, `t` SIP time in ns,
    `i` indicators and `c` conditions); a row the stream's rule calls not firm (indicators 2, 4,
    8, condition 20) is refused like a one-sided one."""
    indicators, conditions = _codes(symbol, row, "i"), _codes(symbol, row, "c")
    if indicators & QUOTE_BAD_INDICATORS or QUOTE_BAD_CONDITION in conditions:
        raise MarketDataError(f"last quote of {symbol}: not a firm book")
    bid, ask = _number(symbol, row, "p"), _number(symbol, row, "P")
    if bid <= 0 or ask <= 0:
        raise MarketDataError(f"last quote of {symbol}: no two-sided book")
    if bid > ask:
        raise MarketDataError(f"last quote of {symbol}: crossed book (bid above ask)")
    stamp = row.get("t")
    if isinstance(stamp, bool) or not isinstance(stamp, int) or stamp <= 0:
        raise MarketDataError(f"last quote of {symbol}: no time")
    at = datetime.fromtimestamp(stamp / NANOSECONDS_PER_SECOND, UTC)
    return Quote(symbol, bid, ask, _number(symbol, row, "s"), _number(symbol, row, "S"), at,
                 received)


def _number(symbol: str, row: Mapping[str, Any], key: str) -> Decimal:
    value = row.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise MarketDataError(f"last quote of {symbol}: no {key}")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise MarketDataError(f"last quote of {symbol}: {key} not a number") from exc
    if not number.is_finite() or number < 0:
        raise MarketDataError(f"last quote of {symbol}: {key} not a number")
    return number


def _codes(symbol: str, row: Mapping[str, Any], key: str) -> frozenset[int]:
    """The integer codes of `row[key]`: a list of ints, absent for none; anything else refuses."""
    value = row.get(key)
    if value is None:
        return frozenset()
    if not isinstance(value, list) or not all(
            isinstance(code, int) and not isinstance(code, bool) for code in value):
        raise MarketDataError(f"last quote of {symbol}: unreadable {key}")
    return frozenset(value)
