"""The backtest's history source: Massive REST (the model's vendor), read-only.

Implements `fetch.HistorySource` for `fetch-*` and `nightly`:

- `instruments`: one page of `/v3/reference/tickers` (active tickers of one Massive type);
- `daily_bars`: `/v2/aggs/grouped/locale/us/market/stocks/<date>`, one request per session for
  the whole market, kept in memory for the process, split-adjusted as of the read (the
  adjusted daily scale `run.py` expects; it rescales the previous close to the minute bars);
- `minute_bars`: `/v2/aggs/ticker/<symbol>/range/1/minute/<from>/<to>`, unadjusted, newest
  first; only bars inside a regular session of the bot's calendar are kept, as the replay reads.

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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from tickr.backtest.errors import BacktestError
from tickr.backtest.sessions import ONE_DAY, session_or_none
from tickr.backtest.settings import BacktestSettings
from tickr.calendar import NEW_YORK, SessionCalendar, ny_date_of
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
    time: datetime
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

    def __init__(self, cfg: Config, settings: BacktestSettings, calendar: SessionCalendar,
                 opener: Opener = _open, raw_dir: Path | None = None) -> None:
        self._m = cfg.massive
        self._settings = settings
        self._calendar = calendar
        self._lookback_days = cfg.market_data.history_max_lookback_days
        self._opener = opener
        self._raw_dir = raw_dir
        self._requests = 0
        self._saved: set[str] = set()
        self._grouped: dict[date, list[DailyBar]] = {}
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

    def daily_bars(self, symbols: Sequence[str], end: datetime, count: int) -> list[DailyBar]:
        """The daily bars of `symbols` on the `count` sessions before `end` (a New York
        midnight), from the whole-market grouped bars of each session."""
        if end.tzinfo is None or end.astimezone(NEW_YORK).time() != datetime.min.time():
            raise ValueError(f"end must be an aware New York midnight, got {end!r}")
        wanted = set(symbols)
        out: list[DailyBar] = []
        days = self._sessions_before(end.astimezone(NEW_YORK).date(), count)
        # The next chunk of symbols asks for the same days; older windows are not kept in memory.
        self._grouped = {day: self._grouped[day] for day in days if day in self._grouped}
        for day in days:
            out.extend(b for b in self._grouped_day(day) if b.symbol in wanted)
        return out

    def _sessions_before(self, day: date, count: int) -> list[date]:
        """The `count` sessions strictly before `day`, oldest first; a day the calendar does not
        cover stops the step (sessions.session_or_none)."""
        found: list[date] = []
        while len(found) < count:
            day -= ONE_DAY
            if session_or_none(self._calendar, day) is not None:
                found.append(day)
        return list(reversed(found))

    def _grouped_day(self, day: date) -> list[DailyBar]:
        if day not in self._grouped:
            body = self._read(GROUPED_PATH.format(day=day.isoformat()),
                              {"adjusted": "true", "include_otc": "false"}, "daily")
            bars = []
            for item in body.get("results", []):
                what = f"daily {day.isoformat()}"
                if not isinstance(item, dict) or not isinstance(item.get("T"), str):
                    raise HistoryReadFailed(what, "a row without a ticker", False)
                at = _ms_time(item, what)
                if ny_date_of(at) != day:
                    raise HistoryReadFailed(what, f"{item['T']} labelled {at.isoformat()}",
                                            False)
                bars.append(DailyBar(item["T"], at, _decimal(item, "o", what),
                                     _decimal(item, "h", what), _decimal(item, "l", what),
                                     _decimal(item, "c", what), _decimal(item, "v", what)))
            self._grouped[day] = bars
        return self._grouped[day]

    # ------------------------------------------------------------------------ minute bars

    def minute_bars(self, symbols: Sequence[str], end: datetime, count: int) -> list[Bar]:
        """Up to `count` regular-session M1 bars per symbol starting before `end`, from the
        `[market_data] history_max_lookback_days` calendar days before it. The caller pages
        back until each symbol reaches its window; no bar at all is an empty answer."""
        if end.tzinfo is None or end.utcoffset() is None:
            raise ValueError(f"naive end time {end!r}")
        start = end - timedelta(days=self._lookback_days)
        out: list[Bar] = []
        for symbol in symbols:
            out.extend(self._symbol_minutes(symbol, start, end, count))
        return out

    def _symbol_minutes(self, symbol: str, start: datetime, end: datetime,
                        count: int) -> list[Bar]:
        path = MINUTES_PATH.format(symbol=urllib.parse.quote(symbol, safe=""),
                                   start=int(start.timestamp() * MS_PER_S),
                                   end=int(end.timestamp() * MS_PER_S) - 1)
        body = self._read(path, {"adjusted": "false", "sort": "desc",
                                 "limit": str(self._settings.minute_page_limit)}, "minutes")
        what = f"minutes {symbol}"
        kept: list[Bar] = []
        for item in body.get("results", []):
            if not isinstance(item, dict):
                raise HistoryReadFailed(what, "a row that is not an object", False)
            at = _ms_time(item, what)
            if at >= end or not self._regular(at):
                continue
            kept.append(Bar(symbol, at, _decimal(item, "o", what), _decimal(item, "h", what),
                            _decimal(item, "l", what), _decimal(item, "c", what),
                            _decimal(item, "v", what)))
            if len(kept) == count:
                break
        return sorted(kept, key=lambda b: b.start)

    def _regular(self, at: datetime) -> bool:
        session = session_or_none(self._calendar, ny_date_of(at))
        return session is not None and session.in_regular_session(at)


def history(cfg: Config, settings: BacktestSettings, calendar: SessionCalendar,
            raw_dir: Path | None = None) -> MassiveHistory:
    """The backtest's history source for this config."""
    return MassiveHistory(cfg, settings, calendar, raw_dir=raw_dir)
