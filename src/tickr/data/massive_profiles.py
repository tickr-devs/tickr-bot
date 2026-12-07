"""Instrument profiles from Massive's reference tickers (`MassiveProfiles`).

Every active stocks ticker of Massive's `/v3/reference/tickers` is downloaded once per New York
day and kept as one JSON file under `<data_dir>/<[massive] profile_cache_dir>/YYYY-MM-DD.json`;
the file of an earlier day is deleted when today's is written. A profile read answers from the
day's table.

A profile's `instrument_id` and `symbol` are both the Massive ticker (Massive names an instrument
by its ticker within a day). Its `security_type` is the Massive type mapped through `[massive]
profile_security_types` (CS and ADRC to the word the universe filter allows); any other type is
carried as Massive names it, so the filter refuses it. A row without a type has an unknown type
(None), which the filter refuses as well. `fields` holds the complete Massive row as strings,
`primary_exchange` (the listing exchange's MIC) among them.

A symbol absent from the table makes the read download the table again, at most once per
`[massive] profile_unknown_refresh_seconds` (a ticker listed after the morning's download, on
its first trading day, is found that way). A refresh that fails keeps the day's table, so the
absent symbol alone is refused as unknown.

Refusals, each typed with one cause:
- a symbol still absent: `UnknownSymbols` (a `SymbolsRefused`, so `read_without_refused`
  isolates it without losing the others' rows);
- a download that fails, answers an empty or malformed list, or cannot be cached:
  `ProfilesUnavailable`, and the table is not kept, so the next read tries again. A cache file
  that cannot be read whole is downloaded again, never trusted in part.

The Massive key is read by its variable NAME at the moment of a request and sent only in the
request header (`tickr.model.massive.Reference`), never printed, logged or stored.
"""

from __future__ import annotations

import datetime
import json
import math
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from tickr.config import Config
from tickr.data.base import InstrumentProfile, MarketDataError, SymbolsRefused
from tickr.model.errors import ModelRefused
from tickr.model.massive import NEW_YORK, Reference

PROVIDER = "massive"
ROUTE = "massive_profiles"
UNKNOWN_SYMBOL = "unknown_symbol"
TICKERS_PATH = "/v3/reference/tickers"
TICKERS_QUERY: Mapping[str, str] = {"market": "stocks", "active": "true"}
TICKER_KEY = "ticker"
TYPE_KEY = "type"
CACHE_SUFFIX = ".json"


class UnknownSymbols(SymbolsRefused):
    """Symbols absent from the day's Massive ticker table; the read is refused whole."""

    def __init__(self, symbols: Sequence[str]) -> None:
        super().__init__(ROUTE, None, UNKNOWN_SYMBOL)
        self.symbols = tuple(symbols)


class ProfilesUnavailable(MarketDataError):
    """The day's ticker table could not be downloaded or read; `cause` names why."""

    def __init__(self, cause: str, detail: str) -> None:
        super().__init__(f"{cause}: {detail}")
        self.cause = cause
        self.detail = detail


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, sort_keys=True)


def profile_of(row: Mapping[str, Any], types: Mapping[str, str]) -> InstrumentProfile:
    """One Massive ticker row -> InstrumentProfile (see the module text)."""
    ticker = row[TICKER_KEY]
    kind = row.get(TYPE_KEY)
    security_type = None if not isinstance(kind, str) or not kind else types.get(kind, kind)
    return InstrumentProfile(
        instrument_id=ticker, symbol=ticker, security_type=security_type,
        fields={str(k): _text(v) for k, v in row.items() if v is not None})


class MassiveProfiles:
    """`profiles()` of the `MarketData` protocol, answered from Massive's day ticker table."""

    def __init__(self, cfg: Config, reference: Reference | None = None,
                 now: Callable[[], datetime.datetime] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        m = cfg.massive
        rel = Path(m.profile_cache_dir)
        if not rel.parts or rel.is_absolute() or ".." in rel.parts:
            # earlier days' files in this folder are deleted
            raise ProfilesUnavailable("cache_dir_outside",
                                      "[massive] profile_cache_dir must be relative")
        self.folder = cfg.root / cfg.run.data_dir / rel
        self.types = dict(m.profile_security_types)
        self.reference = reference or Reference(cfg)
        self.now = now or (lambda: datetime.datetime.now(datetime.UTC))
        self.clock = clock
        self.unknown_refresh = float(m.profile_unknown_refresh_seconds)
        self._downloaded = -math.inf  # monotonic time of the last download
        self._lock = threading.Lock()
        self._day: str | None = None
        self._table: dict[str, InstrumentProfile] = {}

    @property
    def provider(self) -> str:
        return PROVIDER

    def profiles(self, symbols: Sequence[str], *,
                 budget_reserve: int = 0) -> list[InstrumentProfile]:
        """One profile per symbol of `symbols`, in their order. `budget_reserve` is accepted
        for the protocol and unused: a read sends no request beyond the table's downloads."""
        del budget_reserve
        day = self.now().astimezone(NEW_YORK).date().isoformat()
        with self._lock:
            if self._day != day:
                self._table = self._load(day)
                self._day = day
            unknown = [s for s in symbols if s not in self._table]
            if unknown and self.clock() - self._downloaded >= self.unknown_refresh:
                # a ticker listed after the download (a first trading day) is found here; a
                # failed refresh keeps the day's table and waits the same pause
                self._downloaded = self.clock()
                try:
                    self._table = self._download(day)
                except ProfilesUnavailable:
                    pass
                unknown = [s for s in symbols if s not in self._table]
            table = self._table
        if unknown:
            raise UnknownSymbols(unknown)
        return [table[s] for s in dict.fromkeys(symbols)]

    def _load(self, day: str) -> dict[str, InstrumentProfile]:
        """The day's table from its cache file, or downloaded when there is none or it cannot
        be read whole (a damaged file is replaced, never trusted in part)."""
        try:
            rows = json.loads(self._path(day).read_bytes())
            if isinstance(rows, list) and rows:
                return self._table_of(rows, str(self._path(day)))
        except (OSError, ValueError, ProfilesUnavailable):
            pass
        return self._download(day)

    def _path(self, day: str) -> Path:
        return self.folder / f"{day}{CACHE_SUFFIX}"

    def _download(self, day: str) -> dict[str, InstrumentProfile]:
        try:
            rows = self.reference.listing(TICKERS_PATH, TICKERS_QUERY)
        except ModelRefused as exc:
            raise ProfilesUnavailable(exc.cause, TICKERS_PATH) from exc
        if not rows:
            raise ProfilesUnavailable("reference_empty", TICKERS_PATH)
        table = self._table_of(rows, TICKERS_PATH)  # refuses before anything is kept
        path = self._path(day)
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            part = path.with_suffix(".part")
            part.write_text(json.dumps(rows, sort_keys=True))
            os.replace(part, path)
            for old in self.folder.glob(f"*{CACHE_SUFFIX}"):
                if old != path:
                    old.unlink(missing_ok=True)
        except OSError as exc:
            raise ProfilesUnavailable("cache_not_written", type(exc).__name__) from None
        self._downloaded = self.clock()
        return table

    def _table_of(self, rows: list[Any], where: str) -> dict[str, InstrumentProfile]:
        table: dict[str, InstrumentProfile] = {}
        for row in rows:
            ticker = row.get(TICKER_KEY) if isinstance(row, dict) else None
            if not isinstance(ticker, str) or not ticker.strip():
                raise ProfilesUnavailable("reference_unreadable",
                                          f"{where}: a row without a ticker")
            profile = profile_of(row, self.types)
            previous = table.get(ticker)
            if previous is not None and previous.security_type != profile.security_type:
                raise ProfilesUnavailable("reference_unreadable",
                                          f"{where}: {ticker} listed twice with different types")
            table.setdefault(ticker, profile)
        return table
