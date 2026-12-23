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

A row's security type is the Massive type mapped through `[massive] profile_security_types` (the
word the discovery universe filter allows, as the instrument profiles carry it); its exchange is
the listing exchange's MIC. Its fields also carry the names the bot's other row readers take
(`price` the last close, `volume` the shares since 04:00, `pre_close` the model's previous close
when the symbol has one), so the funnel and the profile refresh read them as before.

The previous closes are the model's own (`DayState.prev` of `tickr.model.features.history`):
per ticker the close of its last regular-session minute bar on the last day it had a bar (else
that day's last bar), carried across the 20 history sessions. `tickr.data.previous_closes`
computes them nightly into a file; `load` puts them on today's scale with the splits executing
today, read at that moment, so a list and the model's features measure change from the same
price. Today's running values come from a `DayTotals` source that names its New York day
(`StreamTotals`, fed by the stream's `AM.*` minute aggregates of the whole market); totals of
another day than the loaded one are refused. A list that cannot be built is refused with one
cause; no other provider is read.

Only reads: nothing here decides, places or asks anything of the broker.
"""

from __future__ import annotations

import collections
import datetime
import json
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
# Minutes of stream bars kept per symbol for a repair: the snapshot is read after them, so only
# the minute in progress and the one before it can be newer than its minute bar (structural).
KEPT_MINUTES = 2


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
    """Massive's REST reference reads (`tickr.model.massive.Reference`)."""

    def listing(self, path: str, query: Mapping[str, str]) -> list[dict[str, Any]]: ...

    def splits(self, first: str, last: str) -> dict[str, list[tuple[str, float]]]: ...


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
                 reference: Listing | None = None,
                 record: Callable[[datetime.date, list[dict[str, Any]]], None] | None = None
                 ) -> None:
        self.m = cfg.massive
        self.size = cfg.massive.lists_size
        self.totals = totals
        self.reference = reference if reference is not None else massive.Reference(cfg)
        self.record = record  # given the universe's rows once per load (data.security_types)
        self.types = dict(cfg.massive.profile_security_types)
        self.day: datetime.date | None = None
        self._universe: dict[str, _Instrument] = {}
        self._previous: dict[str, float] = {}

    def load(self, today: datetime.date, previous: Mapping[str, float]) -> None:
        """Read the universe and keep `previous`, the model's previous closes on the scale of
        the session before `today` (the model's carried closes before today's splits), put on
        today's scale here by the splits executing `today`, read from Massive at this call
        (`features.apply_splits`, the model's own step): a split of this morning is never
        missed by closes prepared the evening before. A failed read or no close keeps
        nothing: the lists stay refused until a later `load` succeeds."""
        self.day = None
        if not previous:
            raise ListsRefused("previous_closes_missing", today.isoformat())
        try:
            universe, rows = self._read_universe()
            iso = today.isoformat()
            factors = self.reference.splits(iso, iso).get(iso, ())
        except ModelRefused as exc:
            raise ListsRefused(exc.cause, exc.detail) from exc
        closes = dict(previous)
        for ticker, factor in factors:  # what features.apply_splits does to `prev`, numpy-free
            if ticker in closes:
                closes[ticker] *= factor
        self._universe, self._previous, self.day = universe, closes, today
        if self.record is not None:
            self.record(today, rows)

    def _read_universe(self) -> tuple[dict[str, _Instrument], list[dict[str, Any]]]:
        """The instruments by ticker, and the rows as Massive sent them (with the asked type)."""
        universe: dict[str, _Instrument] = {}
        rows: list[dict[str, Any]] = []
        for kind in self.m.stock_types:
            for row in self.reference.listing(TICKERS_PATH, {"market": "stocks", "type": kind,
                                                             "active": "true"}):
                ticker = row.get("ticker") if isinstance(row, dict) else None
                if not isinstance(ticker, str) or not ticker.strip():
                    raise ModelRefused("reference_unreadable", "a ticker row without a ticker")
                rows.append({**row, "type": kind})
                exchange = row.get("primary_exchange")
                currency = row.get("currency_name")
                universe[ticker] = _Instrument(
                    ticker, self.types.get(kind, kind),
                    exchange if isinstance(exchange, str) else "",
                    currency.upper() if isinstance(currency, str) else "")
        if not universe:
            raise ModelRefused("universe_empty", TICKERS_PATH)
        return universe, rows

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
            previous = self._previous.get(symbol)
            shared = {} if previous is None else {"pre_close": repr(previous)}
            fields = {"symbol": symbol, "last": repr(now.last), "day_volume": repr(now.volume),
                      "price": repr(now.last), "volume": repr(now.volume), **shared,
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
    floor_ms: int = -1  # bars of earlier minutes are inside a snapshot's volume: not added


def read_snapshot(cfg: Config, opener: massive.Opener | None = None) -> list[dict[str, Any]]:
    """Massive's full-market snapshot (`[massive] snapshot_path`): one row per ticker. The key
    goes in the request header only, as every Massive read of the bot does."""
    m = cfg.massive
    headers = {"Authorization": "Bearer " + massive.credential(m.api_key_variable)}
    body = massive._get(opener or massive._open, f"https://{m.api_host}{m.snapshot_path}",
                        headers, m.http_timeout_seconds)
    try:
        page = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ModelRefused("snapshot_unreadable", m.snapshot_path) from exc
    rows = page.get("tickers") if isinstance(page, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ModelRefused("snapshot_unreadable", "no tickers")
    return rows


def _snapshot_number(row: Mapping[str, Any], bar: str, key: str) -> float | None:
    part = row.get(bar)
    value = part.get(key) if isinstance(part, dict) else None
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


class StreamTotals:
    """`DayTotals` from the shared stream's `AM.*` messages, for every symbol of the market: a
    bar sink (`model.stream.GapBarSink`: `add`, `down`, `gap`, `refusal`) that keeps per symbol
    only the running values `SymbolDay` holds, so the whole market fits in a few megabytes.

    A minute received again replaces that minute's volume (a repeat after a reconnect is the
    same minute). A bar of an earlier minute than the symbol's latest adds its volume and
    leaves the price (`counts["late"]`). The day is the clock's New York day, turned when the
    clock turns; a bar of another day or before 04:00 is dropped (`counts["not_today"]`).

    Repair. A start after the day's 04:00 or a connection drop loses bars. Then `totals`
    refuses (`totals_gap`) until one read of Massive's full-market snapshot
    (`read_snapshot`) succeeds after the stream is back; the read is made by `totals` itself
    and a failed one is tried again by the next call. Per ticker the snapshot gives:
    - `min.t` / `min.c` / `min.v`: its latest minute bar (start ms, close, volume): the price and
      the minute the stream continues from (a stream bar of that minute replaces `min.v`, a
      bar of an earlier minute is already counted and is dropped, `counts["before_repair"]`);
    - `min.av`: the volume since the snapshot's daily reset. Massive resets it before the
      overnight session (21:00 New York the evening before), so after a repair the volume
      includes the overnight session's shares, which the stream's own count from 04:00 leaves
      out; the top actives can rank a little differently from the model's until the next day;
    - `day.c`: the close of the regular-session day bar (zero before the first regular trade),
      taken as the regular close when `min.t` is at or after the regular open. Massive's day
      bar can end on the official closing print rather than the last regular minute bar's close;
    - the post-market flag: `min.t` at or after the regular close.
    The snapshot is read only once the stream has delivered a bar since the gap opened, so it
    covers every minute before the one the stream continues from. The bars received since then
    are kept per symbol for its latest `KEPT_MINUTES` minutes only (bounded by the number of
    symbols however long the repair fails) and applied on top of the snapshot. `repaired` says
    that today's values came through a repair, so a reader can tell them apart."""

    def __init__(self, cfg: Config, calendar: SessionCalendar,
                 clock: Callable[[], int] = time.time_ns,
                 snapshot: Callable[[], list[dict[str, Any]]] | None = None) -> None:
        self.calendar = calendar
        self.clock = clock
        self.snapshot = snapshot if snapshot is not None else (lambda: read_snapshot(cfg))
        self.counts: collections.Counter[str] = collections.Counter()
        self._lock = threading.Lock()
        self._day = self._today()
        self._runs: dict[str, _Run] = {}
        self._gap: str | None = None
        self._open_drop = False
        # per symbol the bars of its latest KEPT_MINUTES minutes since the gap opened (start ms ->
        # close, volume): the snapshot read after them covers every earlier minute
        self._since_gap: dict[str, dict[int, tuple[float, float]]] = {}
        self.repaired = False  # today's values came through a snapshot repair (class text)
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
        """Under the lock: turn the day with the clock; a drop open at or after the day's 04:00
        makes the day incomplete (one before 04:00 that ended in time loses no bar of it)."""
        today = self._today()
        if today > self._day:
            self._day, self._runs, self._since_gap, self._gap = today, {}, {}, None
            self.repaired = False
        if self._open_drop and self._gap is None and self._now() >= self._bounds()[0]:
            self._gap, self._since_gap = "stream_down", {}

    def add(self, message: Mapping[str, Any], arrived: Any) -> None:
        """One AM message (`sym`, `s` start in ms, `c` close, `v` volume)."""
        try:
            symbol, start_ms = str(message["sym"]), int(message["s"])
            close, volume = float(message["c"]), float(message["v"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ModelRefused("stream_message_unreadable", "an AM message") from exc
        with self._lock:
            self._follow_clock()
            if self._gap is not None and not self._open_drop:
                kept = self._since_gap.setdefault(symbol, {})
                kept[start_ms] = (close, volume)
                if len(kept) > KEPT_MINUTES:
                    del kept[min(kept)]
            self._apply(symbol, start_ms, close, volume)

    def _apply(self, symbol: str, start_ms: int, close: float, volume: float) -> None:
        start = datetime.datetime.fromtimestamp(start_ms / MS_PER_S, datetime.UTC)
        day_start, regular_open, regular_close = self._bounds()
        if ny_date_of(start) != self._day or start < day_start:
            self.counts["not_today"] += 1
            return
        run = self._runs.get(symbol)
        if run is None:
            run = self._runs[symbol] = _Run(close, start_ms, volume, volume)
        elif start_ms < run.floor_ms:
            self.counts["before_repair"] += 1
            return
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
        """The connection dropped: bars are lost until it is back and the snapshot is read."""
        with self._lock:
            self._open_drop = True
            self._since_gap = {}
            self._follow_clock()

    def gap(self, down: Any, up: Any, cause: str) -> None:
        """The bars are subscribed again: the next `totals` reads the snapshot."""
        with self._lock:
            self._follow_clock()
            self._open_drop = False

    def refusal(self, cutoff: Any) -> str | None:
        with self._lock:
            self._follow_clock()
            return None if self._gap is None else "totals_gap"

    def _repair(self) -> None:
        """Read the snapshot (outside the lock) and rebuild the day from it plus the bars
        received since the gap opened; a failed read leaves the gap for the next call."""
        with self._lock:
            if self._open_drop or not self._since_gap:
                # the snapshot is read only after the stream delivered a bar since the gap
                # opened, so it covers every minute before the one the stream continues from
                raise ListsRefused("totals_gap", f"{self._day}: {self._gap}, stream not back")
            day = self._day
        try:
            rows = self.snapshot()
        except ModelRefused as exc:
            raise ListsRefused("totals_gap", f"snapshot: {exc.cause}") from exc
        day_start, regular_open, regular_close = self._bounds()
        runs: dict[str, _Run] = {}
        for row in rows:
            ticker = row.get("ticker") if isinstance(row, dict) else None
            start, close = _snapshot_number(row, "min", "t"), _snapshot_number(row, "min", "c")
            if not isinstance(ticker, str) or start is None or close is None:
                continue  # no minute bar since the reset: not traded, not ranked
            minute_ms = int(start)
            at = datetime.datetime.fromtimestamp(minute_ms / MS_PER_S, datetime.UTC)
            if ny_date_of(at) != day or at < day_start:
                continue
            day_close = _snapshot_number(row, "day", "c")
            regular = day_close if day_close and at >= regular_open else None
            runs[ticker] = _Run(close, minute_ms, _snapshot_number(row, "min", "v") or 0.0,
                                _snapshot_number(row, "min", "av") or 0.0, regular,
                                minute_ms if regular is not None else -1,
                                at >= regular_close, floor_ms=minute_ms)
        with self._lock:
            if self._day != day or self._open_drop:
                raise ListsRefused("totals_gap", f"{self._day}: changed during the repair")
            self._runs = runs
            for symbol, kept in self._since_gap.items():
                for start_ms in sorted(kept):
                    self._apply(symbol, start_ms, *kept[start_ms])
            self._gap, self._since_gap, self.repaired = None, {}, True
            self.counts["repairs"] += 1

    def totals(self) -> tuple[datetime.date, Mapping[str, SymbolDay]]:
        with self._lock:
            self._follow_clock()
            pending = self._gap is not None
        if pending:
            self._repair()
        with self._lock:
            self._follow_clock()
            if self._gap is not None:
                raise ListsRefused("totals_gap", f"{self._day}: {self._gap}")
            return self._day, {s: SymbolDay(r.last, r.volume, r.regular_close, r.post_traded)
                               for s, r in self._runs.items()}
