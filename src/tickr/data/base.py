"""Market-data interface. Every provider (the fake, the Massive one in
runtime.massive_market) satisfies `MarketData`; everything in `tickr.data` depends only on this
module. Providers return typed values (Decimal prices, aware datetimes) and raise typed errors:

- `DelayedData` when the provider says the data is delayed;
- any other `MarketDataError` (or the adapter's `BrokerError`) for a failed or malformed read.

They never return raw provider payloads, except `ScreenerRow.fields`, which keeps the complete
provider row as strings so the capture file can record it verbatim for later replay.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol

from tickr.types import Bar, Quote


class ScreenerKind(StrEnum):
    """The three screeners discovery merges (spec section 6)."""

    GAINERS = "GAINERS"
    LOSERS = "LOSERS"
    TOP_ACTIVES = "TOP_ACTIVES"


class ScreenerSession(StrEnum):
    """A trading session of the day: which session's change the gainers and losers rank by
    (the top actives have one ranking), and which session's M1 bars a bars read returns."""

    REGULAR = "REGULAR"
    PRE = "PRE"
    POST = "POST"


@dataclass(frozen=True)
class InstrumentProfile:
    """One instrument profile row: identity, the type discovery filters on, and the complete
    provider row (`fields`, every value a string: shortable, easy_to_borrow, the margin
    requirements, status ...) for capture."""

    instrument_id: str
    symbol: str
    security_type: str | None
    fields: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SourceRead:
    """One probe Q1 read as answered: HTTP status (None when nothing came back), error code,
    body, and when the answer arrived (UTC)."""

    name: str
    status: int | None
    error_code: str | None
    body: Any
    received: datetime


@dataclass(frozen=True)
class ScreenerRow:
    """One screener row. `rank` counts from 1 in provider order.

    `security_type` is None when the provider did not say; discovery refuses such rows.
    `fields` is the complete provider row, every value a string, for capture.
    """

    kind: ScreenerKind
    rank: int
    instrument_id: str
    symbol: str
    exchange_code: str
    currency: str
    security_type: str | None
    fields: Mapping[str, str] = field(default_factory=dict)


class BarSpan(StrEnum):
    """Bar sizes read for charts (`MarketData.history_bars`).
    Every other chart interval is aggregated from these by `tickr.api.chart`."""

    M1 = "M1"  # one minute, unadjusted (SDK docstring); pre-, regular and post-market
    D = "D"  # one day, forward-adjusted (SDK docstring)


@dataclass(frozen=True)
class SessionBar:
    """A chart bar and the provider's session label: "PRE", "RTH" or "ATH" for M1, None for D.
    The label is checked against the session calendar, never trusted alone."""

    bar: Bar
    session: str | None


class MarketDataError(Exception):
    """Base class for typed market-data failures."""


class SourceRefused(MarketDataError):
    """A chart source that reads through another process (tickr.chartfeed) refused the read
    with a cause already worded for GET /chart; it is answered as given, never re-wrapped."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


class DelayedData(MarketDataError):
    """The provider marked the data as delayed. Delayed data never feeds a decision."""

    def __init__(self, symbols: Sequence[str], delay_minutes: Decimal) -> None:
        super().__init__(f"data delayed by {delay_minutes} min for {', '.join(symbols)}")
        self.symbols = tuple(symbols)
        self.delay_minutes = delay_minutes


class SymbolsRefused(MarketDataError):
    """A read was refused whole because a requested symbol is unknown to that route. The
    refusal names no symbol in a structured field, so the caller finds it by splitting."""

    def __init__(self, route: str, http_status: int | None, code: str | None) -> None:
        super().__init__(f"{route}: http_status={http_status} code={code}")
        self.route = route
        self.http_status = http_status
        self.code = code


class SymbolReadsRefused(MarketDataError):
    """A bars read of many symbols (`MarketData.bars_before`) answered for some and refused
    others, each refused one with its own cause (its failed or unreadable answer). `rows` holds
    the whole answer of the symbols that were read; `refused` maps each refused symbol to its
    cause. The caller keeps the rows and treats the refused symbols alone: one symbol never
    fails the others."""

    def __init__(self, rows: list[Bar], refused: dict[str, str]) -> None:
        super().__init__(f"refused: {', '.join(f'{s} ({c})' for s, c in refused.items())}")
        self.rows = rows
        self.refused = refused


def read_without_refused[T](read: Callable[[Sequence[str]], list[T]], symbols: Sequence[str],
                           found: Callable[[str], None]) -> list[T]:
    """`read(symbols)`; when the route refuses the request for an unknown symbol
    (`SymbolsRefused`), the symbols are split in halves until each refused symbol is alone, and
    `found(symbol)` is called for it at once, so a split a failed read interrupts still keeps
    what it isolated. Returns the rows read. Every split is a new request; DelayedData and
    every other error propagate. Used by discovery (snapshot, bars) and history."""
    try:
        return read(symbols)
    except SymbolsRefused:
        if len(symbols) == 1:
            found(symbols[0])
            return []
    middle = len(symbols) // 2
    left = read_without_refused(read, symbols[:middle], found)
    return left + read_without_refused(read, symbols[middle:], found)


@dataclass(frozen=True)
class StreamTrade:
    """One trade from the stream, as received. `provider_time` is the provider's timestamp;
    `clock_time` is a clock-only time of day when the provider sends one, kept for evidence
    only."""

    symbol: str
    price: Decimal
    volume: Decimal
    side: str
    session: str
    provider_time: datetime
    clock_time: str
    receipt_time: datetime


class QuoteListener(Protocol):
    """Receives stream events. Called on the provider's thread; keep the work tiny."""

    def on_quote(self, quote: Quote) -> None: ...

    def on_quote_withdrawn(self, symbol: str) -> None:
        """The provider's book of `symbol` is no longer firm (a quote marked not firm): its
        last quote must not be served as current."""
        ...

    def on_trade(self, trade: StreamTrade) -> None:
        """A TICK message of a symbol subscribed for trades (`MarketData.set_ticks`)."""
        ...

    def on_trade_refused(self, error: Exception) -> None:
        """A TICK message refused as malformed. Can come many times a second: count it, never
        journal each one."""
        ...

    def on_transport(self, up: bool, at: datetime, detail: str) -> None:
        """Transport went up (connected and subscribed) or down (`detail` says why)."""
        ...


class QuoteSource(Protocol):
    """A one-off quote read (the manual probe commands: data.massive_quote)."""

    @property
    def provider(self) -> str: ...

    def snapshot(self, symbols: Sequence[str]) -> list[Quote]: ...


@dataclass(frozen=True)
class SessionRead:
    """One symbol's bars of a span (`MarketData.session_bars`), read from a position:
    `revision` names the state of the span's bars (equal revisions: the bars before the
    caller's position are the same as at its earlier read), `count` is how many bars the span
    holds, and `bars` the ones from position `first` on."""

    revision: int
    count: int
    first: int
    bars: tuple[Bar, ...]


class MarketData(Protocol):
    @property
    def provider(self) -> str:
        """Provider name recorded with every captured record (for example "massive")."""
        ...

    def screener(self, kind: ScreenerKind,
                 session: ScreenerSession = ScreenerSession.REGULAR) -> list[ScreenerRow]: ...

    def profiles(self, symbols: Sequence[str]) -> list[InstrumentProfile]:
        """The instrument profile rows of `symbols` (several rows per symbol possible; match by
        instrument_id)."""
        ...

    def bars(self, symbols: Sequence[str], count: int, *,
             session: ScreenerSession = ScreenerSession.REGULAR) -> list[Bar]:
        """Up to `count` most recent M1 bars per symbol, oldest first per symbol.

        May include the bar of the minute in progress; callers keep completed bars only.
        `session`: the session whose bars are returned (the regular session's by default).
        """
        ...

    def session_bars(self, symbols: Sequence[str], start: datetime, until: datetime,
                     since: Mapping[str, tuple[int, int]]) -> dict[str, SessionRead]:
        """Per symbol, today's M1 bars that start at or after `start` and whose minute ended by
        `until`, oldest first, read from where the caller is: `since[symbol]` is the
        (revision, count) of its last read of the same `start`; while the revision holds, only
        the bars after those are returned. So a caller that keeps running state per symbol
        builds each bar once."""
        ...

    def bars_before(self, symbols: Sequence[str], end: datetime, count: int) -> list[Bar]:
        """Up to `count` regular-session M1 bars PER SYMBOL (probe 2026-11-16) of each of
        `symbols` that START strictly before the aware `end`, oldest first per symbol: one page
        of history for all of them; `tickr.data.history` pages and caches. Refused
        whole as `SymbolsRefused` when one symbol is unknown to the route; a symbol whose own
        answer fails is refused alone (`SymbolReadsRefused`, with the others' bars)."""
        ...

    def history_bars(self, symbol: str, span: BarSpan, end: datetime,
                     count: int) -> list[SessionBar]:
        """Up to `count` bars of size `span` of one symbol that START strictly before the aware
        `end`, oldest first, for charts only (never read by the trading loop). M1 includes the pre-
        and post-market minutes, each labelled with its session."""
        ...

    def snapshot(self, symbols: Sequence[str]) -> list[Quote]: ...

    def subscribe(self, symbols: Iterable[str], listener: QuoteListener) -> None:
        """Stream L1 quotes for `symbols` (added to the current set) to `listener`."""
        ...

    def unsubscribe(self, symbols: Iterable[str]) -> None: ...

    def set_ticks(self, symbols: Iterable[str]) -> tuple[list[str], list[str]]:
        """Hand the listener the stream's trades for exactly `symbols`, each one already
        subscribed for quotes: (added, removed). A failure is raised as MarketDataError without
        touching the quote subscriptions."""
        ...

    def held_ticks(self) -> frozenset[str]:
        """The symbols whose trades are handed on, after any `set_ticks` outcome."""
        ...

    def poll(self) -> None:
        """Called by the loop every pass: a source that learns of transport changes by asking
        tells the listener here (runtime.massive_market); a pushing source does nothing."""
        ...


BAR_MINUTE = timedelta(minutes=1)


def _identity(bars: Sequence[Bar]) -> int:
    """A revision for the fake: the same objects in the same order give the same number, and
    every prefix of a span has its own."""
    return hash(tuple(id(b) for b in bars))


class FakeMarketData:
    """In-memory `MarketData` for tests: scripted rows, bars and quotes.

    `fail_after(method, calls)` makes every call of that method after the first `calls` raise
    `error` (a failed read, `MarketDataError`, unless another is given). `delay_bars(minutes)`
    makes `bars` raise `DelayedData`.
    """

    def __init__(self, provider: str = "fake") -> None:
        self._provider = provider
        self._rows: dict[ScreenerKind, list[ScreenerRow]] = {}
        self._bars: dict[str, list[Bar]] = {}
        self._history: dict[tuple[str, BarSpan], list[SessionBar]] = {}
        self._quotes: dict[str, Quote] = {}
        self.ticked: set[str] = set()
        self.ticks_refused = False
        self._profiles: dict[str, list[InstrumentProfile]] = {}
        self._failures: dict[str, tuple[int, Exception | None]] = {}
        self._bars_delay: Decimal | None = None
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.subscribed: set[str] = set()
        self._listener: QuoteListener | None = None

    @property
    def provider(self) -> str:
        return self._provider

    # -- scripting
    def set_profile(self, profile: InstrumentProfile) -> None:
        self._profiles.setdefault(profile.symbol, []).append(profile)

    def set_screener(self, kind: ScreenerKind, rows: list[ScreenerRow]) -> None:
        self._rows[kind] = list(rows)

    def add_bars(self, bars: Iterable[Bar]) -> None:
        for bar in bars:
            self._bars.setdefault(bar.symbol, []).append(bar)

    def add_history_bars(self, span: BarSpan, bars: Iterable[SessionBar]) -> None:
        for item in bars:
            self._history.setdefault((item.bar.symbol, span), []).append(item)

    def set_quote(self, quote: Quote) -> None:
        self._quotes[quote.symbol] = quote

    def fail_after(self, method: str, calls: int, error: Exception | None = None) -> None:
        self._failures[method] = (calls, error)

    def delay_bars(self, minutes: Decimal) -> None:
        self._bars_delay = minutes

    def push_quote(self, quote: Quote) -> None:
        if self._listener is not None and quote.symbol in self.subscribed:
            self._listener.on_quote(quote)

    def transport(self, up: bool, at: datetime, detail: str = "") -> None:
        if self._listener is not None:
            self._listener.on_transport(up, at, detail)

    # -- MarketData
    def _call(self, method: str, args: Iterable[str]) -> None:
        used = sum(1 for name, _ in self.calls if name == method)
        failing = self._failures.get(method)
        if failing is not None and used >= failing[0]:
            raise failing[1] or MarketDataError(f"fake {method} read failed")
        self.calls.append((method, tuple(args)))

    def screener(self, kind: ScreenerKind,
                 session: ScreenerSession = ScreenerSession.REGULAR) -> list[ScreenerRow]:
        self._call("screener", [kind.value] if session is ScreenerSession.REGULAR
                   else [kind.value, session.value])
        return list(self._rows.get(kind, []))

    def profiles(self, symbols: Sequence[str]) -> list[InstrumentProfile]:
        self._call("profiles", symbols)
        return [p for s in symbols for p in self._profiles.get(s, [])]

    def bars(self, symbols: Sequence[str], count: int, *,
             session: ScreenerSession = ScreenerSession.REGULAR) -> list[Bar]:
        self._call("bars", symbols)
        if self._bars_delay is not None:
            raise DelayedData(symbols, self._bars_delay)
        return [bar for symbol in symbols for bar in self._bars.get(symbol, [])[-count:]]

    def session_bars(self, symbols: Sequence[str], start: datetime, until: datetime,
                     since: Mapping[str, tuple[int, int]]) -> dict[str, SessionRead]:
        """The revision of a span is the identity of its bar objects, so a bar replaced in
        the fake's list (a test's repair) changes it."""
        self._call("bars", symbols)
        if self._bars_delay is not None:
            raise DelayedData(symbols, self._bars_delay)
        out: dict[str, SessionRead] = {}
        for symbol in symbols:
            span = sorted((b for b in self._today(symbol)
                           if start <= b.start and b.start + BAR_MINUTE <= until),
                          key=lambda b: b.start)
            revision, held = since.get(symbol, (-1, 0))
            first = held if held <= len(span) and revision == _identity(span[:held]) else 0
            out[symbol] = SessionRead(_identity(span), len(span), first, tuple(span[first:]))
        return out

    def _today(self, symbol: str) -> Sequence[Bar]:
        """The bars `session_bars` reads `symbol`'s session from."""
        return self._bars.get(symbol, [])

    def bars_before(self, symbols: Sequence[str], end: datetime, count: int) -> list[Bar]:
        self._call("bars_before", symbols)
        if self._bars_delay is not None:
            raise DelayedData(symbols, self._bars_delay)
        out: list[Bar] = []
        for symbol in symbols:
            older = sorted((b for b in self._bars.get(symbol, []) if b.start < end),
                           key=lambda b: b.start)
            out.extend(older[-count:] if count > 0 else [])
        return out

    def history_bars(self, symbol: str, span: BarSpan, end: datetime,
                     count: int) -> list[SessionBar]:
        self._call("history_bars", [symbol, span.value])
        older = sorted((b for b in self._history.get((symbol, span), []) if b.bar.start < end),
                       key=lambda b: b.bar.start)
        return older[-count:] if count > 0 else []

    def snapshot(self, symbols: Sequence[str]) -> list[Quote]:
        self._call("snapshot", symbols)
        return [self._quotes[s] for s in symbols if s in self._quotes]

    def subscribe(self, symbols: Iterable[str], listener: QuoteListener) -> None:
        self._listener = listener
        self.subscribed.update(symbols)

    def unsubscribe(self, symbols: Iterable[str]) -> None:
        self.subscribed.difference_update(symbols)

    def set_ticks(self, symbols: Iterable[str]) -> tuple[list[str], list[str]]:
        if self.ticks_refused:
            raise MarketDataError("fake set_ticks refused")
        wanted = set(symbols) & self.subscribed
        added = sorted(wanted - self.ticked)
        removed = sorted(self.ticked - wanted)
        self.ticked = wanted
        return added, removed

    def held_ticks(self) -> frozenset[str]:
        return frozenset(self.ticked)

    def poll(self) -> None:
        """The fake pushes its transport changes (`transport`)."""
