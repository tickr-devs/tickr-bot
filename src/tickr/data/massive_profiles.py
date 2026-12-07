"""Instrument profiles from Massive's reference tickers (`MassiveProfiles`).

Every active stocks ticker of Massive's `/v3/reference/tickers` is downloaded once per New York
day and kept as one JSON file under `<data_dir>/<[massive] profile_cache_dir>/YYYY-MM-DD.json`;
the file of an earlier day is deleted when today's is written. A profile read never sends a
request after that: it answers from the day's table.

A profile's `instrument_id` and `symbol` are both the Massive ticker (Massive names an instrument
by its ticker within a day). Its `security_type` is the Massive type mapped through `[massive]
profile_security_types` (CS and ADRC to the word the universe filter allows); any other type is
carried as Massive names it, so the filter refuses it. A row without a type has an unknown type
(None), which the filter refuses as well. `fields` holds the complete Massive row as strings,
`primary_exchange` (the listing exchange's MIC) among them.

Refusals, each typed with one cause:
- a symbol absent from the day's table: `UnknownSymbols` (a `SymbolsRefused`, so
  `read_without_refused` isolates it without losing the others' rows);
- a download that fails or answers a malformed list: `ProfilesUnavailable`, and nothing is
  cached, so the next read tries again.

The Massive key is read by its variable NAME at the moment of a request and sent only in the
request header (`tickr.model.massive.Reference`), never printed, logged or stored.
"""

from __future__ import annotations

import datetime
import json
import os
import threading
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
                 now: Callable[[], datetime.datetime] | None = None) -> None:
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
        self._lock = threading.Lock()
        self._day: str | None = None
        self._table: dict[str, InstrumentProfile] = {}

    @property
    def provider(self) -> str:
        return PROVIDER

    def profiles(self, symbols: Sequence[str], *,
                 budget_reserve: int = 0) -> list[InstrumentProfile]:
        """One profile per symbol of `symbols`, in their order. `budget_reserve` is accepted
        for the protocol and unused: a read sends no request after the day's download."""
        del budget_reserve
        table = self._today()
        unknown = [s for s in symbols if s not in table]
        if unknown:
            raise UnknownSymbols(unknown)
        return [table[s] for s in dict.fromkeys(symbols)]

    def _today(self) -> dict[str, InstrumentProfile]:
        day = self.now().astimezone(NEW_YORK).date().isoformat()
        with self._lock:
            if self._day != day:
                self._table = self._load(day)
                self._day = day
            return self._table

    def _load(self, day: str) -> dict[str, InstrumentProfile]:
        path = self.folder / f"{day}{CACHE_SUFFIX}"
        if path.is_file():
            try:
                rows = json.loads(path.read_bytes())
            except (OSError, json.JSONDecodeError):
                rows = None  # a damaged cache is downloaded again
            if isinstance(rows, list):
                return self._table_of(rows, str(path))
        try:
            rows = self.reference.listing(TICKERS_PATH, TICKERS_QUERY)
        except ModelRefused as exc:
            raise ProfilesUnavailable(exc.cause, TICKERS_PATH) from exc
        table = self._table_of(rows, TICKERS_PATH)  # refuses before anything is kept
        self.folder.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(".part")
        part.write_text(json.dumps(rows, sort_keys=True))
        os.replace(part, path)
        for old in self.folder.glob(f"*{CACHE_SUFFIX}"):
            if old != path:
                old.unlink(missing_ok=True)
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
