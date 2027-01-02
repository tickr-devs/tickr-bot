"""The backtest's history source: Massive REST (the model's vendor), read-only.

Implements `fetch.HistorySource` for `nightly`:

- `instruments`: one page of `/v3/reference/tickers` (active tickers of one Massive type);
- `market_day`: `/v2/aggs/grouped/locale/us/market/stocks/<date>`, the daily bars of the whole
  market on one day in one request, as traded or split-adjusted as of the read;
- `minute_bars`: `/v2/aggs/ticker/<symbol>/range/1/minute/<from>/<to>`, one symbol's bars as
  traded, all hours, oldest first.

Host, credential variable, timeout and page sizes come from `[massive]` in config/bot.toml and
`[backtest]` in config/backtest.toml. The key is read by variable NAME at each request, sent only
in the Authorization header, and never printed, logged or stored. A failed read is a
`HistoryReadFailed` with one cause; `transient` says whether the same read may succeed later
(no answer, HTTP 429 or 5xx), which `fetch.Steady` reads again; `limited` that it was the
429 of a key over its request limit, after which `fetch.Steady` paces every read.
"""

from __future__ import annotations

import json
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from tickr.backtest.errors import BacktestError
from tickr.backtest.settings import BacktestSettings
from tickr.calendar import ny_date_of
from tickr.config import Config
from tickr.model.errors import ModelRefused
from tickr.model.massive import Opener, _get, _open, credential
from tickr.types import Bar

MS_PER_S = 1000  # unit factor
HTTP_TOO_MANY_REQUESTS = 429  # protocol constant
HTTP_SERVER_ERROR_MIN = 500  # protocol constant: 5xx is the server's failure, not the request's
STATUS_OK = "OK"  # protocol constant: Massive's answer status of a complete read
TICKERS_PATH = "/v3/reference/tickers"
GROUPED_PATH = "/v2/aggs/grouped/locale/us/market/stocks/{day}"
MINUTES_PATH = "/v2/aggs/ticker/{symbol}/range/1/minute/{start}/{end}"
ACTIVE = "active"  # the status every listed row carries: the listing asks for active tickers only


class HistoryReadFailed(BacktestError):
    """One Massive read failed; `transient` when the same read may succeed later, `limited` when
    it was refused for the number of requests sent (HTTP 429)."""

    def __init__(self, what: str, cause: str, transient: bool, limited: bool = False) -> None:
        super().__init__(f"{what}: {cause}")
        self.transient, self.limited = transient, limited


@dataclass(frozen=True)
class Instrument:
    instrument_id: str
    symbol: str
    exchange_code: str
    currency: str
    security_type: str | None
    status: str | None


@dataclass(frozen=True)
class InstrumentPage:
    rows: tuple[Instrument, ...]
    next_key: str | None


@dataclass(frozen=True)
class DailyBar:
    symbol: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


def _failure(what: str, refused: ModelRefused) -> HistoryReadFailed:
    if refused.cause == "http_failed":
        return HistoryReadFailed(what, "no answer", True)
    if refused.cause == "http_status":
        code = refused.detail.split(" ", 1)[0]
        status = int(code) if code.isdigit() else None
        limited = status == HTTP_TOO_MANY_REQUESTS
        transient = limited or (status is not None and status >= HTTP_SERVER_ERROR_MIN)
        return HistoryReadFailed(what, f"HTTP {code}", transient, limited)
    return HistoryReadFailed(what, f"{refused.cause} {refused.detail}", False)


def _decimal(row: Mapping[str, Any], key: str, what: str) -> Decimal:
    value = row.get(key)
    if isinstance(value, bool) or not isinstance(value, int | Decimal):
        raise HistoryReadFailed(what, f"field {key} missing or not a number", False)
    return Decimal(value)


def _ms_time(row: Mapping[str, Any], what: str) -> datetime:
    value = row.get("t")
    if isinstance(value, bool) or not isinstance(value, int):
        raise HistoryReadFailed(what, "field t missing or not epoch milliseconds", False)
    return datetime.fromtimestamp(value / MS_PER_S, UTC)


class MassiveHistory:
    """Read-only history from Massive REST for the offline backtest and the nightly refresh.

    With `raw_dir`, the first answer of each kind and every failed one are written there as JSON
    (market data only, no key), so the real shape can be inspected and recorded as a fixture."""

    def __init__(self, cfg: Config, settings: BacktestSettings,
                 opener: Opener = _open, raw_dir: Path | None = None) -> None:
        self._m = cfg.massive
        self._settings = settings
        self._opener = opener
        self._raw_dir = raw_dir
        self._requests = 0
        self._saved: set[str] = set()
        self._started = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")

    @property
    def requests(self) -> int:
        """Requests sent so far."""
        return self._requests

    def _read(self, path: str, query: Mapping[str, str], tag: str) -> dict[str, Any]:
        url = f"https://{self._m.api_host}{path}?{urllib.parse.urlencode(query)}"
        self._requests += 1
        try:
            headers = {"Authorization": "Bearer " + credential(self._m.api_key_variable)}
            raw = _get(self._opener, url, headers, self._m.http_timeout_seconds)
        except ModelRefused as refused:
            self._save(tag, json.dumps({"failed": refused.cause}).encode(), failed=True)
            raise _failure(tag, refused) from None
        try:
            body = json.loads(raw, parse_float=Decimal)
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._save(tag, raw, failed=True)
            raise HistoryReadFailed(tag, "answer is not JSON", False) from None
        ok = isinstance(body, dict) and body.get("status") == STATUS_OK \
            and isinstance(body.get("results", []), list)
        self._save(tag, raw, failed=not ok)
        if not ok:
            status = body.get("status") if isinstance(body, dict) else None
            raise HistoryReadFailed(tag, f"answer status {status!r}", False)
        return body

    def _save(self, tag: str, raw: bytes, failed: bool) -> None:
        """The answer as received, byte for byte (numbers stay JSON numbers)."""
        if self._raw_dir is None or (tag in self._saved and not failed):
            return
        self._saved.add(tag)
        self._raw_dir.mkdir(parents=True, exist_ok=True)
        name = f"{self._started}-{self._requests:06d}-{tag}.json"
        (self._raw_dir / name).write_bytes(raw)

    # ------------------------------------------------------------------------ instruments

    def instruments(self, sub_category: str, pagination_key: str | None) -> InstrumentPage:
        """One page of the active tickers of Massive type `sub_category`; `next_key` is the
        cursor of the next page, None on the last."""
        query = {"market": "stocks", "type": sub_category, "active": "true",
                 "limit": str(self._m.page_limit)}
        if pagination_key is not None:
            query["cursor"] = pagination_key
        body = self._read(TICKERS_PATH, query, "instruments")
        rows = []
        for item in body.get("results", []):
            ticker = item.get("ticker") if isinstance(item, dict) else None
            if not isinstance(ticker, str) or not ticker:
                raise HistoryReadFailed("instruments", "a row without a ticker", False)
            currency = item.get("currency_name")
            rows.append(Instrument(
                instrument_id=ticker, symbol=ticker,
                exchange_code=str(item.get("primary_exchange") or ""),
                currency=currency.upper() if isinstance(currency, str) else "",
                security_type=item.get("type") if isinstance(item.get("type"), str) else None,
                status=ACTIVE if item.get("active") is True else None))
        return InstrumentPage(tuple(rows), self._cursor(body.get("next_url")))

    def _cursor(self, next_url: Any) -> str | None:
        if not next_url:
            return None
        parts = urllib.parse.urlsplit(str(next_url))
        cursor = urllib.parse.parse_qs(parts.query).get("cursor")
        if parts.scheme != "https" or parts.hostname != self._m.api_host or not cursor:
            raise HistoryReadFailed("instruments", "next page is not a cursor on the api host",
                                    False)
        return cursor[0]

    # ------------------------------------------------------------------------ daily bars

    def market_day(self, day: date, adjusted: bool) -> dict[str, DailyBar]:
        """The daily bar of every stock that traded on `day`, by symbol."""
        body = self._read(GROUPED_PATH.format(day=day.isoformat()),
                          {"adjusted": str(adjusted).lower(), "include_otc": "false"}, "daily")
        what = f"daily {day.isoformat()}"
        bars: dict[str, DailyBar] = {}
        for item in body.get("results", []):
            if not isinstance(item, dict) or not isinstance(item.get("T"), str):
                raise HistoryReadFailed(what, "a row without a ticker", False)
            symbol, at = item["T"], _ms_time(item, what)
            if ny_date_of(at) != day:
                raise HistoryReadFailed(what, f"{symbol} labelled {at.isoformat()}", False)
            if symbol in bars:
                raise HistoryReadFailed(what, f"{symbol} twice", False)
            bars[symbol] = DailyBar(symbol, *(_decimal(item, k, what) for k in "ohlcv"))
        return bars

    # ------------------------------------------------------------------------ minute bars

    def minute_bars(self, symbol: str, start: datetime, end: datetime) -> list[Bar]:
        """The M1 bars of `symbol` with start <= bar start < end, oldest first. An answer of as
        many rows as one read may hold could be cut short: refused."""
        path = MINUTES_PATH.format(symbol=urllib.parse.quote(symbol, safe=""),
                                   start=int(start.timestamp() * MS_PER_S),
                                   end=int(end.timestamp() * MS_PER_S) - 1)
        limit = self._settings.minute_page_limit
        rows = self._read(path, {"adjusted": "false", "sort": "asc", "limit": str(limit)},
                          "minutes").get("results", [])
        what = f"minutes {symbol}"
        if len(rows) >= limit:
            raise HistoryReadFailed(what, f"{len(rows)} rows, the most one read may hold", False)
        bars: list[Bar] = []
        for item in rows:
            if not isinstance(item, dict):
                raise HistoryReadFailed(what, "a row that is not an object", False)
            at = _ms_time(item, what)
            if start <= at < end:
                bars.append(Bar(symbol, at, *(_decimal(item, k, what) for k in "ohlcv")))
        if any(a.start >= b.start for a, b in zip(bars, bars[1:], strict=False)):
            raise HistoryReadFailed(what, "bars out of order", False)
        return bars


def history(cfg: Config, settings: BacktestSettings,
            raw_dir: Path | None = None) -> MassiveHistory:
    """The backtest's history source for this config."""
    return MassiveHistory(cfg, settings, raw_dir=raw_dir)
