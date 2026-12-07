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
`DayTotals` source (the stream's minute bars) that names its New York day; totals of another day
than the loaded one are refused. This module never opens a connection of its own and never
reads another provider: a list it cannot build is refused with one cause.

Only reads: nothing here decides, places or asks anything of the broker.
"""

from __future__ import annotations

import datetime
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from tickr.config import Config
from tickr.data.base import MarketDataError, ScreenerKind, ScreenerRow, ScreenerSession
from tickr.model import massive
from tickr.model.errors import ModelRefused

PROVIDER = "massive"
TICKERS_PATH = "/v3/reference/tickers"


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
    """The running values of every symbol with a bar so far on the New York day `day`. `totals`
    raises MarketDataError when the day's bars are not complete (a stream gap not yet
    backfilled): no list is built on them."""

    @property
    def day(self) -> datetime.date: ...

    def totals(self) -> Mapping[str, SymbolDay]: ...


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
        if self.totals.day != self.day:
            raise ListsRefused("lists_day_mismatch",
                               f"bars of {self.totals.day}, closes for {self.day}")
        totals = self.totals.totals()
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
