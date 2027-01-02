"""Command line entry point: read-only commands plus the stage-3 manual trade commands."""

from __future__ import annotations

import argparse
import dataclasses
import os
import signal
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from tickr import config as config_module
from tickr import overrides
from tickr.broker import registry
from tickr.broker.base import Broker, BrokerError
from tickr.calendar import CalendarRefused, SessionCalendar, ny_date_of
from tickr.data.base import MarketData, QuoteSource
from tickr.data.massive_lists import MassiveScreeners, StreamTotals
from tickr.data.massive_profiles import MassiveProfiles
from tickr.data.security_types import TypesLog
from tickr.engine.core import GONE_CLOSED, ORDER_OBSERVED, ORDER_RESOLVED, Engine, EntryRefused
from tickr.engine.manual import (
    CLOSE_WAITS,
    ManualRefused,
    check_window,
    close_refusal,
    operator_flatten_deadline,
    plan_probe,
    run_until_closed,
)
from tickr.lock import (
    LOCK_FILE,
    MAINTAIN_LOCK_FILE,
    AlreadyRunning,
    SingleInstanceLock,
    recorded_holder,
)
from tickr.model.stream import GapBarSink
from tickr.risk.timers import current_window
from tickr.runtime import stopmarker
from tickr.runtime.bar_arrivals import BarArrivals
from tickr.runtime.extended_watch import ExtendedWatchFeed
from tickr.runtime.massive_bars import StreamBars
from tickr.runtime.massive_feed import MassiveFeed
from tickr.runtime.massive_market import (
    BarSinks,
    DayLists,
    GuardedTotals,
    MassiveMarket,
    known_by,
)
from tickr.runtime.trade_events import TradeEventWakes
from tickr.store import MIGRATIONS, EnvironmentMismatch, Store
from tickr.version import UNRECORDED, CodeVersionUnknown, running_code_version

if TYPE_CHECKING:
    from tickr.live.control import Switch
    from tickr.live.fence import LiveFence
    from tickr.observers.runner import ObserverSet
    from tickr.runtime.account import DisplayReads
    from tickr.runtime.evaluation import Evaluator
    from tickr.runtime.market import StreamInbox
    from tickr.runtime.model_process import ModelProcess


def data_paths(cfg: config_module.Config) -> tuple[Path, Path]:
    data = cfg.root / cfg.run.data_dir
    return cfg.database, data / LOCK_FILE


def _code_version(cfg: config_module.Config) -> str:
    """The running code version, once per command, before its run starts: every run and
    every trade it opens is tagged with it. CodeVersionUnknown refuses the start."""
    return running_code_version(os.environ, cfg.run.code_version_timeout_seconds)


def _require_environment(store: Store, cfg: config_module.Config) -> None:
    """Before a run starts: the database must be this environment's own."""
    try:
        store.require_environment(cfg.environment_name)
    except EnvironmentMismatch:
        store.close()
        raise


def _status(path: Path) -> int:
    cfg = config_module.load(path)
    gate = config_module.trading_gate(cfg)
    database, lock_path = data_paths(cfg)
    print(f"environment: {cfg.environment_name}")
    print(f"trading gate: {'open' if gate.open else 'closed'} ({gate.cause})")
    pid = recorded_holder(lock_path)
    print("bot: not running" if pid is None
          else f"bot: pid {pid} recorded, process exists (lock not verified)")
    stopped = stopmarker.describe(cfg)
    if stopped is not None:
        print(f"starts refused: {stopped}")
    if not database.exists():
        print("database: not created yet")
        return 0
    try:
        store = Store.open_readonly(database)
    except sqlite3.Error as exc:
        print(f"database: unreadable ({exc})")
        return 1
    try:
        version = store.schema_version
        if version != len(MIGRATIONS):
            print(f"database: schema v{version}, this code expects v{len(MIGRATIONS)}")
            return 1
        print(f"database: schema v{version}, {store.run_count()} runs")
        last = store.last_run()
        if last is not None:
            ended = last["ended_at"] or "still open"
            print(f"last run: started {last['started_at']}, ended {ended}"
                  f" ({last['end_cause'] or 'no cause recorded'})")
    finally:
        store.close()
    return 0


def _diagnostics(args: argparse.Namespace) -> int:
    """Write the secret-free diagnostics bundle (see `tickr.diagnostics`). Read-only; safe
    while the bot runs."""
    import contextlib
    import io

    from tickr import diagnostics

    cfg = config_module.load(args.config)
    days = cfg.run.diagnostics_days if args.days is None else args.days
    try:
        version = _code_version(cfg)
    except CodeVersionUnknown as exc:
        version = f"unknown: {exc}"
    status = io.StringIO()
    with contextlib.redirect_stdout(status):
        _status(args.config)
    try:
        entries = diagnostics.build(cfg, args.config, args.out, now=NOW(), days=days,
                                    version=version, status_text=status.getvalue())
    except diagnostics.DiagnosticsRefused as exc:
        raise ManualRefused(str(exc)) from exc
    for entry in entries:
        print(f"{entry['bytes']:>10}  {entry['path']}")
    print(f"wrote {args.out} ({len(entries)} files)")
    return 0


def _configured_broker(cfg: config_module.Config) -> Broker:
    from tickr.runtime.alerts import token_pending_text

    def token_pending() -> None:
        print(f"waiting: {token_pending_text(cfg)}", file=sys.stderr, flush=True)

    return registry.adapter(cfg).chosen_broker(cfg, token_pending)


@dataclass(frozen=True)
class RunAdapters:
    """What `tickr run` talks to: the broker, market data, and the start and stop of what runs
    beside the Massive feed (the arrival record; the demo's and the tests' own streams).
    `on_feed`, when set, gives the run's market data on the run's Massive feed
    (`runtime.massive_market`: every quote from that stream); without it `market` is used as it
    is (one of the two is set)."""

    broker: Broker
    market: MarketData | None
    start_stream: Callable[[], None]
    stop_stream: Callable[[], None]
    # The broker behind the account file's balances and fills, read on their own thread; None
    # when there is no real broker to read (the demo's simulated exchange keeps simulated time
    # and is not made for a second thread): those fields then stay null.
    display_reads: DisplayReads | None = None
    on_feed: Callable[[MassiveFeed], MarketData] | None = None
    # The minute-bar sink of the run's Massive stream, built on the run's calendar; None when
    # the run reads no bars from the stream (the demo's and the tests' fakes).
    stream_bars: Callable[[SessionCalendar], GapBarSink] | None = None
    # The last four characters of each environment's app key (broker-v1); None when there is no
    # real broker, which writes no broker file.
    key_endings: Mapping[str, str | None] | None = None
    # The Live switch's fence inside `broker`; None in an environment without one.
    live_fence: LiveFence | None = None


def _configured_run_adapters(cfg: config_module.Config,
                             on_stream_error: Callable[[str, Exception], None],
                             on_token_pending: Callable[[], None]) -> RunAdapters:
    broker = registry.adapter(cfg).bot_adapters(cfg, on_token_pending)
    profiles = MassiveProfiles(cfg, now=NOW)
    # the one set of sinks `run` builds on its calendar, before `on_feed`: the minute bars and
    # the lists' whole-market totals, in the stream's bars slot with the arrival record
    built: list[tuple[StreamBars, GuardedTotals]] = []
    arrivals = BarArrivals(cfg, on_stream_error) if cfg.massive.arrival_log_enabled else None

    def stream_bars(calendar: SessionCalendar) -> GapBarSink:
        built.append((StreamBars(cfg, calendar, known_by(profiles)),
                      GuardedTotals(StreamTotals(cfg, calendar), on_stream_error)))
        return BarSinks(*built[-1], *(() if arrivals is None else (arrivals,)))

    def on_feed(feed: MassiveFeed) -> MarketData:
        if len(built) != 1:  # run builds exactly one bars sink, before it builds the feed
            raise RuntimeError(f"on_feed needs one stream_bars sink, has {len(built)}")
        bars, totals = built[0]
        if arrivals is not None:
            arrivals.live_since = feed.stream.bars_live_since
        lists = DayLists(cfg, MassiveScreeners(
            cfg, totals, record=TypesLog(cfg, now=NOW, on_error=on_stream_error)), now=NOW)
        return MassiveMarket(cfg, lists, profiles, bars, feed, now=NOW,
                             on_error=on_stream_error)

    return RunAdapters(broker, None, _nothing if arrivals is None else arrivals.start,
                       _nothing if arrivals is None else arrivals.stop, display_reads=broker,
                       key_endings=registry.adapter(cfg).app_key_endings(cfg),
                       on_feed=on_feed,
                       stream_bars=stream_bars, live_fence=broker.fence)


def _nothing() -> None:
    """No stream of the market data's own: the quotes come from the Massive feed."""


def _probe_adapters(cfg: config_module.Config) -> tuple[Broker, QuoteSource]:
    """The broker and Massive's one-off quotes for the manual probe commands."""
    from tickr.data.massive_quote import MassiveLastQuote
    from tickr.runtime.alerts import token_pending_text

    def token_pending() -> None:
        print(f"waiting: {token_pending_text(cfg)}", file=sys.stderr, flush=True)

    return registry.adapter(cfg).probe_broker(cfg, token_pending), MassiveLastQuote(cfg)


# Replaced in tests with fakes.
PROBE_ADAPTERS: Callable[[config_module.Config], tuple[Broker, QuoteSource]] = \
    _probe_adapters
# Replaced in tests with fakes. Arguments: config, stream error sink, token-pending hook.
RUN_ADAPTERS: Callable[[config_module.Config, Callable[[str, Exception], None],
                        Callable[[], None]], RunAdapters] = _configured_run_adapters
# The Massive market stream of a run (runtime.massive_feed); replaced in tests with fakes.
MARKET_FEED: Callable[[config_module.Config, GapBarSink | None], MassiveFeed] = MassiveFeed


def _default_notifier(cfg: config_module.Config) -> Any:
    from tickr.runtime.alerts import default_notifier, feed_path
    return default_notifier(cfg.alerts,
                            feed=feed_path(cfg.root, cfg.run.data_dir, cfg.alerts),
                            data_dir=cfg.root / cfg.run.data_dir,
                            devices_file=cfg.api.remote_devices_file,
                            revocation_file=cfg.api.remote_revocation_file)


def _disk_free(path: Path) -> int:
    from tickr.runtime.watchdog import disk_free
    return disk_free(path)


# Replaced in tests: free bytes on the data disk, which `tickr run` checks every loop pass.
DISK_FREE: Callable[[Path], int] = _disk_free
# Replaced in tests: the notifier `tickr run` alerts through (None = journal only).
NOTIFIER: Callable[[config_module.Config], Any] = _default_notifier
# Replaced in tests with a FakeBroker factory.
BROKER_FACTORY: Callable[[config_module.Config], Broker] = _configured_broker
NOW: Callable[[], datetime] = lambda: datetime.now(UTC)  # noqa: E731
SLEEP: Callable[[float], None] = time.sleep
# Replaced in tests (with SLEEP and NOW) so `tickr run` can live a whole day on a fake clock.
MONOTONIC: Callable[[], float] = time.monotonic


def _discovery_thread(run: Callable[[], None]) -> Any:
    from tickr.runtime.market import daemon_thread
    return daemon_thread(run)


def run_in_place(run: Callable[[], None]) -> None:
    """A discovery pass run inside the loop pass that starts it: on a fake clock (demo,
    rehearsals) a real thread would race the simulated time."""
    run()


# How `tickr run` runs a discovery pass (runtime.market.Spawn) and a pre-open history preload batch
# (runtime.preload): its own daemon thread; replaced with `run_in_place` (with SLEEP, NOW and
# MONOTONIC) wherever the run lives on a fake clock.
DISCOVERY_SPAWN: Callable[[Callable[[], None]], Any] = _discovery_thread


class _Interrupt:
    """First Ctrl-C asks for an orderly exit; the second one stops the command (stops rest)."""

    def __init__(self) -> None:
        self.requested = False

    def __call__(self, signum: int, frame: Any) -> None:
        if self.requested:
            raise KeyboardInterrupt
        self.requested = True
        print("exit requested: closing the position through the normal exit path "
              "(Ctrl-C again to stop and leave the stop resting)", file=sys.stderr)


@contextmanager
def _engine(path: Path, broker: Broker | None = None,
            precheck: Callable[[Engine], None] | None = None, *,
            opens_trades: bool, recover: bool = True,
            environment: str | None = None) -> Iterator[Engine]:
    """Lock, open the store, recover (not with `recover=False`: a command that must send
    nothing, such as resolve-order, gets the engine before any reconcile or step; the next
    bot start recovers as always). `precheck` runs on the records before recovery (which
    may already send cancels or orders). A command that can open a trade (`opens_trades`)
    refuses without a code version; one that only manages, exits or unfences existing trades
    (resume, exit-all, clear-fence) is never blocked by it: it records "-" (shown as null) and
    prints the cause, because closing a position must always work. `environment`: whose
    records to open, when not the one the bot runs in."""
    from tickr.runtime.live_switch import keep_pause

    cfg = config_module.load(path)
    if environment is not None:
        cfg = dataclasses.replace(cfg, run=dataclasses.replace(cfg.run, environment=environment))
    try:
        version = _code_version(cfg)
    except CodeVersionUnknown as exc:
        if opens_trades:
            raise
        print(f"warning: code version unknown ({exc}); this run is recorded without one",
              file=sys.stderr)
        version = UNRECORDED
    database, lock_path = data_paths(cfg)
    with SingleInstanceLock(lock_path):
        store = Store.open(database, busy_timeout_seconds=cfg.run.database_busy_timeout_seconds)
        _require_environment(store, cfg)
        keep_pause(cfg, store)
        run_id = store.start_run(environment=cfg.environment_name, config_digest=cfg.digest,
                                 strategy="manual", strategy_version="-", code_version=version)
        cause = "crashed"
        try:
            try:
                calendar: SessionCalendar | None = SessionCalendar.load(
                    (cfg.root / cfg.session.calendar_file).parent)
            except CalendarRefused:
                calendar = None  # closes at once, as `operator_flatten_deadline` without a calendar
            engine = Engine(store, broker if broker is not None else BROKER_FACTORY(cfg), cfg,
                            run_id, lambda: config_module.trading_gate(cfg),
                            close_refusal=lambda: close_refusal(cfg, calendar, NOW()))
            if precheck is not None:
                precheck(engine)
            if recover:
                engine.recover()
            yield engine
            cause = "finished"
        except KeyboardInterrupt:
            cause = "interrupted"
            raise
        except (EntryRefused, ManualRefused):
            cause = "refused"
            raise
        finally:
            store.end_run(run_id, cause)
            store.close()


def _drive(engine: Engine, flatten_at: datetime | None, hold: float | None) -> int:
    interrupt = _Interrupt()
    previous = signal.signal(signal.SIGINT, interrupt)
    try:
        waiting = run_until_closed(engine, sleep=SLEEP, monotonic=time.monotonic, now=NOW,
                                   flatten_at=flatten_at,
                                   interrupted=lambda: interrupt.requested, hold_seconds=hold,
                                   notify=lambda line: print(line, file=sys.stderr))
    finally:
        signal.signal(signal.SIGINT, previous)
    fences = engine.fences()
    for trade_id in waiting:
        name = next((f"{f}:{trade_id}" for f in CLOSE_WAITS if f"{f}:{trade_id}" in fences),
                    f"exit-refused:{trade_id}")
        cause = fences.get(name, "closing order refused")
        print(f"trade {trade_id}: {cause}. Look in the {engine.broker_name} app, then "
              f"`tickr clear-fence {name}` and `tickr exit`.", file=sys.stderr)
    return 4 if waiting else 0


def _report(engine: Engine) -> None:
    for trade in engine.trades(open_only=False)[-1:]:
        row = engine.store.query("SELECT close_cause FROM trades WHERE trade_id = ?",
                                 (trade.trade_id,))[0]
        print(f"trade {trade.trade_id} {trade.symbol}: {trade.state}"
              f" ({row['close_cause'] or 'open'})")
    for name, cause in sorted(engine.fences().items()):
        print(f"fence {name}: {cause}")


def _decimal(text: str) -> Decimal:
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError(f"not a number: {text}") from exc


def _trade(args: argparse.Namespace) -> int:
    cfg = config_module.load(args.config)
    plan = plan_probe(cfg, args.symbol, args.limit, args.stop, args.quantity)
    calendar = SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)
    flatten_at = check_window(cfg, calendar, NOW())
    print(f"plan: BUY {plan.quantity} {plan.symbol} limit {plan.limit_price}, "
          f"stop {plan.stop_price}, planned loss {plan.planned_loss_usd} USD")
    with _engine(args.config, opens_trades=True) as engine:
        engine.open_trade(plan.symbol, plan.quantity, plan.limit_price, plan.stop_price,
                          plan.planned_loss_usd,
                          None if args.stop is not None
                          else cfg.webull_probe.stop_percent_below_fill)
        code = _drive(engine, flatten_at, float(cfg.webull_probe.hold_seconds))
        _report(engine)
    return code


def _resume(args: argparse.Namespace, *, exit_all: bool) -> int:
    cfg = config_module.load(args.config)
    try:
        calendar = SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)
        flatten_at = operator_flatten_deadline(cfg, calendar, NOW())
    except CalendarRefused as exc:
        print(f"calendar unreadable ({exc}): closing open trades now", file=sys.stderr)
        flatten_at = NOW()
    with _engine(args.config, opens_trades=False) as engine:
        if exit_all:
            for trade in engine.trades():
                engine.request_exit(trade.trade_id, "operator-exit")
        code = _drive(engine, flatten_at, None)
        _report(engine)
    return code


def _probe_replace_stop(args: argparse.Namespace) -> int:
    """Probe F5: move the open trade's stop once (tighten only) and print what Webull shows.
    Exit 0 confirmed, 3 refused or nothing changed, 4 the operator must look."""
    from tickr.engine import replace_probe

    cfg = config_module.load(args.config)
    gate = config_module.trading_gate(cfg)
    if not gate.open:
        raise ManualRefused(f"trading gate closed: {gate.cause}")
    calendar = SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)
    check_window(cfg, calendar, NOW())
    broker, market = PROBE_ADAPTERS(cfg)
    with _engine(args.config, broker, replace_probe.precheck, opens_trades=True) as engine:
        plan = replace_probe.plan_replace(engine, market, args.to, NOW())
        print(f"plan: stop {plan.stop.client_order_id} ({plan.stop.quantity} {plan.symbol}) "
              f"from {plan.current} to {plan.new}; bid {plan.bid}")
        verdict = replace_probe.Verdict.NOT_SENT
        if replace_probe.send(engine, plan, print):
            verdict = replace_probe.observe(engine, plan, sleep=SLEEP,
                                            monotonic=time.monotonic, out=print)
        print(f"F5 result: {verdict}")
        engine.reconcile()
        _report(engine)
    if verdict is replace_probe.Verdict.CONFIRMED:
        return 0
    return 3 if verdict is replace_probe.Verdict.NOT_SENT else 4


def _probe_extended(args: argparse.Namespace) -> int:
    """Probe F7 in the pre-market or post-market: which stops Webull accepts, fills and
    triggers there (engine/session_probe.py). Exit 0 answered, 3 refused, 4 the operator must
    close a leftover position in the Webull app."""
    from tickr.engine import session_probe

    cfg = config_module.load(args.config)
    gate = config_module.trading_gate(cfg)
    if not gate.open:
        raise ManualRefused(f"trading gate closed: {gate.cause}")
    if not session_probe.SYMBOL.match(args.symbol):
        raise ManualRefused(f"{args.symbol!r} is not a ticker")
    calendar = SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)
    session, end = session_probe.check_time(cfg, calendar, NOW())
    _, lock_path = data_paths(cfg)
    with SingleInstanceLock(lock_path):
        broker, market = PROBE_ADAPTERS(cfg)
        folder = session_probe.evidence_folder(cfg, NOW())
        print(f"probe-extended {args.symbol} in the {session} (ends {end.isoformat()}); "
              f"evidence in {folder}")
        code = session_probe.run(cfg, broker, market, args.symbol, folder, now=NOW,
                                 sleep=SLEEP, out=print, session=session, session_end=end)
        print(f"summary: {folder / 'summary.json'}")
        return code


def _probe_history_paging(args: argparse.Namespace) -> int:
    """Probe H2c in the pre-market or post-market: how the order history pages when one day
    holds more orders than one page (engine/paging_probe.py). Exit 0 answered, 3 refused, 4
    the operator must cancel a leftover probe order in the Webull app."""
    from tickr.engine import paging_probe, session_probe

    cfg = config_module.load(args.config)
    gate = config_module.trading_gate(cfg)
    if not gate.open:
        raise ManualRefused(f"trading gate closed: {gate.cause}")
    if not session_probe.SYMBOL.match(args.symbol):
        raise ManualRefused(f"{args.symbol!r} is not a ticker")
    calendar = SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)
    session, end = session_probe.check_time(cfg, calendar, NOW())
    _, lock_path = data_paths(cfg)
    with SingleInstanceLock(lock_path):
        broker, market = PROBE_ADAPTERS(cfg)
        folder = session_probe.evidence_folder(cfg, NOW(), "paging")
        print(f"probe-history-paging {args.symbol} in the {session} (ends {end.isoformat()}); "
              f"evidence in {folder}")
        code = paging_probe.run(cfg, broker, market, args.symbol, folder, now=NOW,
                                sleep=SLEEP, out=print, session=session, session_end=end)
        print(f"summary: {folder / 'summary.json'}")
        return code


def _probe_open_orders_paging(args: argparse.Namespace) -> int:
    """Probe H2d in the pre-market or post-market: how the open-orders list pages while more
    orders work than the bot holds at 20 slots (engine/paging_probe.py). Exit 0 answered, 3
    refused, 4 the operator must cancel a leftover probe order in the Webull app."""
    from tickr.engine import paging_probe, session_probe

    cfg = config_module.load(args.config)
    gate = config_module.trading_gate(cfg)
    if not gate.open:
        raise ManualRefused(f"trading gate closed: {gate.cause}")
    if not session_probe.SYMBOL.match(args.symbol):
        raise ManualRefused(f"{args.symbol!r} is not a ticker")
    calendar = SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)
    session, end = session_probe.check_time(cfg, calendar, NOW())
    _, lock_path = data_paths(cfg)
    with SingleInstanceLock(lock_path):
        broker, market = PROBE_ADAPTERS(cfg)
        folder = session_probe.evidence_folder(cfg, NOW(), "open-orders")
        print(f"probe-open-orders-paging {args.symbol} in the {session} "
              f"(ends {end.isoformat()}); evidence in {folder}")
        code = paging_probe.run_open_orders(cfg, broker, market, args.symbol, folder, now=NOW,
                                            sleep=SLEEP, out=print, session=session,
                                            session_end=end)
        print(f"summary: {folder / 'summary.json'}")
        return code


def _probe_attached_stop(args: argparse.Namespace) -> int:
    """Probe F8 in the regular session: does Webull hold an entry's attached stop from the
    moment the entry fills (engine/attached_probe.py)? Exit 0 answered, 3 refused, 4 the
    operator must close a leftover position in the Webull app."""
    from tickr.engine import attached_probe, session_probe

    cfg = config_module.load(args.config)
    gate = config_module.trading_gate(cfg)
    if not gate.open:
        raise ManualRefused(f"trading gate closed: {gate.cause}")
    if not session_probe.SYMBOL.match(args.symbol):
        raise ManualRefused(f"{args.symbol!r} is not a ticker")
    calendar = SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)
    check_window(cfg, calendar, NOW())
    _, lock_path = data_paths(cfg)
    with SingleInstanceLock(lock_path):
        broker, market = PROBE_ADAPTERS(cfg)
        folder = session_probe.evidence_folder(cfg, NOW(), "attached")
        print(f"probe-attached-stop {args.symbol}; evidence in {folder}")
        code = attached_probe.run(cfg, broker, market, args.symbol, folder, now=NOW,
                                  sleep=SLEEP, out=print)
        print(f"summary: {folder / 'summary.json'}")
        return code


def _probe_trailing(args: argparse.Namespace) -> int:
    """Probe T in the regular session: does Webull's trailing stop work as the broker stop for
    several positions (engine/trailing_probe.py)? Exit 0 answered, 3 refused, 4 the operator
    must close a leftover position in the Webull app."""
    from tickr.engine import session_probe, trailing_probe

    cfg = config_module.load(args.config)
    gate = config_module.trading_gate(cfg)
    if not gate.open:
        raise ManualRefused(f"trading gate closed: {gate.cause}")
    if not session_probe.SYMBOL.match(args.symbol):
        raise ManualRefused(f"{args.symbol!r} is not a ticker")
    calendar = SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)
    check_window(cfg, calendar, NOW())
    _, lock_path = data_paths(cfg)
    with SingleInstanceLock(lock_path):
        broker, market = PROBE_ADAPTERS(cfg)
        folder = session_probe.evidence_folder(cfg, NOW(), "trailing")
        print(f"probe-trailing {args.symbol}; evidence in {folder}")
        code = trailing_probe.run(cfg, broker, market, args.symbol, folder, now=NOW,
                                  sleep=SLEEP, out=print)
        print(f"summary: {folder / 'summary.json'}")
        return code


def _configured_trade_events_source(cfg: config_module.Config, broker: Any = None) -> Any:
    return registry.adapter(cfg).trade_events_source_from_config(cfg, broker)


# Replaced in tests with a fake event source. The run passes its broker (whose account the
# events then name); the events probe passes none.
TRADE_EVENTS_SOURCE: Callable[..., Any] = _configured_trade_events_source


def _trade_event_wakes(cfg: config_module.Config, engine: Engine) -> TradeEventWakes | None:
    """The account's trade events waking Detail reads, or None when `[orders]
    trade_event_wakes` is off. The source is built on the events thread: a missing SDK or
    credential leaves the bot to polling alone."""
    if not cfg.orders.trade_event_wakes:
        return None
    return TradeEventWakes(lambda: TRADE_EVENTS_SOURCE(cfg, engine.broker), engine.wake_detail,
                           connect_seconds=float(cfg.orders.event_wake_connect_seconds),
                           reconnect_seconds=float(cfg.orders.event_wake_reconnect_seconds),
                           now=NOW)


def _bot_journal_changes(cfg: config_module.Config, since: datetime) -> list[dict[str, Any]]:
    """The running bot's `order-observed` journal rows since `since`: the time its own polling
    saw each order change, read from a read-only connection."""
    database, _ = data_paths(cfg)
    if not database.exists():
        return []
    store = Store.open_readonly(database)
    try:
        rows = store.journal(ORDER_OBSERVED)
    finally:
        store.close()
    return [{"at": row.at_utc, "source": "bot-journal", "client_order_id": row.key,
             "raw_status": row.body.get("raw_status"),
             "filled_quantity": row.body.get("filled_quantity")}
            for row in rows if datetime.fromisoformat(row.at_utc) >= since]


def _probe_trade_events(args: argparse.Namespace) -> int:
    """Read-only probe M3 (docs/manual-trade.md): the account's gRPC trade events next to the
    bot's polling. Sends no orders. Exit 0 a subscription was accepted, 4 none was."""
    from tickr.engine import session_probe, trade_events_probe

    cfg = config_module.load(args.config)
    minutes = cfg.webull_probe.trade_events_minutes if args.minutes is None else args.minutes
    if minutes <= 0:
        print("refused: --minutes must be above 0", file=sys.stderr)
        return 2
    settings = trade_events_probe.ProbeSettings(
        timedelta(minutes=minutes).total_seconds(),
        float(cfg.webull_probe.trade_events_reconnect_seconds),
        float(cfg.orders.detail_poll_seconds), cfg.orders.detail_reads_per_step)
    _, lock_path = data_paths(cfg)
    pid = recorded_holder(lock_path)
    try:
        source = TRADE_EVENTS_SOURCE(cfg)
    except BrokerError as exc:  # a host off the allowlist, a credential variable not set
        print(f"refused: {exc}", file=sys.stderr)
        return 3

    def run(reads: Any, journal: Any, mode: str) -> int:
        folder = session_probe.evidence_folder(cfg, NOW(), "trade-events")
        print(f"probe-trade-events for {minutes} min ({mode}); evidence in {folder}")
        code = trade_events_probe.run(source, reads, journal, settings, folder, now=NOW,
                                      sleep=SLEEP, out=print,
                                      environment=cfg.environment_name)
        print(f"summary: {folder / trade_events_probe.SUMMARY_FILE}")
        return code

    if pid is not None:
        # The bot polls: no HTTP read from here (the route limits are per App Key, C2).
        return run(None, lambda since: _bot_journal_changes(cfg, since),
                   f"bot pid {pid} running: its journal is the polling side")
    with SingleInstanceLock(lock_path):  # a bot starting meanwhile would share the routes
        broker, _ = PROBE_ADAPTERS(cfg)
        return run(broker, None, "bot stopped: the probe polls")


def _probe_prev_day(args: argparse.Namespace) -> int:
    """Read-only, overnight (docs/manual-trade.md): when the previous session's Massive day
    files and splits appear before the 04:00 ET start. Exit 0 at the window's end, 3 refused."""
    from tickr.model import prevday_probe
    from tickr.model.errors import ModelRefused

    cfg = config_module.load(args.config)
    if args.summary:
        prevday_probe.summary(cfg, print)
        return 0
    try:
        calendar = SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)
        return prevday_probe.run(cfg, calendar, now=NOW, sleep=SLEEP, out=print)
    except (ModelRefused, CalendarRefused) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3


def _probe_feed_arrival(args: argparse.Namespace) -> int:
    """Read-only measurement for one trading day (tickr.model.arrival): Massive minute bars with
    their receipt times, into a compressed capture. No orders, no model.
    Exit 0 recorded, 3 refused, 1 the stream failed."""
    import threading

    from tickr.model import arrival
    from tickr.model.errors import ModelRefused

    cfg = config_module.load(args.config)
    calendar = SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)
    try:
        day = calendar.day(ny_date_of(NOW()))
        arrival.capture_folder(cfg, day.ny_date.isoformat())
        arrival.credential(cfg.massive.api_key_variable)
    except (CalendarRefused, ModelRefused) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3
    stop = threading.Event()
    previous = {sig: signal.signal(sig, lambda *_: stop.set())
                for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        return arrival.record(cfg, day, stop, print)
    except ModelRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _report_feed_arrival(args: argparse.Namespace) -> int:
    """Read-only: the arrival report of one day from its captures and the day's flat file
    (fetched from Massive's flat files, or the given path). Exit 0 printed, 3 refused."""
    from tickr.model import arrival, massive
    from tickr.model.errors import ModelRefused

    cfg = config_module.load(args.config)
    calendar = SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)
    try:
        day = calendar.day(datetime.strptime(args.day, "%Y-%m-%d").date())
        paths = args.capture or arrival.day_captures(cfg, args.day)
        if not paths:
            raise ModelRefused("capture_missing", args.day)
        flat_path = args.flat_file or massive.History(cfg).fetch(args.day)
        flat = massive.read_day_file(Path(flat_path).read_bytes(), args.day)
        result = arrival.report(arrival.read_captures(paths), flat, day,
                                cfg.massive.arrival_report_points_seconds)
    except (CalendarRefused, ModelRefused, ValueError, OSError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3
    for line in arrival.render(result):
        print(line)
    return 0


def _compare_stream_day(args: argparse.Namespace) -> int:
    """Read-only: a stream-built day file against the day's published flat file (fetched from
    Massive's flat files, or the given path). Report only. Exit 0 printed, 3 refused."""
    from tickr.model import massive, streamday
    from tickr.model.errors import ModelRefused

    cfg = config_module.load(args.config)
    calendar = SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)
    try:
        day = calendar.day(datetime.strptime(args.day, "%Y-%m-%d").date())
        built = streamday.read(cfg, args.day, args.stream_file)
        flat_path = args.flat_file or massive.History(cfg).fetch(args.day)
        flat = massive.read_day_file(Path(flat_path).read_bytes(), args.day)
        result = streamday.compare(built, flat, day,
                                   cfg.massive.arrival_report_points_seconds[-1])
    except (CalendarRefused, ModelRefused, ValueError, OSError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3
    for line in streamday.render(result):
        print(line)
    return 0


def _check_quote(args: argparse.Namespace) -> int:
    """Read-only: one Massive last quote through the probes' quote path, and whether its age
    passes the check `probe-replace-stop` applies. Sends no orders. Exit 0 fresh, 3 not."""
    from tickr.engine.replace_probe import read_quote, stale_cause

    cfg = config_module.load(args.config)
    _, market = PROBE_ADAPTERS(cfg)
    quote = read_quote(market, args.symbol)
    age, stale = stale_cause(cfg, quote, NOW())
    print(f"{quote.symbol}: bid {quote.bid} ask {quote.ask}, provider time "
          f"{quote.provider_time.isoformat()}, age {age} s, "
          f"limit {cfg.risk.max_quote_age_seconds} s")
    if stale is not None:
        print(f"STALE: {stale}: the probes will refuse; the quotes may be delayed")
        return 3
    print(f"OK: quote is {age} s old (limit {cfg.risk.max_quote_age_seconds} s)")
    return 0


def _explain(args: argparse.Namespace) -> int:
    """Read-only: the latest decision of the active strategy recorded today for one symbol,
    from the decision file. No broker, no database writes. Exit 0 found, 1 none or unreadable."""
    from tickr.api.contract import explain
    from tickr.observers.log import DecisionLog
    from tickr.research.errors import RecordFileError

    cfg = config_module.load(args.config)
    day = ny_date_of(NOW())
    try:
        record = DecisionLog.from_config(cfg).latest_active(day, args.symbol)
    except (RecordFileError, OSError) as exc:
        print(f"decision file unreadable: {exc}", file=sys.stderr)
        return 1
    if record is None:
        print(f"no decision recorded for {args.symbol} on {day.isoformat()} "
              f"({cfg.environment_name})")
        return 1
    e = explain(cfg.environment_name, day, record)
    print(f"{e.symbol} {e.day.isoformat()}: {e.verdict} by {e.strategy} {e.version} at "
          f"{e.decided_at.isoformat()} (bar {e.bar_start.isoformat()}), setup {e.setup or '-'}")
    print(f"admission: {e.admission}"
          + (f" ({e.refusal_cause})" if e.refusal_cause is not None else ""))
    for c in e.checks:
        value = ("" if c.measured is None and c.threshold is None
                 else f": {c.measured} {c.operator} {c.threshold}")
        note = f" [{c.note}]" if c.note else ""
        print(f"  {'pass' if c.passed else 'FAIL'} {c.rule}{value}{note}")
    print(f"first failed check: {e.first_failed_check or 'none'}")
    return 0


def _maintain(args: argparse.Namespace) -> int:
    """Archive finished days' capture and decision files, prune caches and old archives,
    checkpoint the database (see `tickr.maintain`). Runs beside a running bot under its own
    lock (a second run is refused); holds the bot's lock too when it is free, so no bot starts
    meanwhile. Dry run unless --apply. Exit 0 done, 1 an archive or delete failed, 3 refused."""
    from tickr import maintain

    cfg = config_module.load(args.config)
    database, lock_path = data_paths(cfg)
    try:
        calendar = SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)
    except CalendarRefused as exc:
        raise ManualRefused(f"calendar unreadable: {exc}") from exc
    with SingleInstanceLock(lock_path.with_name(MAINTAIN_LOCK_FILE)):
        bot_lock = SingleInstanceLock(lock_path)
        try:
            bot_lock.acquire()
        except AlreadyRunning:
            bot_lock = None
        try:
            return maintain.run(cfg, calendar, database, ny_date_of(NOW()), apply=args.apply,
                                out=print, bot_running=bot_lock is None)
        except maintain.MaintainRefused as exc:
            raise ManualRefused(str(exc)) from exc
        finally:
            if bot_lock is not None:
                bot_lock.release()


def _clear_stop(path: Path) -> int:
    """Remove the operator's stop and withdraw a stop-bot still waiting for a bot that is down,
    as Start does. Exit 0 something was removed, 1 nothing was or it failed."""
    from tickr.api import contract

    cfg = config_module.load(path)
    data = cfg.root / cfg.run.data_dir
    try:
        running = recorded_holder(data / LOCK_FILE) is not None
        cleared, withdrawn = stopmarker.clear(
            stopmarker.path(cfg),
            None if running else data / cfg.api.commands_dir / contract.INBOX)
    except OSError as exc:
        print(f"the stop could not be cleared ({type(exc).__name__}): it stays in force",
              file=sys.stderr)
        return 1
    for command_id in withdrawn:
        print(f"waiting stop-bot {command_id} withdrawn")
    if running:
        print("a bot process is still running: a stop-bot waiting for it is not withdrawn")
    if not cleared:
        print("no stop marker: starts were not refused")
        return 0 if withdrawn else 1
    print("stop marker removed: the bot may start again (the next scheduled start, or Start "
          "in the apps)")
    return 0


def _clear_fence(args: argparse.Namespace) -> int:
    with _engine(args.config, opens_trades=False) as engine:
        if not engine.clear_operator_fence(args.name):
            print(f"not an operator fence or not set: {args.name}", file=sys.stderr)
            return 1
        print(f"cleared {args.name}")
    return 0


def _resolve_order(args: argparse.Namespace) -> int:
    # No recovery first: its step would protect the shares the records still expect, sending
    # a stop on a symbol the operator has just made flat.
    with _engine(args.config, opens_trades=False, recover=False) as engine:
        refused = engine.resolve_order(args.order_id)
        if refused is not None:
            print(f"refused: {refused}", file=sys.stderr)
            return 1
        trade_id = engine.order(args.order_id).trade_id
        print(f"resolved {args.order_id}: trade {trade_id} closed as {ORDER_RESOLVED}; new "
              "entries stay refused for the rest of this New York day (its money is unknown)")
        for name, cause in sorted(engine.fences().items()):
            print(f"fence {name}: {cause}")
    return 0


def _close_gone(args: argparse.Namespace) -> int:
    # No recovery first, as resolve-order: its step would protect the shares the records
    # still expect.
    with _engine(args.config, opens_trades=False, recover=False) as engine:
        code = 0
        for trade_id in args.trade_ids:
            refused = engine.close_gone(trade_id)
            if refused is not None:
                print(f"refused {trade_id}: {refused}", file=sys.stderr)
                code = 1
                continue
            print(f"closed {trade_id} as {GONE_CLOSED}")
        for name, cause in sorted(engine.fences().items()):
            print(f"fence {name}: {cause}")
    return code


def _evaluator(cfg: config_module.Config, engine: Engine, source: MarketData,
               inbox: StreamInbox, calendar: SessionCalendar | None,
               last_broker_read_at: Callable[[], datetime | None],
               observers_refused: Callable[[str], None]
               ) -> tuple[Evaluator, ObserverSet] | None:
    """The active strategy wired to the entry desk, and the observers fed the same contexts
    (both write one decision log). None (entries off, status says why) when there is no
    trading calendar: entries are refused without one anyway. Observers that cannot be
    loaded are reported to `observers_refused` and left out: a shadow strategy never stops
    trading."""
    from tickr import settings_version
    from tickr.data.history import HistoryReader
    from tickr.observers.errors import ObserverError
    from tickr.observers.loader import load_active, load_observers, with_settings_version
    from tickr.observers.log import DecisionLog
    from tickr.observers.runner import Limits, ObserverSet, ProcessSpec
    from tickr.runtime.entries import EntryDesk
    from tickr.runtime.evaluation import Evaluator

    if calendar is None:
        return None
    loaded = load_active(cfg)  # ObserverError: caller refuses entries
    # No settings version, or one recorded with other contents: SettingsVersionError (an
    # ObserverError), so entries are refused, journaled and alerted like a strategy that
    # cannot load.
    loaded = with_settings_version(
        loaded, lambda: settings_version.for_active(cfg, loaded.values), engine.store)
    platform = settings_version.platform_part(cfg)
    log = DecisionLog.from_config(cfg)
    desk = EntryDesk(engine, cfg, calendar=calendar, last_broker_read_at=last_broker_read_at,
                     log=log, settings_version=loaded.settings_version,
                     versions=lambda c: settings_version.for_active(c, loaded.values))
    evaluator = Evaluator(engine, cfg, source, strategy=loaded.strategy, desk=desk,
                          history=HistoryReader.from_config(cfg, source, calendar),
                          inbox=inbox, calendar=calendar, now=NOW, spawn=DISCOVERY_SPAWN,
                          monotonic=MONOTONIC)
    try:
        shadows = load_observers(cfg)
    except ObserverError as exc:
        observers_refused(str(exc))
        shadows = ()
    kept = []
    for shadow in shadows:  # an observer without a settings version is left out alone
        try:
            kept.append(with_settings_version(
                shadow, lambda s=shadow: settings_version.for_observer(platform, s.values),
                engine.store))
        except ObserverError as exc:
            observers_refused(str(exc))
    shadows = tuple(kept)
    # The observers run in a child process the bot owns, built again there from their folders
    # (observers.runner), so they never share the trading thread's interpreter lock.
    observers = ObserverSet(shadows, log, cfg.observers.max_evaluation_seconds,
                            cfg.observers.queue_size, cfg.risk.max_quote_age_seconds,
                            cfg.risk.max_clock_skew_seconds,
                            process=ProcessSpec(cfg.root, tuple(cfg.observers.strategy_modules),
                                                log.directory, platform,
                                                config_module.credential_variables(cfg)),
                            limits=Limits(timedelta(seconds=float(
                                cfg.observers.forget_symbol_seconds)),
                                cfg.observers.history_sends_per_pass),
                            slow_in_row=cfg.observers.max_slow_evaluations_in_row)
    return evaluator, observers


def _entries_off(store: Store, watch: Any, run_id: str, exc: Exception) -> str:
    """The active strategy or its settings version was refused at start: no entries this run.
    Journaled (`strategy-not-loaded`, with the settings version's refusal word when that is
    the cause) and alerted, never a silent disable; the status shows it as the entry block."""
    from tickr.runtime.alerts import AlertKind
    from tickr.runtime.service import STRATEGY_NOT_LOADED

    cause = str(exc)
    refusal = getattr(exc, "cause", None)
    with store.transaction():
        store.append(STRATEGY_NOT_LOADED, {"cause": cause,
                                           **({} if refusal is None
                                              else {"settings_version_refused": refusal})},
                     run_id=run_id)
    watch.alert(AlertKind.STRATEGY_NOT_LOADED, f"entries off for this run: {cause}")
    return cause


def _closer(observers: ObserverSet, cfg: config_module.Config) -> Callable[[], None]:
    """Shutdown step: let queued observer evaluations finish (bounded), close the log."""
    def close() -> None:
        observers.close(float(cfg.observers.max_evaluation_seconds))
    return close


def _run(path: Path) -> int:
    """The bot job (via `tickr.runtime run-bot`): run until SIGTERM, then drain.
    Exit 0 after a clean drain (SIGTERM or a stop-bot command), 3 refused while the operator's
    stop marker exists, 5 when the drain hit its deadline."""
    from tickr.api.settingsapply import promote_at_start
    from tickr.data.capture import BOT_START, BOT_STOP, CaptureError, CaptureWriter
    from tickr.data.health import StreamHealth
    from tickr.live.control import StoreUnusable
    from tickr.observers.errors import ObserverError
    from tickr.runtime import service
    from tickr.runtime.account import AccountReads
    from tickr.runtime.alert_routing import routing_path, skipped_by
    from tickr.runtime.alerts import ALERT_TITLE, Alerter, AlertKind, token_pending_text
    from tickr.runtime.chart_live import ChartBars, ChartLiveFile, ChartMinutes, regular_in
    from tickr.runtime.live_switch import LiveSwitch, keep_pause
    from tickr.runtime.liveprotection import LiveProtection
    from tickr.runtime.market import (
        MarketRuntime,
        StreamInbox,
        journal_capture_failed,
    )
    from tickr.runtime.quotes import QuoteFile
    from tickr.runtime.signals import StopRequest, install_stop_handler, restore_handlers
    from tickr.runtime.watch import ALERT, Watch

    cfg = config_module.load(path)
    stopped = stopmarker.describe(cfg)
    if stopped is not None:
        print(f"refused: {stopped}", file=sys.stderr)
        return 3
    database, lock_path = data_paths(cfg)
    with SingleInstanceLock(lock_path):
        # Loosening settings changes wait for the next session (backlog S5): the first start
        # on a later New York date writes them, then the config is loaded again.
        note, written = promote_at_start(cfg, path, NOW())
        if note is not None:
            print(note, file=sys.stderr, flush=True)
        if written:
            cfg = config_module.load(path)
        if owner_values := overrides.current(cfg):
            print("settings: changed from the apps, over the config file: " + ", ".join(
                f"{k} = {v}" for k, v in owner_values.items()), file=sys.stderr, flush=True)
        strategy = service.strategy_id(cfg)
        version = _code_version(cfg)
        store = Store.open(database, busy_timeout_seconds=cfg.run.database_busy_timeout_seconds,
                           now=NOW)
        _require_environment(store, cfg)
        keep_pause(cfg, store)
        run_id = store.start_run(environment=cfg.environment_name, config_digest=cfg.digest,
                                 strategy=strategy.name, strategy_version=strategy.version,
                                 code_version=version)
        stop = StopRequest()
        previous = install_stop_handler(stop)
        cause = "crashed"
        inbox = StreamInbox()
        adapters: RunAdapters | None = None
        capture: CaptureWriter | None = None
        observers: ObserverSet | None = None
        watch: Watch | None = None
        account_reads: AccountReads | None = None
        market: MarketRuntime | None = None
        quote_file: QuoteFile | None = None
        chart_file: ChartLiveFile | None = None
        feed: MassiveFeed | None = None
        watch_feed: ExtendedWatchFeed | None = None
        model: ModelProcess | None = None
        try:
            alerter = Alerter(cfg.alerts, f"{ALERT_TITLE} {cfg.environment_name}",
                              NOTIFIER(cfg), clock=NOW,
                              routing=skipped_by(routing_path(cfg)))

            def token_pending() -> None:  # before the SDK waits for the owner (no engine yet)
                outcome = alerter.alert(AlertKind.TOKEN_NEEDS_CONFIRMATION, token_pending_text(cfg))
                with store.transaction():
                    store.append(ALERT, outcome.journal_body(), run_id=run_id)

            adapters = RUN_ADAPTERS(cfg, inbox.on_error, token_pending)
            calendar = service.load_calendar(cfg)
            # The chart's live minutes (display only) beside the run's bars and trades.
            chart_minutes = ChartMinutes(cfg.chart.live_closed_minutes, regular_in(calendar))
            feed = MARKET_FEED(cfg, None if adapters.stream_bars is None
                               else ChartBars(adapters.stream_bars(calendar), chart_minutes))
            feed.ticks.chart = chart_minutes
            if adapters.on_feed is not None:
                source = adapters.on_feed(feed)
            elif adapters.market is not None:
                source = adapters.market
            else:
                raise RuntimeError("run adapters give no market data")
            from tickr.data.massive_quote import MassiveLastQuote
            last_nbbo = MassiveLastQuote(  # a watched symbol's book until its stream quote
                cfg, timeout_seconds=cfg.massive.watch_rest_timeout_seconds)
            watch_feed = ExtendedWatchFeed(
                cfg, feed, store, run_id, NOW,
                window_of=lambda at: current_window(calendar, cfg.session, at),
                last_quote=lambda symbol: last_nbbo.snapshot([symbol])[0])
            engine = Engine(store, adapters.broker, cfg, run_id,
                            lambda: config_module.trading_gate(cfg),
                            clock=lambda: NOW().timestamp(),
                            close_refusal=lambda: close_refusal(cfg, calendar, NOW()),
                            watch_quote=watch_feed.quote, watch_refresh=watch_feed.refresh,
                            monotonic=MONOTONIC,
                            window_now=lambda: current_window(calendar, cfg.session, NOW()),
                            market_live=feed.up)
            live = LiveSwitch.of(engine, adapters.live_fence, NOW)
            engine.gate = live.gate
            capture = CaptureWriter.from_config(cfg, source.provider)
            # Marks the start in the capture, so a gap in the screener lists is visibly downtime.
            # Best effort: a capture that cannot be written never keeps the bot from starting.
            try:
                capture.event(BOT_START, NOW(), run_id=str(run_id), code_version=version)
            except CaptureError as exc:
                journal_capture_failed(store, run_id, BOT_START, exc,
                                       cfg.market_data.failure_detail_max_chars)
            market = MarketRuntime(engine, cfg, source,
                                   health=StreamHealth.from_config(cfg), inbox=inbox,
                                   capture=capture, calendar=calendar,
                                   now=NOW, monotonic=MONOTONIC, spawn=DISCOVERY_SPAWN)
            watch = Watch(engine, cfg, alerter, NOW)

            def observers_refused(cause: str) -> None:
                with store.transaction():
                    store.append(service.OBSERVERS_NOT_LOADED, {"cause": cause}, run_id=run_id)
                watch.alert(AlertKind.OBSERVERS_STOPPED, f"observers not loaded: {cause}")

            entries_off = None
            evaluator, observers = None, None
            try:
                if cfg.model.enabled:  # the model decides instead of the strategy
                    wired = None
                    if calendar is not None:
                        from tickr.runtime.model_start import model_evaluator
                        evaluator, model = model_evaluator(
                            cfg, engine, inbox, calendar, feed.stream,
                            last_broker_read_at=lambda: bot.last_broker_read_at, now=NOW,
                            alert=lambda text: watch.alert(AlertKind.STRATEGY_NOT_LOADED, text))
                        strategy = dataclasses.replace(
                            strategy, settings_version=evaluator.desk.settings_version)
                else:
                    wired = _evaluator(cfg, engine, source, inbox, calendar,
                                       lambda: bot.last_broker_read_at, observers_refused)
            except ObserverError as exc:  # the bot still protects and exits; no entries
                wired, entries_off = None, _entries_off(store, watch, run_id, exc)
            if wired is not None:
                evaluator, observers = wired
                # The status shows the settings version the desk records (None: entries off).
                strategy = dataclasses.replace(
                    strategy, settings_version=evaluator.desk.settings_version)
                market.screen = evaluator.strategy  # discovery applies its liquidity rules
            # Display reads (balance, account kind, today's fills) on their own thread.
            if adapters.display_reads is not None:
                account_reads = AccountReads(adapters.display_reads,
                                             float(cfg.orders.balance_read_seconds), NOW)
            # The stream's quotes for the apps, on their own thread (display only).
            quote_file = QuoteFile(inbox, cfg.root / cfg.run.data_dir / cfg.api.quotes_file,
                                   float(cfg.api.quotes_write_seconds), NOW)
            chart_file = ChartLiveFile(cfg, chart_minutes, feed, NOW)
            bot = service.Service(engine, now=NOW, calendar=calendar, strategy=strategy,
                                  paths=service.ServicePaths.from_config(cfg), market=market,
                                  evaluator=evaluator, entries_off=entries_off,
                                  observers=observers, watch=watch,
                                  account_reads=account_reads, key_endings=adapters.key_endings,
                                  quote_file=quote_file,
                                  chart_file=chart_file,
                                  disk_free=DISK_FREE,
                                  protection=LiveProtection(cfg, Path(path)),
                                  trade_events=_trade_event_wakes(cfg, engine), live=live)
            market.bind()
            feed.start()
            adapters.start_stream()
            quote_file.start()
            chart_file.start()
            if account_reads is not None:
                account_reads.start()
            clean = bot.run(should_stop=lambda: stop.requested, sleep=SLEEP,
                            monotonic=MONOTONIC)
            how = (f"operator command {bot.stopped_by}" if bot.stopped_by is not None
                   else "broker key removed" if bot.key_removed else stop.signal_name)
            cause = f"stopped ({how})" if clean else "shutdown-deadline"
        except StoreUnusable as exc:  # Live trades here: no start without its switch
            cause = str(exc)
            raise
        finally:
            # Each step guarded: a failing SDK disconnect must not skip recording the run end.
            # The discovery pass in flight ends before the capture files close.
            discovery_stop = float(cfg.runtime.discovery_stop_seconds)
            for step in ((adapters.stop_stream if adapters is not None else None),
                         ((lambda: model.close(0)) if model is not None else None),
                         ((lambda: feed.stop(0)) if feed is not None else None),
                         ((lambda: watch_feed.close()) if watch_feed is not None else None),
                         ((lambda: account_reads.stop(0)) if account_reads is not None
                          else None),
                         ((lambda: quote_file.stop(0)) if quote_file is not None else None),
                         ((lambda: chart_file.stop(0)) if chart_file is not None else None),
                         ((lambda: market.close(discovery_stop)) if market is not None
                          else None),
                         # Trades received after the last loop pass (the stream is stopped).
                         ((lambda: capture.flush_trades(NOW())) if capture is not None
                          else None),
                         ((lambda: capture.event(BOT_STOP, NOW(), run_id=str(run_id),
                                                 cause=cause)) if capture is not None else None),
                         (capture.close if capture is not None else None),
                         (_closer(observers, cfg) if observers is not None else None),
                         (watch.flush_alerts if watch is not None else None),
                         lambda: restore_handlers(previous),
                         lambda: store.end_run(run_id, cause),
                         store.close):
                if step is None:
                    continue
                try:
                    step()
                except Exception as exc:  # noqa: BLE001 - finish the remaining steps
                    print(f"shutdown step failed: {type(exc).__name__}", file=sys.stderr)
    if not clean:
        print("shutdown deadline reached with work pending: check orders and position in the "
              f"{cfg.broker.display_name} app, then `tickr status`", file=sys.stderr)
    return 0 if clean else 5


def _check_config(path: Path) -> int:
    text = path.read_text("utf-8")
    problems = config_module.uncommented_keys(text)
    for line, key in problems:
        print(f"{path}:{line}: key {key!r} has no comment")
    cfg = config_module.load(path)
    gate = config_module.trading_gate(cfg)
    print(f"environment: {cfg.environment_name}")
    print(f"config digest: {cfg.digest}")
    print(f"active strategy: {cfg.strategy.active}")
    from tickr.runtime.jobtimes import check_backtest_folder
    try:
        check_backtest_folder(cfg)
    except config_module.ConfigError as exc:
        print(f"lab refused: {exc}")
        return 1
    print(f"trading gate: {'open' if gate.open else 'closed'} ({gate.cause})")
    from tickr.observers.errors import ObserverError
    from tickr.observers.loader import load_active
    try:
        loaded = load_active(cfg)
    except ObserverError as exc:
        print(f"strategy refused: {exc}")
        return 1
    print(f"strategy: {loaded.identity} needs {loaded.strategy.prior_sessions_needed} prior "
          f"sessions, history_sessions = {cfg.market_data.history_sessions}")
    return 1 if problems else 0


def _typed(name: str, purpose: str) -> bool:
    """Whether the operator typed `name`; without a terminal (docker run without -it), no."""
    try:
        return input(f"Type {name} {purpose}: ").strip() == name
    except EOFError:
        return False


def _authorize(args: argparse.Namespace) -> int:
    """Shows what the record will name, and writes it only when the owner types the
    environment's name (docs/deploy-server.md)."""
    from tickr.live import authorize

    cfg = config_module.load(args.config)
    try:
        found = authorize.draft(cfg, args.environment, datetime.now(UTC))
        print(f"environment: {found.environment}")
        print(f"broker key: ••••{found.key.key_last4} (generation {found.key.generation}) of the "
              f"account {found.key.account_label}")
        print(f"owner of the key: Tickr account {found.key.owner}")
        print(f"most lost in a day: {cfg.risk.max_daily_loss_usd} USD, largest position: "
              f"{cfg.risk.position_notional_cap_usd} USD (both can be changed in the app)")
        print("This allows trading with real money once live trading is turned on.")
        if not _typed(found.environment, "to authorize"):
            print("nothing was written")
            return 1
        authorize.write(found)
    except authorize.AuthorizeRefused as exc:
        print(f"refused: {exc}")
        return 1
    print(f"written: {found.path}, revision {found.revision}")
    return 0


class _NoKey:
    """The broker of an account no key reads: nothing can be read or sent."""

    def __getattr__(self, name: str) -> object:
        raise BrokerError("no key reads this account")


def _unread(cfg: config_module.Config, armed: Switch) -> str | None:
    """The digest of the account the key in place reads, None without a key. ManualRefused if it
    is the one live trading ran on, or if which one it is cannot be told: never taken as gone."""
    from tickr.live.control import Winding

    named = dataclasses.replace(cfg, run=dataclasses.replace(cfg.run,
                                                             environment=armed.environment))
    key = config_module.committed_key(named, named.environment)
    if isinstance(key, config_module.GateResult):
        if key.cause != config_module.NO_KEY:
            raise ManualRefused(key.cause)
        return None
    if key.account_digest != armed.account_digest:
        return key.account_digest
    if armed.winding is Winding.LIMITS:
        raise ManualRefused("live trading waits for its changed money limits: confirm them or "
                            "turn it off in the app")
    raise ManualRefused("the key in place is for the account live trading ran on, so the bot turns "
                        "it off itself once nothing is open; if that account is gone, remove its "
                        "key on the site first")


def _give_up_live(args: argparse.Namespace) -> int:
    """Turn a Live switch off whose account no key reads any more (docs/operations.md)."""
    from tickr.live.control import LiveRefused, State, StoreUnusable
    from tickr.live.environments import live_environments, open_store

    cfg = config_module.load(args.config)
    name = args.environment
    if name not in live_environments(cfg):
        raise ManualRefused(f"live trading cannot be turned on for {name}")
    try:
        store = open_store(cfg)
        armed = store.switch(name)
        if armed.state is not State.WINDING_DOWN:
            raise ManualRefused("live trading is not being turned off")
        _unread(cfg, armed)
        with _engine(args.config, cast(Broker, _NoKey()), opens_trades=False, recover=False,
                     environment=name) as engine:
            print("Look in the broker's app first: whatever the old account still holds stays "
                  "there, and the bot will not watch it.")
            for trade in engine.trades():
                print(f"open in the records, closed there only: {trade.trade_id} {trade.symbol}")
            for order in engine.live_orders():
                print(f"order in the records, ended there only: {order.client_order_id} "
                      f"{order.symbol}")
            if not _typed(name, "to turn live trading off"):
                print("nothing was changed")
                return 1
            # Again: the site and its key worker ran on while the name was typed.
            store.give_up(name, _unread(cfg, armed), NOW(), engine.write_off_account)
    except StoreUnusable as exc:
        raise ManualRefused(str(exc)) from exc
    except LiveRefused as exc:
        raise ManualRefused(exc.cause.value) from exc
    except sqlite3.Error as exc:
        raise ManualRefused(f"the records cannot be used ({type(exc).__name__})") from exc
    print("live trading is off: the bot goes back to paper at its next start")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tickr")
    parser.add_argument("--config", type=Path, default=Path("config/bot.toml"),
                        help="path to bot.toml")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check-config", help="validate config and show the trading gate")
    sub.add_parser("status", help="show environment, gate, bot liveness and last run")
    trade = sub.add_parser("trade", help="one protected manual trade within the "
                           "[brokers.webull.probe] limits")
    trade.add_argument("symbol")
    trade.add_argument("--limit", type=_decimal, required=True, help="entry limit price, USD")
    trade.add_argument("--stop", type=_decimal,
                       help="stop price, USD (default from [brokers.webull.probe])")
    trade.add_argument("--quantity", type=_decimal,
                       help="shares (default from [brokers.webull.probe])")
    replace = sub.add_parser("probe-replace-stop",
                             help="probe F5: tighten the open trade's stop once by replace")
    replace.add_argument("--to", type=_decimal, required=True, help="new stop price, USD")
    extended = sub.add_parser("probe-extended", help="probe F7 in the pre-market or "
                              "post-market, bot stopped, account flat: which stops Webull "
                              "accepts and triggers there")
    extended.add_argument("symbol")
    paging = sub.add_parser("probe-history-paging", help="probe H2c in the pre-market or "
                            "post-market, bot stopped, account flat: far limit orders placed "
                            "and cancelled until the history pages")
    paging.add_argument("symbol")
    open_paging = sub.add_parser("probe-open-orders-paging", help="probe H2d in the "
                                 "pre-market or post-market, bot stopped, account flat: far "
                                 "limit orders kept working while the open-orders list is read")
    open_paging.add_argument("symbol")
    attached = sub.add_parser("probe-attached-stop", help="probe F8 in the regular session, "
                              "bot stopped, account flat: does an entry's attached stop protect "
                              "its fill at once")
    attached.add_argument("symbol")
    trailing = sub.add_parser("probe-trailing", help="probe T in the regular session, bot "
                              "stopped, account flat: does Webull's trailing stop work as "
                              "the broker stop")
    trailing.add_argument("symbol")
    sub.add_parser("run", help="the bot service: protect, obey commands, drain on "
                   "SIGTERM")
    sub.add_parser("resume", help="recover after a crash and keep protecting open trades")
    sub.add_parser("exit", help="close every open trade through the normal exit path")
    quote = sub.add_parser("check-quote", help="read-only: is the Massive quote fresh enough "
                           "for the probes? Sends no orders")
    quote.add_argument("symbol")
    events = sub.add_parser("probe-trade-events", help="read-only probe M3: record the "
                            "account's gRPC trade events next to the polling; sends no orders")
    events.add_argument("--minutes", type=int, help="how long to listen (default "
                        "[brokers.webull.probe] trade_events_minutes)")
    prev_day = sub.add_parser("probe-prev-day", help="read-only, overnight ([probe] "
                              "prev_day_*): when the previous session's Massive day files and "
                              "splits appear before the 04:00 ET start; sends no orders")
    prev_day.add_argument("--summary", action="store_true", help="print the first-available "
                          "times over every captured night; sends no request")
    sub.add_parser("probe-feed-arrival", help="read-only measurement for today, 04:00-20:00 "
                   "ET: Massive minute bars with their receipt times into "
                   "a compressed capture (docs/operations.md); no orders, no model")
    arrival_report = sub.add_parser("report-feed-arrival", help="read-only: the arrival "
                                    "report of a day's captures against its flat file")
    arrival_report.add_argument("day", help="New York date, YYYY-MM-DD")
    arrival_report.add_argument("--capture", type=Path, action="append",
                                help="capture file (repeatable; default: all of the day's)")
    arrival_report.add_argument("--flat-file", type=Path,
                                help="the day's minute_aggs file (default: fetched from Massive)")
    stream_day = sub.add_parser("compare-stream-day", help="read-only: a stream-built day "
                                "file against the day's published minute_aggs file")
    stream_day.add_argument("day", help="New York date, YYYY-MM-DD")
    stream_day.add_argument("--stream-file", type=Path,
                            help="stream-built day file (default: [massive] stream_day_dir)")
    stream_day.add_argument("--flat-file", type=Path,
                            help="the day's minute_aggs file (default: fetched from Massive)")
    explain_parser = sub.add_parser("explain", help="read-only: the latest decision recorded "
                                    "today for a symbol, with every check")
    explain_parser.add_argument("symbol")
    diag = sub.add_parser("diagnostics", help="read-only: a zip of config, recent logs and "
                          "alerts, database row counts and status, with no secrets "
                          "(docs/operations.md)")
    diag.add_argument("--out", type=Path, required=True, help="the zip to write (must not exist)")
    diag.add_argument("--days", type=int, default=None,
                      help="days of logs and alerts; default [run] diagnostics_days")
    maint = sub.add_parser("maintain", help="gzip finished days' capture and decision files, "
                           "prune caches and old archives, checkpoint the database (also beside "
                           "a running bot; dry run by default)")
    maint.add_argument("--apply", action="store_true", help="act; without it only print")
    fence = sub.add_parser("clear-fence", help="clear an operator fence after looking at it")
    fence.add_argument("name")
    resolve = sub.add_parser("resolve-order", help="with the bot stopped and the symbol flat "
                             "with no open orders in the broker's app: end an order no broker "
                             "read can settle and close its trade (docs/operations.md)")
    resolve.add_argument("order_id", help="the client order id the order-conflict, "
                         "order-missing or status-unknown fence names")
    gone = sub.add_parser("close-gone", help="with the bot stopped: close open trades whose "
                          "shares and orders the broker's traded account does not hold or know "
                          "(a paper account's reset) (docs/operations.md)")
    gone.add_argument("trade_ids", nargs="+", help="the open trades to close, e.g. t232")
    authorize = sub.add_parser("authorize-environment", help="write the owner authorization of an "
                               "environment that requires one, for the broker key and the "
                               "configuration in place now (docs/deploy-server.md)")
    authorize.add_argument("environment", help="the environment's name in [environments]")
    give_up = sub.add_parser("give-up-live", help="with the bot stopped: turn live trading off "
                             "when the account it ran on is no longer read by any key "
                             "(docs/operations.md)")
    give_up.add_argument("environment", help="the environment's name in [environments]")
    sub.add_parser("clear-stop", help="allow starts again after an operator stop-bot command")
    sub.add_parser("probe-news-delay", help="read-only, runs until Ctrl-C: polls Massive news, "
                   "Benzinga news and earnings and records each record's receipt time "
                   "(docs/operations.md)")
    sub.add_parser("poll-revisions", help="runs until Ctrl-C, only when [massive] "
                   "revision_poll_enabled: polls Benzinga earnings and news and keeps every "
                   "version received, with the poll coverage (docs/operations.md)")
    demo_parser = sub.add_parser("demo", help="a made-up trading day in its own folder "
                                 "(config/demo.toml) served on [api] demo_port; never talks to a "
                                 "broker")
    demo_way = demo_parser.add_mutually_exclusive_group()
    demo_way.add_argument("--build-fixture", action="store_true",
                          help="replay the day up to [demo] clock and store it in "
                          "demo-fixture/ (`tickr demo` does this on its own; docs/demo.md)")
    demo_way.add_argument("--still", action="store_true",
                          help="from [demo] clock on hold one position instead of the live "
                          "loop, so nothing on the apps' screens moves (docs/demo.md)")
    demo_way.add_argument("--record", action="store_true",
                          help="record the demo day the apps carry (their \"Demo day\" "
                          "switch) into contract/DemoDay.jsonl.xz (docs/demo.md)")
    args = parser.parse_args(argv)
    try:
        if args.command == "trade":
            return _trade(args)
        if args.command == "run":
            return _run(args.config)
        if args.command == "resume":
            return _resume(args, exit_all=False)
        if args.command == "exit":
            return _resume(args, exit_all=True)
        if args.command == "probe-replace-stop":
            return _probe_replace_stop(args)
        if args.command == "probe-extended":
            return _probe_extended(args)
        if args.command == "probe-history-paging":
            return _probe_history_paging(args)
        if args.command == "probe-open-orders-paging":
            return _probe_open_orders_paging(args)
        if args.command == "probe-attached-stop":
            return _probe_attached_stop(args)
        if args.command == "probe-trailing":
            return _probe_trailing(args)
        if args.command == "probe-feed-arrival":
            return _probe_feed_arrival(args)
        if args.command == "report-feed-arrival":
            return _report_feed_arrival(args)
        if args.command == "compare-stream-day":
            return _compare_stream_day(args)
        if args.command == "check-quote":
            return _check_quote(args)
        if args.command == "probe-trade-events":
            return _probe_trade_events(args)
        if args.command == "probe-prev-day":
            return _probe_prev_day(args)
        if args.command == "explain":
            return _explain(args)
        if args.command == "diagnostics":
            return _diagnostics(args)
        if args.command == "maintain":
            return _maintain(args)
        if args.command == "clear-fence":
            return _clear_fence(args)
        if args.command == "resolve-order":
            return _resolve_order(args)
        if args.command == "close-gone":
            return _close_gone(args)
        if args.command == "authorize-environment":
            return _authorize(args)
        if args.command == "give-up-live":
            return _give_up_live(args)
        if args.command == "clear-stop":
            return _clear_stop(args.config)
        if args.command == "check-config":
            return _check_config(args.config)
        if args.command == "status":
            return _status(args.config)
        if args.command == "probe-news-delay":
            from tickr.model import newsprobe
            return newsprobe.main(config_module.load(args.config))
        if args.command == "poll-revisions":
            from tickr.model import revpoll
            return revpoll.main(config_module.load(args.config))
        if args.command == "demo":
            from tickr.demo.run import main as demo_main
            repo = config_module.load(args.config).root
            return demo_main(repo, repo / "config" / "demo.toml", build=args.build_fixture,
                             record=args.record, still=args.still)
    except config_module.ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except (ManualRefused, EntryRefused) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3
    except EnvironmentMismatch as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3
    except CodeVersionUnknown as exc:
        print(f"refused: code version unknown: {exc}", file=sys.stderr)
        return 3
    except AlreadyRunning:
        print("refused: another tickr process holds the lock", file=sys.stderr)
        return 3
    return 2  # pragma: no cover


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
