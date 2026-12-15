"""The live minutes of the charted symbols, for the apps' chart (GET /chart/live, docs/api.md).
Display only.

Massive allows one stocks WebSocket per account and the bot holds it, so the minute in progress
comes from the bot. The API names the symbols the apps chart in `<[chart] live_dir>/wants.json`
(`ChartWantsV1`, each symbol with the time GET /chart/live last asked for it). A daemon thread of
the bot (`ChartLiveFile`) every `[chart] live_write_seconds`:

- reads it: the symbols asked for within `live_want_seconds`, at most `live_max_symbols` (a file
  that is missing, unreadable or names more is no wants: nothing is guessed from it);
- follows them on the stream with their trades (`MassiveFeed.follow`, `want_trades`), so a
  symbol no longer asked for loses its trades at once and its quotes after `[massive]
  unfollow_after_seconds`, as any symbol nothing asks for. The open trades' stops read the same
  stream and come first: while its trades and quotes lag more than `[chart] live_max_lag_seconds`
  (below `[massive] discovery_follow_max_lag_seconds`, so the chart gives way before discovery
  does), the chart follows nothing and drops its trades, journaled once per stretch
  (`chart-live-lagging`), and takes its symbols again once the lanes catch up;
- writes `<live_dir>/minutes.json` (`ChartLiveV1`) every pass, empty while nothing is charted,
  so its `written_at` tells the API the thread runs: per symbol its newest minutes
  (`ChartMinutes`).

`ChartMinutes` folds the trades of the charted symbols into minutes on the stream's trades lane,
by the rule the watched stop reads prices with (`massive_feed.price_setting`: a trade that sets no
high or low is left out of the prices, its size still counts); a minute takes the stream's own
minute bar (`AM`) when it arrives, which is then final. A trade whose session the calendar
cannot tell is left out. Nothing here touches the engine, the store or a decision: both stream
hooks catch every failure and count it, so a chart fault never ends a lane the bot trades on,
and the thread keeps the old file on a failed write (journaled by the loop once per stretch)."""

from __future__ import annotations

import collections
import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from tickr.api import contract as api
from tickr.api.chart import CHART_SYMBOL
from tickr.calendar import CalendarRefused, SessionCalendar
from tickr.config import Config
from tickr.engine.core import Engine
from tickr.runtime.massive_feed import NO_PRICE, Print, _codes, _price, _time, price_setting

log = logging.getLogger(__name__)

CHART_TRADES = "chart"  # the feed's name for the chart's trade subscriptions (`want_trades`)
WANTS_FILE = "wants.json"
MINUTES_FILE = "minutes.json"
# Journal row (by the loop) when the thread could not read, follow or write: `{error}` (type only).
CHART_LIVE_FAILED = "chart-live-failed"
# Journal row (by the loop) when the chart let its symbols go for the stream's lag: `{lag_seconds}`.
CHART_LIVE_LAGGING = "chart-live-lagging"
THREAD_NAME = "tickr-chart-live"
MINUTE = timedelta(minutes=1)
MS_PER_SECOND = 1000  # unit factor


class Feed(Protocol):
    def follow(self, symbols: frozenset[str]) -> None: ...

    def want_trades(self, asker: str, symbols: frozenset[str]) -> None: ...

    def tick_lag_seconds(self, now_ns: int) -> float: ...


def minute_of(instant: datetime) -> datetime:
    """The start of the minute `instant` is in (UTC)."""
    return instant.astimezone(UTC).replace(second=0, microsecond=0)


@dataclass
class _Minute:
    open: Decimal | None = None
    high: Decimal | None = None
    low: Decimal | None = None
    close: Decimal | None = None
    volume: Decimal = Decimal(0)
    final: bool = False

    def take(self, price: Decimal) -> None:
        if self.open is None:
            self.open = price
        self.high = price if self.high is None else max(self.high, price)
        self.low = price if self.low is None else min(self.low, price)
        self.close = price


def regular_in(calendar: SessionCalendar | None) -> Callable[[datetime], bool | None]:
    """Whether an instant is in the regular session by `calendar`; None when it cannot say
    (no calendar, or a day it does not hold)."""
    def regular(at: datetime) -> bool | None:
        if calendar is None:
            return None
        try:
            return calendar.day_at(at).in_regular_session(at)
        except CalendarRefused:
            return None
    return regular


class ChartMinutes:
    """The newest minutes of the charted symbols (module text). Thread safe: the stream's lanes
    call `trades` and `bar`, the thread `watch` and `snapshot`. `regular` tells whether an
    instant is in the regular session, None when the calendar cannot say."""

    def __init__(self, keep: int, regular: Callable[[datetime], bool | None]) -> None:
        self._keep = keep
        self._regular = regular
        self._lock = threading.Lock()
        self._watched: frozenset[str] = frozenset()
        self._minutes: dict[str, dict[datetime, _Minute]] = {}
        self.counts: collections.Counter[str] = collections.Counter()

    def watch(self, symbols: frozenset[str]) -> None:
        """Keep the minutes of exactly `symbols` from now on; a symbol that leaves loses them."""
        with self._lock:
            self._watched = symbols
            for symbol in set(self._minutes) - symbols:
                del self._minutes[symbol]

    def trades(self, rows: list[dict[str, Any]]) -> None:
        """Trade rows of the stream's trades lane (`BotTicks.add`); never raises."""
        try:
            with self._lock:
                for row in rows:
                    if row.get("ticker") in self._watched:
                        self._trade(row)
        except Exception as exc:  # noqa: BLE001 - never ends the lane the bot trades on
            self._failed("trades", exc)

    def _trade(self, row: Mapping[str, Any]) -> None:
        trade = Print(_price(row["price"]), _time(row["sip_timestamp"]),
                      _codes(row.get("conditions")))
        if trade.conditions & NO_PRICE:
            return
        regular = self._regular(trade.time)
        if regular is None:
            self.counts["trade_session_unknown"] += 1
            return
        minute = self._minute(row["ticker"], minute_of(trade.time))
        if minute is None or minute.final:
            return
        minute.volume += _price(row.get("size") or 0)
        if price_setting(trade, regular):
            minute.take(trade.price)

    def bar(self, message: Mapping[str, Any]) -> None:
        """One message of the stream's minute bars (`AM`); never raises."""
        try:
            with self._lock:
                if message.get("sym") not in self._watched:
                    return
                start = datetime.fromtimestamp(int(message["s"]) / MS_PER_SECOND, UTC)
                minute = self._minute(message["sym"], start)
                if minute is None:
                    return
                minute.open, minute.high = _price(message["o"]), _price(message["h"])
                minute.low, minute.close = _price(message["l"]), _price(message["c"])
                minute.volume, minute.final = _price(message["v"]), True
        except Exception as exc:  # noqa: BLE001 - never ends the lane the bot trades on
            self._failed("bars", exc)

    def _minute(self, symbol: str, start: datetime) -> _Minute | None:
        """The symbol's minute at `start`, made when new; None when it is older than every
        minute kept (a late message for a minute already dropped)."""
        minutes = self._minutes.setdefault(symbol, {})
        if start not in minutes:
            if len(minutes) > self._keep and start < min(minutes):
                return None
            minutes[start] = _Minute()
            for old in sorted(minutes)[:-self._keep - 1]:
                del minutes[old]
        return minutes.get(start)

    def _failed(self, where: str, exc: Exception) -> None:
        self.counts[f"{where}_failed"] += 1
        if self.counts[f"{where}_failed"] == 1:
            log.error("chart minutes: a %s message was not taken: %s", where, type(exc).__name__)

    def snapshot(self, now: datetime) -> tuple[api.LiveSymbolMinutes, ...]:
        """Per charted symbol (one with none yet too) its minutes with a price, oldest first: at
        most `keep` closed ones (before `now`'s minute) and the minute in progress."""
        current = minute_of(now)
        with self._lock:
            held = {s: sorted(self._minutes.get(s, {}).items()) for s in self._watched}
        result = []
        for symbol, minutes in sorted(held.items()):
            rows = [api.LiveMinute(start, m.open, m.high, m.low, m.close, m.volume, m.final)
                    for start, m in minutes
                    if m.open is not None and m.high is not None and m.low is not None
                    and m.close is not None and start <= current]
            closed = [r for r in rows if r.start < current][-self._keep:]
            forming = [r for r in rows if r.start == current]
            result.append(api.LiveSymbolMinutes(symbol, tuple(closed + forming)))
        return tuple(result)


class ChartBars:
    """The stream's bars slot with the chart's minutes beside the run's sink: every message,
    drop and gap goes to `inner` first, unchanged; the chart takes the messages only."""

    def __init__(self, inner: Any, minutes: ChartMinutes) -> None:
        self.inner = inner
        self.minutes = minutes

    def add(self, message: Mapping[str, Any], arrived: Any) -> None:
        self.inner.add(message, arrived)
        self.minutes.bar(message)

    def down(self, down: Any, cause: str) -> None:
        self.inner.down(down, cause)

    def gap(self, down: Any, up: Any, cause: str) -> None:
        self.inner.gap(down, up, cause)

    def refusal(self, cutoff: Any) -> str | None:
        return self.inner.refusal(cutoff)


def wanted(wants: api.ChartWantsV1, now: datetime, want_for: timedelta,
           most: int) -> frozenset[str]:
    """The symbols of `wants` asked for within `want_for` of `now`; refused (ValueError) when one
    is not a chart ticker or they are more than `most`."""
    symbols = frozenset(w.symbol for w in wants.wants if now - w.asked_at <= want_for)
    if any(not CHART_SYMBOL.match(s) for s in symbols):
        raise ValueError("wants.json names a symbol that is not a chart ticker")
    if len(symbols) > most:
        raise ValueError(f"wants.json names {len(symbols)} symbols, more than {most}")
    return symbols


class ChartLiveFile:
    """The thread of the module text. `start`/`stop` as the quotes file's thread."""

    def __init__(self, cfg: Config, minutes: ChartMinutes, feed: Feed,
                 now: Callable[[], datetime],
                 clock_ns: Callable[[], int] = time.time_ns) -> None:
        folder = cfg.root / cfg.run.data_dir / cfg.chart.live_dir
        self._wants_path: Path = folder / WANTS_FILE
        self._minutes_path: Path = folder / MINUTES_FILE
        self._interval = float(cfg.chart.live_write_seconds)
        self._want_for = timedelta(seconds=float(cfg.chart.live_want_seconds))
        self._most = cfg.chart.live_max_symbols
        self._max_lag = float(cfg.chart.live_max_lag_seconds)
        self._clock_ns = clock_ns
        self._lagging = False
        self._lags: list[dict[str, str]] = []  # stretches of lag to journal
        self._minutes = minutes
        self._feed = feed
        self._now = now
        self._symbols: frozenset[str] = frozenset()
        self._lock = threading.Lock()
        self._failing = False
        self._failed_now = False  # a failure in the pass running now
        self._failures: list[dict[str, str]] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name=THREAD_NAME, daemon=True)
            self._thread.start()

    def stop(self, timeout_seconds: float) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout_seconds)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.pass_once()
            self._stop.wait(self._interval)

    def _wants(self, now: datetime) -> frozenset[str]:
        """The charted symbols; none when the file is missing, and none (a failure kept for the
        loop) when it cannot be read or is refused."""
        try:
            return wanted(api.read_chart_wants(self._wants_path), now, self._want_for, self._most)
        except FileNotFoundError:
            return frozenset()
        except (OSError, ValueError) as exc:  # ContractError is a ValueError
            self._fail(exc)
            return frozenset()

    def _fail(self, exc: Exception) -> None:
        self._failed_now = True
        with self._lock:
            if not self._failing:
                self._failures.append({"error": type(exc).__name__})
            self._failing = True

    def pass_once(self) -> bool:
        """One pass (module text); True when it wrote the file. Never raises: a failure is kept
        for the loop and the old file stays."""
        self._failed_now = False
        try:
            now = self._now()
            symbols = self._wants(now)
            lag = self._feed.tick_lag_seconds(self._clock_ns())
            lagging = lag > self._max_lag
            if lagging and not self._lagging:
                with self._lock:
                    self._lags.append({"lag_seconds": f"{lag:.1f}"})
            self._lagging = lagging
            if lagging:
                symbols = frozenset()  # the stops' stream comes first
            if symbols != self._symbols:
                self._feed.want_trades(CHART_TRADES, symbols)  # before follow: T rides along
                self._minutes.watch(symbols)
            if symbols:
                self._feed.follow(symbols)  # also keeps them asked for (`unfollow_idle`)
            self._symbols = symbols
            self._minutes_path.parent.mkdir(parents=True, exist_ok=True)
            api.write_chart_live(self._minutes_path,
                                 api.ChartLiveV1(now, self._minutes.snapshot(now)))
        except Exception as exc:  # noqa: BLE001 - the display thread must outlive a bug
            self._fail(exc)
            return False
        if not self._failed_now:
            with self._lock:
                self._failing = False
        return True

    def journal_failures(self, engine: Engine) -> None:
        """On the loop thread: journal the failures reported since the last call."""
        with self._lock:
            failures, self._failures = self._failures, []
            lags, self._lags = self._lags, []
        if failures or lags:
            with engine.store.transaction():
                for body in failures:
                    engine.store.append(CHART_LIVE_FAILED, body, run_id=engine.run_id)
                for body in lags:
                    engine.store.append(CHART_LIVE_LAGGING, body, run_id=engine.run_id)
