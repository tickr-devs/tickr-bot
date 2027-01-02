"""`python -m tickr.runtime <command>`: the commands the server's jobs run (ops/systemd).

- `preflight`: run the checks, print the result as one JSON line, alert on failure. The last
  check makes the Webull token usable and alerts token-needs-confirmation while it waits.
- `run-bot -- <bot command...>`: preflight again (a failure alerts "bot did not start"), then
  run the bot under supervision; alert if it crashes. Never relaunches.
- `watchdog`: the separate end-of-day watchdog (runtime/watchdog.py): read-only broker checks
  after the flatten time, "bot down with an open trade" during the session, and near the
  flatten time one start a day of a down bot job so the bot flattens (it never sends orders).
  Exit 0 all clear, 1 something alerted, 2 config invalid, 3 no session today.
- `require-flat`: one read-only broker read of positions and open orders plus the database's
  open trades; exit 0 only when flat (the server deploy's gate, ops/systemd/deploy-server.sh).
  While keys are entered on the site and none is connected, the database alone decides.
- `migrate-database`: under the bot's lock (refused while a bot runs), bring the database to
  this code's schema (Store.open: a verified `<name>.pre-v<N>.sqlite3` copy first), never
  creating one; the server deploy runs it while
  the bot container is down, so the API and every other reader of the new release read the
  days the previous release wrote (ops/systemd/deploy-server.sh).
- `alert <kind> <text>`: show one alert (used to test notifications).
- `render-systemd`: write the systemd units and timers from ops/systemd (Linux server); installs
  nothing.
- `request-restart --cause <word>`: the server's watchdog restart command: write the restart
  request file the host's tickr-bot-restart.path watches (runtime/restartrequest.py).
- `request-start --cause <word>`: the server's Start (`[api] start_bot_command`): write the start
  request file the host's tickr-bot-start.path watches; the host starts a stopped or missing bot
  container and never touches a running one (runtime/restartrequest.py).

Output lines are JSON objects with a "record" field; Docker keeps them in the job's log.
The bot process itself journals its alerts in the database; these commands run outside the bot
(single-writer rule), so their record is the log line.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import sys
import time
import tomllib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import FrameType
from typing import Any

from tickr import config as config_module
from tickr.api import contract
from tickr.broker import registry
from tickr.broker.base import Broker, BrokerError
from tickr.calendar import CalendarRefused, SessionCalendar
from tickr.lock import LOCK_FILE, AlreadyRunning, SingleInstanceLock
from tickr.runtime import jobtimes, key_change, restartrequest, systemd, watchdog
from tickr.runtime.alert_routing import routing_path, skipped_by
from tickr.runtime.alerts import (
    ALERT_TITLE,
    Alerter,
    AlertKind,
    Delivery,
    Routing,
    default_notifier,
    feed_path,
    main_channel_names,
    route_all,
    token_pending_text,
)
from tickr.runtime.preflight import (
    ExitCode,
    PreflightCause,
    PreflightJob,
    PreflightResult,
    TokenProbe,
    record_path,
    record_text,
    run_preflight,
)
from tickr.runtime.signals import (
    STOP_SIGNALS,
    StopRequest,
    install_stop_handler,
    restore_handlers,
)
from tickr.runtime.supervisor import supervise
from tickr.store import MIGRATIONS, EnvironmentMismatch, Store

TITLE = ALERT_TITLE
SYSTEMD_TEMPLATE_DIR = Path("ops") / "systemd"
# The server's file layout (docs/deploy-server.md): no clone; the folder of bot.toml,
# compose.yaml and ports.env, and the env file the secrets unit writes (a path only, never read
# here).
SERVER_ETC = Path("/srv/tickr/etc")
SERVER_COMPOSE = SERVER_ETC / "compose.yaml"
SERVER_ENV_FILE = Path("/run/tickr/env")
SERVER_DATA = Path("/srv/tickr/data")
SERVER_CONFIG = "bot.toml"
SERVER_USER = "tickr"
# An [api] file name no file has, for a config whose name cannot be read (`_api_file`).
UNREADABLE_API_FILE = ".unreadable-api-file"


def _emit(record: str, body: dict[str, object]) -> None:
    print(json.dumps({"record": record, **body}, sort_keys=True), flush=True)


def _alerts_config(config_path: Path) -> config_module.AlertsConfig | None:
    """[alerts] even when the rest of the config is invalid; None if [alerts] itself is not."""
    try:
        data = tomllib.loads(config_path.read_text("utf-8"))
        return config_module.build_section("alerts", data.get("alerts"),
                                           config_module.AlertsConfig)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, config_module.ConfigError):
        return None


def _data_dir(config_path: Path) -> Path | None:
    """[run] data_dir even when the rest of the config is invalid; None when [run] itself is
    not readable."""
    try:
        data = tomllib.loads(config_path.read_text("utf-8"))
        run = config_module.build_section("run", data.get("run"), config_module.RunConfig)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, config_module.ConfigError):
        return None
    return config_path.resolve().parent.parent / run.data_dir


def _api_file(config_path: Path, key: str) -> str:
    """An [api] file name (the device list or the revocation floors) even when the rest of the
    config is invalid, so the push still reaches only each name's current holder. When it
    cannot be read, a name no file has: the push then goes to the local app and the
    Simulator only (`PushTokenStore.current`)."""
    try:
        name = tomllib.loads(config_path.read_text("utf-8"))["api"][key]
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, KeyError, TypeError):
        return UNREADABLE_API_FILE
    return name if isinstance(name, str) and name.strip() else UNREADABLE_API_FILE


def _feed(config_path: Path, alerts: config_module.AlertsConfig) -> Path | None:
    """The alerts feed file even when the rest of the config is invalid; None when [run]
    itself is not readable (Telegram still goes out)."""
    data = _data_dir(config_path)
    return None if data is None else data / alerts.feed_file


def _routing(config_path: Path, alerts: config_module.AlertsConfig) -> Routing:
    """The owner's alert routing; every kind on every channel when [run] is not readable."""
    data = _data_dir(config_path)
    return route_all if data is None else skipped_by(data / alerts.routing_file)


LIVE_ACTIVITY_TEST = "live-activity-test"
LIVE_ACTIVITY_CHANNEL_PROBE = "live-activity-channel-probe"


def _live_activity_test(config_path: Path) -> int:
    """A test Live Activity on every iPhone that registered for one: start, `[live_activity]
    test_updates` priority 5 updates, end, `test_seconds` apart. One JSON line per step; 0 when
    every step reached a device."""
    cfg = config_module.load(config_path)
    # Imported only here, as the watchdog does: the bot's process never loads the publisher.
    from tickr.runtime import live_activity
    from tickr.runtime.alerts import ApnsClient, ended_to_feed
    from tickr.runtime.push_tokens import PushTokenStore
    store = PushTokenStore(cfg.root / cfg.run.data_dir / cfg.alerts.push_tokens_file,
                           cfg.root / cfg.run.data_dir / cfg.api.remote_devices_file,
                           cfg.root / cfg.run.data_dir / cfg.api.remote_revocation_file)
    client = ApnsClient(cfg.alerts, store,
                        ended=ended_to_feed(feed_path(cfg.root, cfg.run.data_dir, cfg.alerts)))
    ok = live_activity.test_activity(cfg, client, WATCHDOG_NOW, time.sleep, _emit)
    return int(ExitCode.READY) if ok else int(ExitCode.FAILED)


def _live_activity_channel_probe(config_path: Path) -> int:
    """How often APNs takes broadcasts on one channel (`live_activity.probe_channels`): one JSON
    line per step; 0 when every probe channel was made and deleted."""
    cfg = config_module.load(config_path)
    from tickr.runtime import live_activity
    from tickr.runtime.alerts import ApnsClient, ended_to_feed
    from tickr.runtime.push_tokens import PushTokenStore
    store = PushTokenStore(cfg.root / cfg.run.data_dir / cfg.alerts.push_tokens_file,
                           cfg.root / cfg.run.data_dir / cfg.api.remote_devices_file,
                           cfg.root / cfg.run.data_dir / cfg.api.remote_revocation_file)
    # As the watchdog: a sign-in that expired is told to the feed when its tokens are dropped.
    client = ApnsClient(cfg.alerts, store,
                        ended=ended_to_feed(feed_path(cfg.root, cfg.run.data_dir, cfg.alerts)))
    # A stop signal (`docker stop` of the run's container) raises here, so the probe's finally
    # deletes the step's channel and prints its counts, as Ctrl-C does.
    previous = {sig: signal.signal(sig, _probe_stop) for sig in STOP_SIGNALS}
    try:
        ok = live_activity.probe_channels(cfg, client, WATCHDOG_NOW, time.sleep, _emit)
    except ProbeStopped:
        ok = False
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return int(ExitCode.READY) if ok else int(ExitCode.FAILED)


class ProbeStopped(BaseException):
    """A stop signal reached the channel probe (raised in its main thread by `_probe_stop`)."""


def _probe_stop(signum: int, frame: FrameType | None) -> None:
    raise ProbeStopped(signal.Signals(signum).name)


def _alert(config_path: Path, environment: str | None, kind: AlertKind, text: str) -> bool:
    """One alert through every channel this process has. True only when the main channel
    (`[alerts] main_channel`, the one that must reach the user) showed it and none failed."""
    alerts = _alerts_config(config_path)
    if alerts is None:
        _emit("alert", {"kind": kind.value, "text": text, "delivery": "no-alerts-config",
                        "error": None, "at": datetime.now(UTC).isoformat()})
        return False
    title = f"{TITLE} {environment}" if environment else TITLE
    notifier = default_notifier(alerts, feed=_feed(config_path, alerts),
                                data_dir=_data_dir(config_path),
                                devices_file=_api_file(config_path, "remote_devices_file"),
                                revocation_file=_api_file(config_path,
                                                          "remote_revocation_file"))
    alerter = Alerter(alerts, title, notifier, routing=_routing(config_path, alerts))
    outcomes = [alerter.alert(kind, text)]
    outcomes += alerter.flush()  # background channels before this process exits
    for outcome in outcomes:
        _emit("alert", outcome.journal_body())
    reached = any(o.delivery == Delivery.SHOWN and o.channel == alerts.main_channel
                  for o in outcomes)
    failed = any(o.delivery == Delivery.FAILED for o in outcomes)
    if notifier is None:
        names = main_channel_names(alerts)
        print(f"alert: no channel in this process: {', '.join(names)} are not set "
              "here. On the server the env file is "
              "loaded only by the container entrypoint, so `docker exec` sees none of it; "
              "use `docker compose ... --profile jobs run --rm preflight python -m "
              "tickr.runtime ... alert ...`", file=sys.stderr)
    return reached and not failed


def _token_probe(config_path: Path) -> TokenProbe:
    """Preflight check 6 over the Webull adapter: alerts token-needs-confirmation when the SDK
    starts waiting for the owner; returns the cause when the token is not usable."""
    def probe(cfg: config_module.Config) -> str | None:
        def pending() -> None:
            _alert(config_path, cfg.environment_name, AlertKind.TOKEN_NEEDS_CONFIRMATION,
                   token_pending_text(cfg))

        try:
            registry.adapter(cfg).check_token(cfg, pending)
        except BrokerError as exc:  # AdapterConfigError: names and causes only, no values
            return str(exc)
        except Exception as exc:  # noqa: BLE001 - no usable token; the type is the cause
            return type(exc).__name__
        return None
    return probe


# Replaced in tests: builds the preflight token probe for a config path.
TOKEN_PROBE = _token_probe


def _preflight(config_path: Path, failure: AlertKind, job: PreflightJob) -> PreflightResult:
    started = datetime.now(UTC)
    result = run_preflight(config_path, now=started, environ=os.environ,
                           token_probe=TOKEN_PROBE(config_path))
    _emit("preflight", result.journal_body())
    _record(result, job, started)
    # A bot the operator stopped is no failure: the watchdog reminds of it once a day
    # (operator-hold) instead of two failure alerts every morning.
    if result.cause is not None and not result.only_operator_stop:
        # A refused strategy alone does not stop the bot job: say "preflight failed", not
        # "bot did not start".
        kind = failure if result.blocks_start else AlertKind.PREFLIGHT_FAILED
        _alert(config_path, result.environment, kind, result.summary())
    return result


def _record(result: PreflightResult, job: PreflightJob, started: datetime) -> None:
    """The preflight's record for GET /system. Only with a loaded config (it names the data
    folder) that exists: the record never creates the data folder, whose absence is itself a
    preflight failure. It is for display only: any failure is printed and changes nothing else,
    the job goes on (a bot start never waits on it)."""
    cfg = result.config
    if cfg is None:
        return
    try:
        if not (cfg.root / cfg.run.data_dir).is_dir():
            return
        contract.write_atomic(record_path(cfg),
                              record_text(result, job, started, datetime.now(UTC)))
    except Exception as exc:  # noqa: BLE001 - a display record never stops the job
        _emit("preflight-record-failed", {"error": type(exc).__name__})


def _run_bot(config_path: Path, command: list[str]) -> int:
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        print("run-bot: give the bot command after --", file=sys.stderr)
        return int(ExitCode.CONFIG_INVALID)
    result = _preflight(config_path, AlertKind.BOT_DID_NOT_START, PreflightJob.BOT_START)
    if result.blocks_start or result.config is None:
        return int(result.exit_code)
    stop = StopRequest()
    previous = install_stop_handler(stop)
    try:
        runtime = result.config.runtime

        def overdue() -> None:
            _alert(config_path, result.environment, AlertKind.BOT_DID_NOT_STOP,
                   f"bot still running {runtime.stop_alert_after_seconds} s after SIGTERM; "
                   f"Docker kills it at {runtime.bot_exit_timeout_seconds} s: check orders "
                   "and position")

        ended = supervise(command, poll_seconds=runtime.supervisor_poll_seconds, stop=stop,
                          stop_alert_after_seconds=Decimal(runtime.stop_alert_after_seconds),
                          on_stop_overdue=overdue)
    finally:
        restore_handlers(previous)
    _emit("bot-exit", {"return_code": ended.return_code, "stop_signal": stop.signal_name,
                       "clean": ended.clean})
    if not ended.clean:
        _alert(config_path, result.environment, AlertKind.BOT_CRASHED, ended.describe())
    if ended.clean:
        return 0
    return ended.return_code if ended.return_code > 0 else int(ExitCode.FAILED)


def _configured_broker(cfg: config_module.Config,
                       on_token_pending: Callable[[], None]) -> Broker:
    return registry.adapter(cfg).chosen_broker(cfg, on_token_pending)


def _utc_now() -> datetime:
    return datetime.now(UTC)


# Replaced in tests: the watchdog's broker factory, clock, sleep and command runner (its one
# restart a day of the bot job). The watchdog only ever holds the broker through
# watchdog.ReadOnlyBroker.
WATCHDOG_BROKER: Callable[[config_module.Config, Callable[[], None]], Broker] = _configured_broker
WATCHDOG_NOW: Callable[[], datetime] = _utc_now
WATCHDOG_SLEEP: Callable[[float], None] = time.sleep
WATCHDOG_RUNNER: watchdog.Runner = watchdog.run_command
WATCHDOG_DISK_FREE: watchdog.DiskFree = watchdog.disk_free


ONE_DAY = timedelta(days=1)


def _hold_daily(again: Callable[[], None]) -> None:
    """Never ends: `again` once a day, at the hour of the first alert. That hour is when the
    owner deployed the config, so the repeat comes while the owner is awake, never at midnight; an
    invalid config has no time setting to trust."""
    while True:
        time.sleep(ONE_DAY.total_seconds())
        again()


# What the watchdog does after alerting an invalid config, instead of ending: the alert again
# once a day (replaced in tests).
WATCHDOG_HOLD: Callable[[Callable[[], None]], None] = _hold_daily
# New York days the watchdog runs before it returns; None (the job) = until it is stopped.
WATCHDOG_DAYS: int | None = None


class WatchdogStopped(BaseException):
    """A stop signal reached the watchdog (raised in its main thread by `_watchdog_stop`)."""

    def __init__(self, signal_name: str) -> None:
        super().__init__(signal_name)
        self.signal_name = signal_name


def _watchdog_stopping(signum: int, frame: FrameType | None) -> None:
    """A stop signal while the watchdog already stops: nothing more to do."""


def _ignore_stops() -> None:
    for sig in STOP_SIGNALS:
        signal.signal(sig, _watchdog_stopping)


def _watchdog_stop(signum: int, frame: FrameType | None) -> None:
    _ignore_stops()  # a second one must not break the stop off half-way
    raise WatchdogStopped(signal.Signals(signum).name)


def _push_threads(cfg: config_module.Config,
                  journal: Callable[[str, dict[str, Any]], None]) -> None:
    """The watchdog's push threads: the Live Activity publisher and the off-server alarm's
    writer, each while enabled, sharing one APNs client; with both off, no client, and an
    earlier off-server alarm file is removed."""
    # Imported only here: the bot's process never loads the Live Activity publisher or the
    # off-server alarm's writer.
    from tickr.runtime import live_activity, offsite
    from tickr.runtime.alerts import ApnsClient, ended_to_feed
    from tickr.runtime.push_tokens import PushTokenStore
    if not (cfg.live_activity.enabled or cfg.offsite_alarm.enabled):
        offsite.remove(cfg, journal)
        return
    store = PushTokenStore(cfg.root / cfg.run.data_dir / cfg.alerts.push_tokens_file,
                           cfg.root / cfg.run.data_dir / cfg.api.remote_devices_file,
                           cfg.root / cfg.run.data_dir / cfg.api.remote_revocation_file)
    client = ApnsClient(cfg.alerts, store,
                        ended=ended_to_feed(feed_path(cfg.root, cfg.run.data_dir, cfg.alerts)))
    live_activity.start(cfg, client, journal, WATCHDOG_NOW)
    offsite.start(cfg, client, journal, WATCHDOG_NOW)


def _watchdog(config_path: Path) -> int:
    from tickr.cli import data_paths

    cfg = config_module.load(config_path)
    jobtimes.check_timings(cfg)
    database, lock_path = data_paths(cfg)
    journal = watchdog.Journal(cfg.root / cfg.run.data_dir / cfg.runtime.watchdog_journal_file,
                               WATCHDOG_NOW)
    notifier = default_notifier(cfg.alerts,
                                feed=feed_path(cfg.root, cfg.run.data_dir, cfg.alerts),
                                data_dir=cfg.root / cfg.run.data_dir,
                                devices_file=cfg.api.remote_devices_file,
                                revocation_file=cfg.api.remote_revocation_file)
    alerter = Alerter(cfg.alerts, f"{TITLE} {cfg.environment_name}", notifier,
                      clock=WATCHDOG_NOW, routing=skipped_by(routing_path(cfg)))
    if notifier is None:
        # No channel (the main one is not set up): every alert is journaled "no-notifier" only.
        # Recorded once at the start so the journal says why nobody was told; the exit code is
        # then never 0, so the host scheduler shows a failed job.
        journal.write(watchdog.CHANNEL_REFUSED, {"cause": PreflightCause.ALERT_CHANNEL_MISSING,
                                                 "platform": sys.platform})

    def token_pending() -> None:
        sentinel.alert(AlertKind.TOKEN_NEEDS_CONFIRMATION,
                    token_pending_text(cfg))

    _push_threads(cfg, journal.write)
    status_path = cfg.root / cfg.run.data_dir / cfg.api.status_file
    sentinel = watchdog.Sentinel(cfg, alerter=alerter, journal=journal, lock_path=lock_path,
                                 status_path=status_path, data_dir=cfg.root / cfg.run.data_dir,
                                 free=WATCHDOG_DISK_FREE)
    running = cfg.root / cfg.run.data_dir / cfg.runtime.watchdog_running_file
    # A stop signal (Docker's SIGTERM on stop, recreate or host shutdown) ends the watchdog at
    # once, even inside a sleep, and removes the run marker; any other end leaves the marker, so
    # the next start reports it. The handlers come first; a stop before the marker work is done
    # leaves the marker as it is, so an earlier unclean end not yet reported is reported at the
    # next start (at worst one report of this run as unclean, never a lost one).
    previous = {sig: signal.signal(sig, _watchdog_stop) for sig in STOP_SIGNALS}
    code = int(ExitCode.READY)
    days = 0
    marked = False

    def finish_sends() -> None:  # this process ends: wait for the alerts still being sent
        for outcome in sentinel.completed(flush=True):
            journal.write(watchdog.ALERT, outcome.journal_body())

    try:
        try:
            watchdog.mark_running(running, WATCHDOG_NOW(), journal, sentinel)
            marked = True
            while WATCHDOG_DAYS is None or days < WATCHDOG_DAYS:
                days += 1
                code = _watchdog_day(cfg, sentinel, alerter, journal, database, lock_path,
                                     status_path, token_pending)
        except watchdog.Moved as moved:
            running.unlink(missing_ok=True)  # first, as on a stop signal
            finish_sends()
            journal.write(moved.kind, {})
            code = int(ExitCode.READY)
        running.unlink(missing_ok=True)
        _ignore_stops()  # it ends by itself: a stop signal has nothing left to do
    except WatchdogStopped as stop:
        # The marker goes first and the sends last: Docker kills a container that is still
        # running after its stop grace.
        if marked:
            running.unlink(missing_ok=True)
        journal.write(watchdog.STOPPED, {"signal": stop.signal_name})
        finish_sends()
        code = int(ExitCode.READY)
    finally:
        restore_handlers(previous)
    if notifier is None and code == ExitCode.READY:
        return int(ExitCode.FAILED)
    return code


def _watchdog_day(cfg: config_module.Config, sentinel: watchdog.Sentinel, alerter: Alerter,
                  journal: watchdog.Journal, database: Path, lock_path: Path, status_path: Path,
                  token_pending: Callable[[], None]) -> int:
    """One New York day of the watchdog: its broker checks on a session day and the sentinel's
    checks until the day ends (on a day without a session, the sentinel's only)."""
    now = WATCHDOG_NOW()
    until = watchdog.next_ny_midnight(now)
    try:
        day = watchdog.market_day(cfg, now)
        guard = watchdog.Watchdog(
            cfg, day, alerter=alerter, journal=journal, clock=WATCHDOG_NOW,
            sleep=WATCHDOG_SLEEP, lock_path=lock_path, database=database,
            status_path=status_path, runner=WATCHDOG_RUNNER, sentinel=sentinel,
            connect=lambda: watchdog.ReadOnlyBroker(WATCHDOG_BROKER(cfg, token_pending)))
    except CalendarRefused as exc:
        if exc.cause in watchdog.CLOSED_CAUSES:
            journal.write(watchdog.START, {"no_session": exc.cause.value})
            code = int(ExitCode.NO_SESSION)
        else:
            sentinel.alert_once("calendar_refused",
                                f"{watchdog.ny_day(now).isoformat()} {exc.cause.value}",
                                AlertKind.WATCHDOG_CANNOT_CHECK,
                                f"calendar refused today ({exc.cause.value}): check the "
                                f"{cfg.broker.display_name} app yourself after the flatten "
                                "time")
            code = int(ExitCode.FAILED)
        watchdog.watch_until(sentinel, until, clock=WATCHDOG_NOW, sleep=WATCHDOG_SLEEP)
        return code
    return guard.run(until)


def _render_systemd(args: argparse.Namespace) -> int:
    cfg = config_module.load(args.config)
    jobtimes.check_timings(cfg)
    jobtimes.check_backtest_folder(cfg)
    paths = systemd.Paths(compose=args.compose, config_host=args.etc / SERVER_CONFIG,
                          env_file=args.env_file, data=args.data, user=args.user,
                          image=args.image)
    try:
        compose_text = args.compose.read_text("utf-8")
    except OSError as exc:
        raise config_module.ConfigError(
            f"cannot read the compose file {args.compose}: {type(exc).__name__}") from exc
    # One zone for the timers and for GET /status `schedule` (api/schedule.py): [session] timezone.
    zone = args.timezone if args.timezone is not None else cfg.session.timezone
    filled = systemd.values(cfg, paths, zone, compose_text)
    for path in systemd.render_all(cfg, cfg.root / SYSTEMD_TEMPLATE_DIR, args.out, filled):
        print(path)
    return 0


REQUEST_RESTART = "request-restart"


def _request_restart(config_path: Path, cause: str) -> int:
    """The server's watchdog restart command: write the restart request file for the host's
    tickr-bot-restart.path (runtime/restartrequest.py). Exit 0 when written, 1 with the one
    cause when refused (nothing written)."""
    cfg = config_module.load(config_path)
    at = datetime.now(UTC)
    try:
        restartrequest.write_request(restartrequest.request_path(cfg), at, cause)
    except restartrequest.RestartRequestRefused as exc:
        _emit(REQUEST_RESTART, {"requested": False, "cause": exc.cause.value,
                                "detail": exc.detail})
        return int(ExitCode.FAILED)
    _emit(REQUEST_RESTART, {"requested": True, "requested_at": at.isoformat(), "why": cause})
    return 0


REQUEST_START = "request-start"


def _request_start(config_path: Path, cause: str) -> int:
    """The server's Start command ([api] start_bot_command): write the start request file for
    the host's tickr-bot-start.path (runtime/restartrequest.py). Exit 0 when written, 1 with the
    one cause when refused (nothing written)."""
    cfg = config_module.load(config_path)
    at = datetime.now(UTC)
    try:
        restartrequest.write_request(restartrequest.start_request_path(cfg), at, cause)
    except restartrequest.RestartRequestRefused as exc:
        _emit(REQUEST_START, {"requested": False, "cause": exc.cause.value,
                              "detail": exc.detail})
        return int(ExitCode.FAILED)
    _emit(REQUEST_START, {"requested": True, "requested_at": at.isoformat(), "why": cause})
    return 0


# Replaced in tests: the broker factory of `require-flat`; it is only ever held through
# watchdog.ReadOnlyBroker (positions and open orders, nothing that sends).
FLAT_BROKER: Callable[[config_module.Config, Callable[[], None]], Broker] = _configured_broker


def _flat_read(cfg: config_module.Config) -> tuple[dict[str, object], int]:
    """One read-only broker read: the broker part of the `require-flat` record and its exit code."""

    def pending() -> None:
        _emit("token-pending", {"wait_seconds": cfg.connection.token_check_duration_seconds})

    try:
        broker = watchdog.ReadOnlyBroker(FLAT_BROKER(cfg, pending))
        positions = sorted(p.symbol for p in broker.positions())
        orders = sorted(o.symbol for o in broker.open_orders())
    except BrokerError as exc:  # typed causes: names only, no values
        return {"error": str(exc) or type(exc).__name__}, int(ExitCode.FAILED)
    except Exception as exc:  # noqa: BLE001 - any failed read refuses; the type is the cause
        return {"error": type(exc).__name__}, int(ExitCode.FAILED)
    return {"error": None, "positions": positions, "open_orders": orders}, 0


REQUIRE_FLAT = "require-flat"


def _require_flat(config_path: Path) -> int:
    """The server deploy's gate: exit 0 only when a fresh read-only broker read shows no
    position and no open order and the database has no open trade.
    Any failed read, any position, order or open trade: exit 1 with the one cause.

    Where keys are entered on the site and none is connected there is no account to read, and the
    API this deploy installs is what the first key is entered through: then the database must show
    no open trade and no live order."""
    cfg = config_module.load(config_path)
    cause: str | None = None
    if key_change.no_key(cfg):
        if watchdog.held(cfg.database):
            cause = ("no broker key is connected and the database shows an open trade or a live "
                     "order, or cannot be read")
        _emit(REQUIRE_FLAT, {"flat": cause is None, "cause": cause, "broker_read": False})
        return 0 if cause is None else int(ExitCode.FAILED)
    body, _ = _flat_read(cfg)
    if body["error"]:
        cause = f"broker read failed: {body['error']}"
    elif body["positions"] or body["open_orders"]:
        cause = f"not flat: positions {body['positions']}, open orders {body['open_orders']}"
    else:
        count = watchdog.open_trades(cfg.database)
        if count:
            cause = f"not flat: the database has {count} open trade(s)"
    _emit(REQUIRE_FLAT, {"flat": cause is None, "cause": cause, "broker_read": True})
    return 0 if cause is None else int(ExitCode.FAILED)


MIGRATE_DATABASE = "migrate-database"


def _migrate_database(config_path: Path) -> int:
    """Migrate the database to this code's schema, once, with the bot down (the server
    deploy). Readers (the API, `tickr status`, `tickr maintain`) read only the current schema,
    so without this the days an older release wrote stay unreadable until the bot's next start.
    The bot's own lock is held throughout, as the bot holds it around its Store.open: while a
    bot runs this refuses and changes nothing. No database: nothing is created. A file that is
    not a Tickr database (schema 0), a database of another environment or one newer than this
    code is refused untouched. Prints one JSON line: from, to and the cause of a refusal."""
    cfg = config_module.load(config_path)
    data = cfg.root / cfg.run.data_dir
    database = cfg.database
    target = len(MIGRATIONS)
    if not database.exists() or database.stat().st_size == 0:
        _emit(MIGRATE_DATABASE, {"from": None, "to": None, "cause": None,
                                 "detail": "no database yet: the bot creates it"})
        return 0
    cause: str | None = None
    current: int | None = None
    lock = SingleInstanceLock(data / LOCK_FILE)
    try:
        lock.acquire()
    except AlreadyRunning:
        _emit(MIGRATE_DATABASE, {"from": None, "to": None,
                                 "cause": "the bot is running (it holds its lock); nothing "
                                          "was changed"})
        return int(ExitCode.FAILED)
    try:
        reader = Store.open_readonly(database)
        try:
            found = reader.schema_version
            current = found
            if found == 0:
                cause = "schema v0: not a Tickr database"
            elif found > target:
                cause = f"schema v{found} is newer than this code (v{target})"
            else:
                reader.require_environment(cfg.environment_name)
        finally:
            reader.close()
        if cause is None and found < target:
            Store.open(database,
                       busy_timeout_seconds=cfg.run.database_busy_timeout_seconds).close()
    except EnvironmentMismatch as exc:
        cause = str(exc)
    except (sqlite3.Error, OSError, RuntimeError) as exc:
        cause = f"{type(exc).__name__}: {exc}"
    finally:
        lock.release()
    if cause is not None:
        _emit(MIGRATE_DATABASE, {"from": current, "to": None, "cause": cause})
        return int(ExitCode.FAILED)
    if current == target:
        detail = "already current"
    else:
        detail = (f"migrated; the v{current} copy is "
                  f"{database.stem}.pre-v{(current or 0) + 1}{database.suffix}")
    _emit(MIGRATE_DATABASE, {"from": current, "to": target, "cause": None, "detail": detail})
    return 0


PREVIOUS_CLOSES = "previous-closes"


def _previous_closes(config_path: Path) -> int:
    """Bring the lists' previous-closes file to the day it is due for (tickr.data.
    previous_closes); a refusal is journaled and alerted (the lists stay refused that day
    until a later run succeeds)."""
    from tickr.data import previous_closes  # the job's own import: no other command needs it

    cfg = config_module.load(config_path)
    calendar = SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)
    now = datetime.now(UTC)
    try:
        day = previous_closes.target_day(calendar, now, cfg.massive.calendar_lookback_days)
        previous_closes.update(cfg, calendar, day)
    except previous_closes.PreviousClosesRefused as exc:
        _emit(PREVIOUS_CLOSES, {"written": False, "cause": exc.cause, "detail": exc.detail})
        _alert(config_path, cfg.environment_name, AlertKind.PREFLIGHT_FAILED,
               f"previous closes not written ({exc.cause}: {exc.detail}); the Massive lists "
               "stay refused for that day until a later run succeeds (the next timer, or the "
               "previous-closes job run by hand, also inside the day)")
        return int(ExitCode.FAILED)
    _emit(PREVIOUS_CLOSES, {"written": True, "day": day.isoformat()})
    return int(ExitCode.READY)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tickr.runtime")
    parser.add_argument("--config", type=Path, default=Path("config/bot.toml"),
                        help="path to bot.toml")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("preflight", help="may the bot start today?")
    sub.add_parser("watchdog", help="read-only end-of-day checks, separate from the bot")
    sub.add_parser(REQUIRE_FLAT, help="exit 0 only when the broker and the database show flat")
    sub.add_parser(PREVIOUS_CLOSES,
                   help="bring the lists' previous-closes file to the next session (read only)")
    sub.add_parser(MIGRATE_DATABASE,
                   help="with the bot down: migrate the database to this code's schema")
    run = sub.add_parser("run-bot", help="preflight, then run the bot command after --")
    run.add_argument("bot_command", nargs=argparse.REMAINDER)
    alert = sub.add_parser("alert", help="show one alert")
    alert.add_argument("kind", choices=[k.value for k in AlertKind])
    alert.add_argument("text")
    sub.add_parser(LIVE_ACTIVITY_TEST,
                   help="start a test Live Activity on the iPhone, push [live_activity] "
                        "test_updates priority 5 updates, then end it")
    sub.add_parser(LIVE_ACTIVITY_CHANNEL_PROBE,
                   help="measure how often APNs takes broadcasts on one channel, at "
                        "[live_activity] probe_intervals_seconds and priorities 10 and 5")
    units = sub.add_parser("render-systemd", help="write systemd units for a Linux server")
    units.add_argument("--out", type=Path, required=True,
                       help="output folder: the units, the timers and ports.env")
    units.add_argument("--compose", type=Path, default=SERVER_COMPOSE,
                       help="absolute host path of the compose.yaml the units run (read here "
                            "for the bot's stop grace)")
    units.add_argument("--etc", type=Path, default=SERVER_ETC,
                       help="server folder of bot.toml (and of ports.env once installed)")
    units.add_argument("--env-file", type=Path, default=SERVER_ENV_FILE,
                       help="host path of the credentials file compose mounts (path only)")
    units.add_argument("--data", type=Path, default=SERVER_DATA,
                       help="host data folder compose mounts as the containers' data folder")
    units.add_argument("--user", default=SERVER_USER, help="service account of the units")
    units.add_argument("--image", required=True,
                       help="image reference every compose service runs (TICKR_IMAGE in "
                            "limits.env): the release image <registry>/tickr-bot:<commit>")
    units.add_argument("--timezone", default=None,
                       help="IANA zone of the [runtime] times (default: [session] timezone)")
    request = sub.add_parser(REQUEST_RESTART,
                             help="server: ask the host to restart the bot container once")
    request.add_argument("--cause", required=True, help="one word, logged by the host unit")
    start = sub.add_parser(REQUEST_START,
                           help="server: ask the host to start a stopped bot container "
                                "(a running one is never touched)")
    start.add_argument("--cause", required=True, help="one word, logged by the host unit")
    args = parser.parse_args(argv)
    try:
        if args.command == "preflight":
            return int(_preflight(args.config, AlertKind.PREFLIGHT_FAILED,
                                  PreflightJob.PREFLIGHT).exit_code)
        if args.command == "run-bot":
            return _run_bot(args.config, args.bot_command)
        if args.command == "watchdog":
            return _watchdog(args.config)
        if args.command == REQUIRE_FLAT:
            return _require_flat(args.config)
        if args.command == PREVIOUS_CLOSES:
            return _previous_closes(args.config)
        if args.command == MIGRATE_DATABASE:
            return _migrate_database(args.config)
        if args.command == "alert":
            # 0 only when it reached the owner: a test alert nobody received is a failure.
            shown = _alert(args.config, None, AlertKind(args.kind), args.text)
            return int(ExitCode.READY) if shown else int(ExitCode.FAILED)
        if args.command == LIVE_ACTIVITY_TEST:
            return _live_activity_test(args.config)
        if args.command == LIVE_ACTIVITY_CHANNEL_PROBE:
            return _live_activity_channel_probe(args.config)
        if args.command == "render-systemd":
            return _render_systemd(args)
        if args.command == REQUEST_RESTART:
            return _request_restart(args.config, args.cause)
        if args.command == REQUEST_START:
            return _request_start(args.config, args.cause)
    except config_module.ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        if args.command == "watchdog":
            text = (f"watchdog not running: config invalid ({exc}); fix the config, then "
                    "restart the watchdog job")

            def again() -> None:
                _alert(args.config, None, AlertKind.WATCHDOG_CANNOT_CHECK, text)

            again()
            # A watchdog that ends may be started again: wait instead, so a config
            # that stays invalid alerts once a day, not on every start.
            WATCHDOG_HOLD(again)
        return int(ExitCode.CONFIG_INVALID)
    return int(ExitCode.CONFIG_INVALID)  # pragma: no cover


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
