"""The three screener lists, built from Massive's full-market minute bars by the model's rules.

`MassiveScreeners.screener(kind, session)` answers what `MarketData.screener` answers
(data/base.py): the top gainers, the top losers and the top actives, `[massive] lists_size` rows
each, ranked as the model's table code ranks its lists at a minute
(`tickr.model.features.incremental.Market`, the pinned `wm.day`), so the bot trades from the same
lists the model was trained on:

- the universe is Massive's active tickers of the training's stock types (`[massive] stock_types`,
  common stocks and ADRs), read once at `load` from `/v3/reference/tickers`;
- a symbol is ranked only when it has a minute bar today (from 04:00 New York); its price is the
  close of its latest bar;
- GAINERS and LOSERS in the pre-market and the regular session: the change from the model's
  previous close, highest first and lowest first; a symbol without one is not ranked. In the
  post-market (`ScreenerSession.POST`): the change from today's last regular-session close,
  of the symbols with a post-market bar, as the model adds those lists after 16:00 (the
  session `runtime.screeners.decision_session` names);
- TOP_ACTIVES: the shares traded since 04:00, highest first, symbols with any volume, in every
  session (the model's list has one ranking for the whole day).

Equal values keep ticker order (the model's stable sort over sorted tickers).

The previous closes are the model's own (`DayState.prev` of `tickr.model.features.history` for
today): per ticker the close of its last regular-session minute bar on the last day it had a bar
(else that day's last bar), carried across the 20 history sessions and put on today's scale by
the splits up to and including today. `load` takes them as built for the model, so a list and the
model's features measure change from the same price. Today's running values come from a
`DayTotals` source that names its New York day (`StreamTotals`, fed by the stream's `AM.*`
minute aggregates of the whole market); totals of another day
than the loaded one are refused. This module never opens a connection of its own and never
reads another provider: a list it cannot build is refused with one cause.

Only reads: nothing here decides, places or asks anything of the broker.
"""

from __future__ import annotations

import collections
import datetime
import math
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from tickr.calendar import CalendarRefused, SessionCalendar, ny_date_of
from tickr.config import Config
from tickr.data.base import MarketDataError, ScreenerKind, ScreenerRow, ScreenerSession
from tickr.model import massive
from tickr.model.errors import ModelRefused

PROVIDER = "massive"
TICKERS_PATH = "/v3/reference/tickers"
NS_PER_S = 10**9  # unit factor
MS_PER_S = 1000  # unit factor


class ListsRefused(MarketDataError):
    """A list that cannot be built: `cause` is one stable word, `detail` what was checked."""

    def __init__(self, cause: str, detail: str = "") -> None:
        super().__init__(f"{cause}: {detail}" if detail else cause)
        self.cause = cause
        self.detail = detail


@dataclass(frozen=True)
class SymbolDay:
    """One symbol's running values of today since 04:00 New York, from its minute bars.

    `last`: the close of its latest bar. `volume`: the shares of all its bars. `regular_close`:
    the close of its latest regular-session bar, None before its first one. `post_traded`: a
    post-market bar was seen."""

    last: float
    volume: float
    regular_close: float | None
    post_traded: bool


class DayTotals(Protocol):
    """`totals()`: the New York day and the running values of every symbol with a bar so far on
    it, in one call (so the day cannot change between the two). Raises MarketDataError when the
    day's bars are not complete (a stream gap not yet backfilled): no list is built on them."""

    def totals(self) -> tuple[datetime.date, Mapping[str, SymbolDay]]: ...


class Listing(Protocol):
    """Massive's REST listings (`tickr.model.massive.Reference`)."""

    def listing(self, path: str, query: Mapping[str, str]) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class _Instrument:
    symbol: str
    security_type: str
    exchange_code: str
    currency: str


class MassiveScreeners:
    """The screener lists from Massive bars (module text). `load(today, previous)` reads the
    universe and keeps the model's previous closes once a day; `screener` refuses until it has,
    and for totals of another day."""

    provider = PROVIDER

    def __init__(self, cfg: Config, totals: DayTotals,
                 reference: Listing | None = None) -> None:
        self.m = cfg.massive
        self.size = cfg.massive.lists_size
        self.totals = totals
        self.reference = reference if reference is not None else massive.Reference(cfg)
        self.day: datetime.date | None = None
        self._universe: dict[str, _Instrument] = {}
        self._previous: dict[str, float] = {}

    def load(self, today: datetime.date, previous: Mapping[str, float]) -> None:
        """Read the universe and keep `previous`, the model's previous closes for `today`
        (`DayState.prev` after today's splits). A failed read or no close keeps nothing: the
        lists stay refused until a later `load` succeeds."""
        self.day = None
        if not previous:
            raise ListsRefused("previous_closes_missing", today.isoformat())
        try:
            universe = self._read_universe()
        except ModelRefused as exc:
            raise ListsRefused(exc.cause, exc.detail) from exc
        self._universe, self._previous, self.day = universe, dict(previous), today

    def _read_universe(self) -> dict[str, _Instrument]:
        universe: dict[str, _Instrument] = {}
        for kind in self.m.stock_types:
            for row in self.reference.listing(TICKERS_PATH, {"market": "stocks", "type": kind,
                                                             "active": "true"}):
                ticker = row.get("ticker") if isinstance(row, dict) else None
                if not isinstance(ticker, str) or not ticker.strip():
                    raise ModelRefused("reference_unreadable", "a ticker row without a ticker")
                exchange = row.get("primary_exchange")
                currency = row.get("currency_name")
                universe[ticker] = _Instrument(
                    ticker, kind, exchange if isinstance(exchange, str) else "",
                    currency.upper() if isinstance(currency, str) else "")
        if not universe:
            raise ModelRefused("universe_empty", TICKERS_PATH)
        return universe

    def screener(self, kind: ScreenerKind,
                 session: ScreenerSession = ScreenerSession.REGULAR) -> list[ScreenerRow]:
        """The `lists_size` top rows of `kind` ranked for `session` (module text)."""
        if self.day is None:
            raise ListsRefused("lists_not_loaded", "universe and previous closes not read")
        day, totals = self.totals.totals()
        if day != self.day:
            raise ListsRefused("lists_day_mismatch", f"bars of {day}, closes for {self.day}")
        ranked: list[tuple[float, str, Mapping[str, str]]] = []
        for symbol, now in totals.items():
            if symbol not in self._universe:
                continue
            if kind is ScreenerKind.TOP_ACTIVES:
                if now.volume > 0:
                    ranked.append((-now.volume, symbol, {"volume": repr(now.volume)}))
                continue
            if session is ScreenerSession.POST:
                base = now.regular_close if now.post_traded else None
            else:
                base = self._previous.get(symbol)
            if base is None or not base > 0:
                continue
            change = now.last / base - 1
            if math.isnan(change):
                continue
            key = -change if kind is ScreenerKind.GAINERS else change
            ranked.append((key, symbol, {"change_ratio": repr(change), "base_close": repr(base)}))
        ranked.sort(key=lambda item: (item[0], item[1]))
        rows: list[ScreenerRow] = []
        for rank, (_key, symbol, measured) in enumerate(ranked[:self.size], start=1):
            instrument, now = self._universe[symbol], totals[symbol]
            fields = {"symbol": symbol, "last": repr(now.last), "day_volume": repr(now.volume),
                      "type": instrument.security_type,
                      "primary_exchange": instrument.exchange_code,
                      "currency": instrument.currency, "session": session.value, **measured}
            rows.append(ScreenerRow(kind, rank, symbol, symbol, instrument.exchange_code,
                                    instrument.currency, instrument.security_type, fields))
        return rows


# --- today's whole-market running values from the stream's minute aggregates -------------------


@dataclass
class _Run:
    last: float
    last_ms: int
    last_volume: float
    volume: float
    regular_close: float | None = None
    regular_ms: int = -1
    post_traded: bool = False


class StreamTotals:
    """`DayTotals` from the shared stream's `AM.*` messages, for every symbol of the market: a
    bar sink (`model.stream.GapBarSink`: `add`, `down`, `gap`, `refusal`) that keeps per symbol
    only the running values `SymbolDay` holds, so the whole market fits in a few megabytes.

    A minute received again replaces that minute's volume (a stream sends a minute's bar once;
    a repeat after a reconnect is the same minute). A bar of an earlier minute than the
    symbol's latest adds its volume and leaves the price (`counts["late"]`).

    The day is the clock's New York day, turned when the clock turns; a bar of another day is
    dropped (`counts["not_today"]`). The values are complete only when every bar of the day
    since 04:00 was received: a start after the day's 04:00, or a connection drop, leaves them
    incomplete, and `totals` refuses (`totals_gap`) for the rest of that day. There is no
    repair from another source: the next day starts complete when the stream is up at its
    start."""

    def __init__(self, calendar: SessionCalendar,
                 clock: Callable[[], int] = time.time_ns) -> None:
        self.calendar = calendar
        self.clock = clock
        self.counts: collections.Counter[str] = collections.Counter()
        self._lock = threading.Lock()
        self._day = self._today()
        self._runs: dict[str, _Run] = {}
        self._gap: str | None = None
        self._open_drop = False
        if self._now() >= self._bounds()[0]:
            self._gap = "started_after_day_start"

    def _now(self) -> datetime.datetime:
        return datetime.datetime.fromtimestamp(self.clock() / NS_PER_S, datetime.UTC)

    def _today(self) -> datetime.date:
        return ny_date_of(self._now())

    def _bounds(self) -> tuple[datetime.datetime, datetime.datetime, datetime.datetime]:
        """The day's 04:00, regular open and regular close; a day without sessions has none
        (its start is the end of time, so no bar of it is counted)."""
        try:
            hours = self.calendar.day(self._day)
        except CalendarRefused:
            never = datetime.datetime.max.replace(tzinfo=datetime.UTC)
            return never, never, never
        return hours.premarket_open, hours.regular_open, hours.regular_close

    def _follow_clock(self) -> None:
        today = self._today()
        if today > self._day:
            self._day, self._runs = today, {}
            self._gap = "stream_down" if self._open_drop else None

    def add(self, message: Mapping[str, Any], arrived: Any) -> None:
        """One AM message (`sym`, `s` start in ms, `c` close, `v` volume)."""
        try:
            symbol, start_ms = str(message["sym"]), int(message["s"])
            close, volume = float(message["c"]), float(message["v"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ModelRefused("stream_message_unreadable", "an AM message") from exc
        start = datetime.datetime.fromtimestamp(start_ms / MS_PER_S, datetime.UTC)
        with self._lock:
            self._follow_clock()
            day_start, regular_open, regular_close = self._bounds()
            if ny_date_of(start) != self._day or start < day_start:
                self.counts["not_today"] += 1
                return
            run = self._runs.get(symbol)
            if run is None:
                run = self._runs[symbol] = _Run(close, start_ms, volume, volume)
            elif start_ms == run.last_ms:
                run.volume += volume - run.last_volume
                run.last, run.last_volume = close, volume
            elif start_ms > run.last_ms:
                run.volume += volume
                run.last, run.last_ms, run.last_volume = close, start_ms, volume
            else:
                run.volume += volume
                self.counts["late"] += 1
            if regular_open <= start < regular_close and start_ms >= run.regular_ms:
                run.regular_close, run.regular_ms = close, start_ms
            if start >= regular_close:
                run.post_traded = True

    def down(self, down: Any, cause: str) -> None:
        """The connection dropped: bars are lost until it is back, so the day is incomplete."""
        with self._lock:
            self._follow_clock()
            self._open_drop = True
            self._gap = "stream_down"

    def gap(self, down: Any, up: Any, cause: str) -> None:
        """The bars are subscribed again; the day stays incomplete (class text)."""
        with self._lock:
            self._open_drop = False

    def refusal(self, cutoff: Any) -> str | None:
        with self._lock:
            self._follow_clock()
            return None if self._gap is None else "totals_gap"

    def totals(self) -> tuple[datetime.date, Mapping[str, SymbolDay]]:
        with self._lock:
            self._follow_clock()
            if self._gap is not None:
                raise ListsRefused("totals_gap", f"{self._day}: {self._gap}")
            return self._day, {s: SymbolDay(r.last, r.volume, r.regular_close, r.post_traded)
                               for s, r in self._runs.items()}
