"""What the nightly fetch reads and how: the source's interface, repeated reads, and the list of
stocks. Reads Massive's market data (`backtest.massive`, docs/backtest.md), never the broker.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from datetime import date, datetime
from typing import Protocol

from tickr.backtest.errors import BacktestError
from tickr.backtest.massive import ACTIVE, DailyBar, HistoryReadFailed
from tickr.backtest.settings import BacktestSettings
from tickr.config import Config
from tickr.types import Bar

SECONDS_PER_MINUTE = 60  # unit factor


class InstrumentLike(Protocol):
    instrument_id: str
    symbol: str
    exchange_code: str
    currency: str
    security_type: str | None
    status: str | None


class PageLike(Protocol):
    @property
    def rows(self) -> Sequence[InstrumentLike]: ...

    @property
    def next_key(self) -> str | None: ...


class HistorySource(Protocol):
    """What the fetch needs; `backtest.massive.MassiveHistory` implements it."""

    @property
    def requests(self) -> int: ...

    def instruments(self, sub_category: str, pagination_key: str | None) -> PageLike: ...

    def market_day(self, day: date, adjusted: bool) -> dict[str, DailyBar]: ...

    def minute_bars(self, symbol: str, start: datetime, end: datetime) -> list[Bar]: ...


Sleep = Callable[[float], None]
Log = Callable[[str], None]


class Steady:
    """A HistorySource whose reads survive a short outage and keep to the vendor's request limit.

    A read that got no answer or a server error is read again after `[backtest]
    read_failure_wait_seconds`, one refused with HTTP 429 after a whole minute (the limit is
    counted per minute), up to `read_failures_in_a_row` failures of the same read; then the last
    failure is raised.

    From the first 429 on, the reads are paced for the rest of the run: after each one, the wait
    its requests take at `limited_reads_per_minute` a minute. Before it there is no pause, so a
    key without a limit is read at full speed.

    Reads only (market data), so a repeat changes nothing anywhere. Any other refusal passes
    through at once."""

    def __init__(self, source: HistorySource, settings: BacktestSettings,
                 sleep: Sleep = time.sleep, log: Log = print) -> None:
        self._source, self._settings, self._sleep, self._log = source, settings, sleep, log
        self._limited = False
        self._owed = 0.0  # seconds to wait before the next read, for the requests already sent

    @property
    def requests(self) -> int:
        return self._source.requests

    def instruments(self, sub_category: str, pagination_key: str | None) -> PageLike:
        return self._steady(lambda: self._source.instruments(sub_category, pagination_key))

    def market_day(self, day: date, adjusted: bool) -> dict[str, DailyBar]:
        return self._steady(lambda: self._source.market_day(day, adjusted))

    def minute_bars(self, symbol: str, start: datetime, end: datetime) -> list[Bar]:
        return self._steady(lambda: self._source.minute_bars(symbol, start, end))

    def _steady[T](self, read: Callable[[], T]) -> T:
        failures = 0
        while True:
            if self._owed:
                self._sleep(self._owed)
                self._owed = 0.0
            before = self._source.requests
            try:
                result = read()
            except HistoryReadFailed as failure:
                if not failure.transient:
                    raise
                failures += 1
                self._limited = self._limited or failure.limited
                if failures >= self._settings.read_failures_in_a_row:
                    raise
                wait = SECONDS_PER_MINUTE if failure.limited \
                    else self._settings.read_failure_wait_seconds
                self._log(f"read failed ({failure}), {failures} in a row; reading again in "
                          f"{wait} s")
                self._sleep(wait)
            else:
                if self._limited:
                    self._owed = (self._source.requests - before) * SECONDS_PER_MINUTE \
                        / self._settings.limited_reads_per_minute
                return result


# ------------------------------------------------------------------------------- universe


def universe_cause(row: InstrumentLike, cfg: Config, settings: BacktestSettings) -> str | None:
    """Massive's ticker types the model trades (`[massive] stock_types`), the listing exchanges
    of `[backtest] exchanges`, the bot's currencies, active tickers only."""
    if row.security_type is None:
        return "SECURITY_TYPE_UNKNOWN"
    if row.security_type not in cfg.massive.stock_types:
        return "SECURITY_TYPE_NOT_ALLOWED"
    if row.exchange_code not in settings.exchanges:
        return "EXCHANGE_NOT_ALLOWED"
    if row.currency not in cfg.market_data.allowed_currencies:
        return "CURRENCY_NOT_ALLOWED"
    if row.status != ACTIVE:
        return "STATUS_NOT_ALLOWED"
    return None


def stocks(source: HistorySource, cfg: Config, settings: BacktestSettings,
           log: Log = print) -> frozenset[str]:
    """All active tickers of the model's Massive types, filtered by `universe_cause`. A symbol
    listed under two instrument ids is left out, never resolved by picking one."""
    rows: list[InstrumentLike] = []
    for sub_category in cfg.massive.stock_types:
        seen_keys: set[str] = set()
        seen_ids: set[str] = set()
        key: str | None = None
        page_number = 0
        # Paged to the end, however long the list is. A list that never ends shows itself as a
        # page that brings no instrument not seen before, or a key that comes back: refused.
        while True:
            page_number += 1
            current = key
            page = source.instruments(sub_category, current)
            log(f"instruments {sub_category} page {page_number}: {len(page.rows)} rows")
            new_ids = {r.instrument_id for r in page.rows} - seen_ids
            rows.extend(page.rows)
            key = page.next_key
            if key is None:
                break
            if key in seen_keys:
                raise BacktestError(f"instrument pagination key repeated on page {page_number}")
            if not new_ids:
                raise BacktestError(f"instrument list not advancing: page {page_number} brought "
                                    f"no new instrument and named a next page")
            seen_keys.add(key)
            seen_ids |= new_ids
    ids: dict[str, set[str]] = {}
    for row in rows:
        if universe_cause(row, cfg, settings) is None:
            ids.setdefault(row.symbol, set()).add(row.instrument_id)
    kept = frozenset(symbol for symbol, listed in ids.items() if len(listed) == 1)
    log(f"stocks: {len(kept)} of {len(rows)} instruments kept")
    return kept
