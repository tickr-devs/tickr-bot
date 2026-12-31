"""Watchdog (spec 11): a separate job that outlives a crashed bot.

The protective stop is a DAY order. If the bot dies and is (deliberately) not restarted, nothing
flattens at the flatten time and the position goes overnight without a broker-side stop; the
bot's own day-end check dies with the bot. The watchdog is its own process: it never takes the
bot's single-instance lock, opens the bot's database read-only (SQLite `mode=ro`), journals to
its own file, and sees the broker only through `ReadOnlyBroker`, which has the two reads and
nothing else, so it cannot send a trading request.

On an open market day (half days too: a position after the flatten time is wrong on any day):
- `[runtime] watchdog_after_flatten_seconds` after the flatten time and again
  `watchdog_before_close_seconds` before the regular close, it reads positions and open orders.
  Any position or any open order (ours or not) alerts `watchdog-not-flat`; a failed read alerts
  `watchdog-cannot-check`. Checks whose time passed before the job started collapse into one
  check at once. With broker keys entered on the site (docs/broker-keys.md) an account that looks
  flat is no answer while the bot last ran with another key: `watchdog-cannot-check` too.
- every `watchdog_bot_check_seconds` in the regular session until its last check: unless the
  bot looks alive, while the database shows an open trade, it alerts `bot-down-with-open-trade`.
  Alive means BOTH a live pid in the bot's lock file AND a status file (`[api] status_file`,
  written on every loop pass) whose `written_at` is at most `watchdog_status_stale_seconds`
  old. A pid alone is not proof: after a crash or a reboot it may belong to another process
  (or user), and a hung bot keeps its pid. A missing, unreadable or future-dated status file
  means not running.
- from `watchdog_restart_before_flatten_seconds` before the flatten time (15:40 ET on a normal
  day; config refuses a time inside the entry window), a bot that is not running while the
  database shows an open trade is started ONCE a day: the watchdog runs
  `watchdog_restart_command` (a restart request that recreates the bot container: the
  same preflight and supervised bot as the scheduled start, never a second instance; a bot
  that is alive but judged down is stopped and started again, docs/deploy-server.md). The bot
  then recovers, reconciles, and its own `flatten_due` closes the trade; the watchdog still
  sends nothing.
  The attempt is recorded in `<data_dir>/<watchdog_restart_file>` (the New York date) BEFORE
  the command runs, so a day never gets a second one, also across a watchdog restart. Alerts
  `watchdog-restarted-bot`. Refused, with `watchdog-restart-refused`, while the operator's stop
  marker exists (the watchdog never overrides an operator stop; a stop with an open trade is
  for the owner to look at), when the record is unreadable or cannot be written, or when the
  clock's New York date is not the calendar day. After a restart, a broker check that is not
  flat, or that finds the bot still down with an open trade, alerts `watchdog-restart-failed`
  instead of `watchdog-not-flat`.
- earlier, at any bot check in the regular session: a bot that is not running while the
  database shows an open trade with a rest time (`trades.entry_rest_until`) whose entry may
  still work at the broker is started at once, also once a day, recorded in its own
  `<data_dir>/<watchdog_entry_restart_file>` (so the flatten restart above stays available):
  the broker order is a DAY limit, so it could fill with no stop until the bot starts; the
  started bot cancels every working entry at startup and protects any fill. Same refusals
  (operator stop marker, unreadable record, wrong day) and alerts. That run takes no new entry:
  at startup the bot reads this record and, when it is today's, sets the `watchdog-started`
  fence, which clears once the broker shows no working entry and every position protected
  (`Engine._settle_fences`). After an early restart, a later not-flat check alerts
  `watchdog-not-flat` (the "after a restart" rule above reads the flatten restart record only).
At every hour, every day (the `Sentinel`, every `watchdog_bot_check_seconds`; the job runs
continuously: its timer starts it at `watchdog_start_local`):
- the bot stopped without a clean stop: not running (as above) while its last status is not
  `stopped` (a crash, a kill, a reboot or a hang leaves `starting`/`running`, or `stopping` older
  than `bot_exit_timeout_seconds`) alerts `bot-down` once per such status, when two checks in a
  row see it. A clean stop (a deploy, the operator, a SIGTERM) writes `stopped` and
  stays quiet; a data folder where the bot never wrote a status stays quiet; an unreadable
  status file alerts. A live bot process whose status is `starting` or older than the process
  is starting, quiet for `watchdog_start_grace_seconds` after it took its lock, then hung.
- free space on the data disk below `[runtime] disk_warn_free_mb` alerts `disk-low` once, and
  once more below `min_free_disk_mb` (where preflight refuses to start the bot); back above the
  warning level re-arms it.
- once a day with a session, from `[runtime] operator_hold_reminder_local` (New York time), while
  the operator's stop marker, their entry-stop fence or the bot's stops-refused fence set before
  that time is in force: one `operator-hold` reminder. It only reads them; none is ever cleared
  here.
- another broker key was handed over: it ends to be started again with that one
  (`Sentinel.broker_key`).
- every alert the API raises (`RELAYED_KINDS`: a device signed in or out, sign-ins refused by
  tickr-auth's authority, an address blocked after failed sign-ins, a command that raises risk, a
  credential the API must not hold) is relayed to Telegram and push: the API holds no credential
  variable, so it writes them only to the alerts feed, which a device signed in with a stolen
  key could read too. Each check reads the feed's new lines (from the offset kept in the state
  file; a first run starts at the end, a shorter file from its start) and alerts every such line
  again under its own kind (blocked addresses together, below), its text marked `RELAYED` so the
  copy the watchdog's own alert adds to the feed is never relayed.
  A line that names the sign-in it is about (`device`: the family of one that just signed in)
  is pushed to every app but the tokens that sign-in registered, which needs no notification
  of what it did itself; a later sign-in under the same name is still pushed to. Addresses
  blocked after failed token checks (internet scanners) wait for one summary a day, at
  `[runtime] blocked_addresses_summary_local` (New York time), read from the feed's lines since
  the last one. Those blocked after failed pairing or sign-in codes go out at once, one alert per
  check that counts them; a full table ("every new address refused") is its own alert, at once.
Every broker check, every "bot down" finding and every alert is one JSON line on stdout (the
job log) and in `<data_dir>/<watchdog_journal_file>`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Protocol

from tickr.api import authlimit, contract
from tickr.broker.base import Broker, BrokerError
from tickr.calendar import NEW_YORK, CalendarCause, CalendarRefused, MarketDay, SessionCalendar
from tickr.config import Config, environment_moved
from tickr.engine.core import (
    HANDED_WATCH_ENDED,
    WINDOW_HANDED_OVER,
    Fence,
    Leg,
    SendState,
    TradeState,
    live_orders_in,
)
from tickr.lock import recorded_holder
from tickr.risk.timers import TradingWindow, WindowKind, trading_windows, window_at
from tickr.runtime import jobtimes, key_change, stopmarker
from tickr.runtime.alerts import Alerter, AlertKind, AlertOutcome, feed_path
from tickr.store import Store
from tickr.types import OrderDetail, OrderState, Position

START = "watchdog-start"
CHECK = "watchdog-check"
BOT_DOWN = "watchdog-bot-down"
ALERT = "alert"
RESTART = "watchdog-restart"
UID_PLACEHOLDER = "{uid}"
JOURNAL_FAILED = "watchdog-journal-failed"
CHANNEL_REFUSED = "watchdog-alert-channel-refused"
DISK = "watchdog-disk"
STATE_FAILED = "watchdog-state-failed"
HOLD_UNREADABLE = "watchdog-hold-unreadable"  # the fences that hold entries could not be read
HOLD_REMINDED = "hold_reminded"  # state-file field: the New York day last reminded of a hold
UNCLEAN_END = "watchdog-unclean-end"  # the previous run ended without a stop signal
STOPPED = "watchdog-stopped"  # this run ended on a stop signal
KEY_ENDED_FOR = "key_ended_for"  # state-file field: environment and key a run ended for
KEY_NOT_LOADED = "key_not_loaded"  # state-file field: the same of a key alerted as not loaded
KEY_MOVED = "watchdog-key-moved"  # this run ended to be started again with another broker key
ENVIRONMENT_MOVED = "watchdog-environment-moved"  # likewise, in the environment the bot moved to
RUN_MARKER_FAILED = "watchdog-run-marker-failed"
LOGGED_AT = "logged_at"  # journal field: when the line was written (UTC)
UNCLEAN_END_FIELD = "unclean_end"  # state-file field: the New York day last alerted
BYTES_PER_MB = 1024 * 1024  # unit factor
# Calendar answers that mean "no session today" (exit without an alert, like preflight).
CLOSED_CAUSES = frozenset({CalendarCause.WEEKEND, CalendarCause.HOLIDAY})


# Runs a command with a timeout in seconds and returns its exit code; replaced in tests.
Runner = Callable[[Sequence[str], float], int]
# Free bytes on the volume holding a folder; replaced in tests.
DiskFree = Callable[[Path], int]


def disk_free(path: Path) -> int:
    return shutil.disk_usage(path).free


def ny_day(now: datetime) -> date:
    return now.astimezone(NEW_YORK).date()


def next_ny_midnight(now: datetime) -> datetime:
    """The start of the next New York date after `now`, in UTC: a day's run ends there."""
    day = now.astimezone(NEW_YORK).date() + timedelta(days=1)
    return datetime.combine(day, time(), NEW_YORK).astimezone(UTC)


def run_command(command: Sequence[str], timeout: float) -> int:
    """Run the restart command; its output is discarded, only the exit code counts."""
    return subprocess.run(list(command), check=False, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          timeout=timeout).returncode


def restart_command(config: Config) -> list[str]:
    return [part.replace(UID_PLACEHOLDER, str(os.getuid()))
            for part in config.runtime.watchdog_restart_command]


def restart_file(config: Config) -> Path:
    return config.root / config.run.data_dir / config.runtime.watchdog_restart_file


def entry_restart_file(config: Config) -> Path:
    return config.root / config.run.data_dir / config.runtime.watchdog_entry_restart_file


def extended_restart_file(config: Config) -> Path:
    return config.root / config.run.data_dir / config.runtime.watchdog_extended_restart_file


def restarted_on(path: Path) -> date | None:
    """New York date of the last recorded restart, None when there never was one. An
    unreadable record raises (OSError, ValueError, KeyError, TypeError): never guessed."""
    try:
        text = path.read_text("utf-8")
    except FileNotFoundError:
        return None
    return date.fromisoformat(json.loads(text)["ny_date"])


class Reads(Protocol):
    def positions(self) -> list[Position]: ...

    def open_orders(self) -> list[OrderDetail]: ...


class ReadOnlyBroker:
    """The watchdog's only view of the broker: positions and open orders, nothing that sends."""

    __slots__ = ("_broker",)

    def __init__(self, broker: Broker) -> None:
        self._broker = broker

    def positions(self) -> list[Position]:
        return self._broker.positions()

    def open_orders(self) -> list[OrderDetail]:
        return self._broker.open_orders()


def market_day(config: Config, now: datetime) -> MarketDay:
    """Today's sessions, or CalendarRefused (WEEKEND/HOLIDAY mean no session)."""
    return SessionCalendar.load((config.root / config.session.calendar_file).parent).day_at(now)


def check_times(config: Config, day: MarketDay) -> tuple[datetime, datetime]:
    """The two broker checks of `day` (UTC): after the flatten time of the day's last enabled
    window (the post-market as shipped), and before its close."""
    last = trading_windows(day, config.session)[-1]
    assert last.flatten is not None  # the day's last window always flattens
    flatten, close = last.flatten.astimezone(UTC), last.closes.astimezone(UTC)
    first = flatten + timedelta(seconds=config.runtime.watchdog_after_flatten_seconds)
    last_check = close - timedelta(seconds=config.runtime.watchdog_before_close_seconds)
    if not flatten < first < last_check < close:
        raise CalendarRefused(CalendarCause.INVALID_OFFSET,
                              f"watchdog checks {first.isoformat()}, {last_check.isoformat()} "
                              f"not between flatten {flatten.isoformat()} and the close")
    return first, last_check


def open_trades(database: Path) -> int:
    """Open trades in the bot's database, read-only; 0 when it was never created."""
    if not database.exists():
        return 0
    store = Store.open_readonly(database)
    try:
        rows = store.query("SELECT COUNT(*) AS n FROM trades WHERE state != ?",
                           (TradeState.CLOSED.value,))
    finally:
        store.close()
    return int(rows[0]["n"])


def held(database: Path) -> bool:
    """Whether the bot's database shows an open trade or a live order, read-only. One that cannot
    be read counts as held: unknown is never "nothing"."""
    try:
        if open_trades(database):
            return True
        if not database.exists():
            return False
        store = Store.open_readonly(database)
        try:
            return bool(live_orders_in(store))
        finally:
            store.close()
    except sqlite3.Error:
        return True


def entry_holds(database: Path) -> dict[Fence, datetime]:
    """The fences that hold entries until the operator allows them again, each with when it was
    set, read-only; empty when none is set or the database was never created."""
    if not database.exists():
        return {}
    store = Store.open_readonly(database)
    try:
        rows = store.query("SELECT name, set_at_epoch FROM fences WHERE name IN (?, ?)",
                           (Fence.ENTRY_STOP.value, Fence.STOPS_REFUSED.value))
    finally:
        store.close()
    return {Fence(row["name"]): datetime.fromtimestamp(row["set_at_epoch"], UTC) for row in rows}


def open_trade_windows(database: Path) -> list[tuple[WindowKind, bool]]:
    """Each open trade's window, and whether it is a regular trade handed over from an
    extended window whose bot-watched stop has not ended (no verified broker stop yet); read
    only; empty when the database was never created."""
    if not database.exists():
        return []
    store = Store.open_readonly(database)
    try:
        found = []
        for row in store.query("SELECT trade_id, trading_window FROM trades WHERE state != ?",
                               (TradeState.CLOSED.value,)):
            handed = store.journal(WINDOW_HANDED_OVER, row["trade_id"])
            ended = store.journal(HANDED_WATCH_ENDED, row["trade_id"])
            watched = bool(handed and handed[-1].body.get("from") != WindowKind.REGULAR
                           and not (ended and ended[-1].seq > handed[-1].seq))
            found.append((WindowKind(row["trading_window"]), watched))
    finally:
        store.close()
    return found


def without_broker_stop(trades: list[tuple[WindowKind, bool]], now: WindowKind) -> int:
    """Open trades Webull holds no working stop for in window `now`: a pre- or post-market
    trade, a regular trade outside the regular session (its DAY stop has ended or not yet
    begun), and a handed-over regular trade still bot-watched."""
    return sum(1 for window, watched in trades
               if window is not WindowKind.REGULAR or now is not WindowKind.REGULAR or watched)


# An entry that may still work at the broker: sent (or maybe sent) and not shown ended.
_WORKING = tuple(s.value for s in OrderState if not s.terminal)
_SENT = tuple(s.value for s in (SendState.ATTEMPTED, SendState.ACKNOWLEDGED,
                                SendState.UNKNOWN))


def resting_entries(database: Path) -> int:
    """Open trades with a rest time (`trades.entry_rest_until`) whose entry may still work at
    the broker, read-only; 0 when the database was never created."""
    if not database.exists():
        return 0
    store = Store.open_readonly(database)
    try:
        rows = store.query(
            "SELECT COUNT(*) AS n FROM trades t WHERE t.state != ? "
            "AND t.entry_rest_until IS NOT NULL AND EXISTS (SELECT 1 FROM orders o "
            "WHERE o.trade_id = t.trade_id AND o.leg = ? "
            f"AND o.send_state IN ({', '.join('?' * len(_SENT))}) "
            f"AND (o.broker_state IS NULL OR o.broker_state IN "
            f"({', '.join('?' * len(_WORKING))})))",
            (TradeState.CLOSED.value, Leg.ENTRY.value, *_SENT, *_WORKING))
    finally:
        store.close()
    return int(rows[0]["n"])


def not_running(config: Config, lock_path: Path, status_path: Path,
                now: datetime) -> str | None:
    """Why the bot does not count as running, or None when it does."""
    if recorded_holder(lock_path) is None:
        return "no live pid in its lock file"
    try:
        status = contract.read_status(status_path)
    except FileNotFoundError:
        return "no status file"
    except (contract.ContractError, OSError):
        return "status file unreadable"
    age = contract.seconds_between(status.written_at, now)
    stale = config.runtime.watchdog_status_stale_seconds
    # `now` is read before the file, so a write landing in between looks slightly ahead:
    # allow [risk] max_clock_skew_seconds of lead before calling it "future".
    if age < -config.risk.max_clock_skew_seconds:
        return "status file dated in the future"
    if age > stale:
        return f"status file older than {stale} s"
    return None


class Journal:
    """JSON lines to stdout and to the watchdog's own file (never the bot's database). Two
    threads write it (the watchdog's loop and the Live Activity publisher), so each line is
    written whole under one lock: lines never interleave on stdout or in the file. Every line
    carries `logged_at` (UTC, ISO 8601), also the records whose body has no time of its own
    (a start, a day without a session, a stop, the Live Activity publisher's), so a day's rows
    can be counted from the file alone."""

    def __init__(self, path: Path, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
                 ) -> None:
        self.path = path
        self._clock = clock
        self._lock = threading.Lock()

    def write(self, record: str, body: dict[str, Any]) -> None:
        line = json.dumps({"record": record, **body, LOGGED_AT: self._clock().isoformat()},
                          sort_keys=True, default=str)
        with self._lock:
            print(line, flush=True)
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
            except OSError as exc:
                print(json.dumps({"record": JOURNAL_FAILED, "error": type(exc).__name__}),
                      flush=True)


RELAY_OFFSET = "relay_offset"  # state-file key: bytes of the alerts feed already relayed
# State-file key: {"day": the New York day last summed up, "offset": bytes of the feed summed up}.
BLOCKED_SUMMARY = "blocked_summary"
RELAYED = "RELAYED from the API:"  # marks the watchdog's copy, so it is never relayed again


# The API's alerts the watchdog relays from the feed (the API holds no Telegram credential).
RELAYED_KINDS = (AlertKind.DEVICE_SESSION, AlertKind.ACCOUNT_RECOVERY, AlertKind.AUTH_AUTHORITY,
                 AlertKind.REMOTE_AUTH_BLOCKED, AlertKind.RISK_COMMAND_USED,
                 AlertKind.API_CREDENTIALS_UNEXPECTED)


# A block's text as the API writes it (server.py, `auth_blocked`), for the token budget only.
BLOCKED_ADDRESS = re.compile(
    rf"address (\S+) refused .* {authlimit.failed_checks(authlimit.TOKEN_ROUTE_KIND)}"
    r"(?: \(at .*\))?$")


def _relayed_text(raw: bytes, kind: AlertKind = AlertKind.DEVICE_SESSION,
                  ) -> tuple[str, str | None] | None:
    """The text the watchdog relays for a feed line of the API's `kind` (never its own copy),
    with the sign-in it is about (its `device`, a `Session.family`; None without one); None for
    any other line, or one that is not JSON."""
    try:
        line = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(line, dict):
        return None
    title, text, at = line.get("title"), line.get("text"), line.get("at")
    if not isinstance(title, str) or not isinstance(text, str):
        return None
    if not title.endswith(f" {kind.value}") or text.startswith(RELAYED):
        return None
    device = line.get("device")
    # The API's time keeps two same-text sign-ins apart (the alerter drops a repeat of a text).
    return (f"{text} (at {at})" if isinstance(at, str) else text,
            device if isinstance(device, str) else None)


def _token_block(raw: bytes) -> str | None:
    """The text of a feed line saying an address used up the token budget; None for any other
    line, so a wording this does not know is relayed at once instead of waiting."""
    relayed = _relayed_text(raw, AlertKind.REMOTE_AUTH_BLOCKED)
    if relayed is None or BLOCKED_ADDRESS.match(relayed[0]) is None:
        return None
    return relayed[0]


def mark_running(path: Path, now: datetime, journal: Journal, sentinel: Sentinel) -> None:
    """Write the run marker. A marker already there means the previous run ended without a stop
    signal (a crash, an out-of-memory kill): nothing watched between its end and this start, so
    that is journaled at every such start and alerted once a New York day (a crash loop is one
    alert, every start is in the journal). A marker that cannot be written is journaled and
    alerted once a day too, since the next unclean end would then go unnoticed."""
    try:
        previous: str | None = path.read_text("utf-8")
    except FileNotFoundError:
        previous = None
    except OSError as exc:
        previous = f"unreadable ({_cause(exc)})"
    if previous is not None:
        started = _marker_start(previous)
        journal.write(UNCLEAN_END, {"previous_start": started, "at": now.isoformat()})
        sentinel.alert_once(UNCLEAN_END_FIELD, ny_day(now).isoformat(),
                            AlertKind.WATCHDOG_CANNOT_CHECK,
                            f"{_ny(now)}: the watchdog ended without a clean stop (that run "
                            f"started {started}) and was started again; nothing checked the "
                            "bot, the broker or the disk in between. Read watchdog.jsonl and "
                            "the watchdog container's log for the cause")
    try:
        contract.write_atomic(path, json.dumps({"started": now.isoformat()}))
    except OSError as exc:
        journal.write(RUN_MARKER_FAILED, {"cause": _cause(exc)})
        sentinel.alert_once(RUN_MARKER_FAILED, ny_day(now).isoformat(),
                            AlertKind.WATCHDOG_CANNOT_CHECK,
                            f"{_ny(now)}: the watchdog cannot write its run marker "
                            f"({_cause(exc)}), so an unclean end of this run will not be "
                            "alerted. Check the data disk")


def _marker_start(text: str) -> str:
    """The start time a run marker records, or why it has none."""
    try:
        started = json.loads(text).get("started")
    except (ValueError, AttributeError):
        return "unknown: unreadable marker"
    return started if isinstance(started, str) else "unknown: no start time"


def _ny(instant: datetime) -> str:
    return instant.astimezone(NEW_YORK).strftime("%H:%M:%S ET")


def _since(at: datetime | None) -> str:
    """" since Tue Dec 22 15:10 ET", or nothing when the time is unknown."""
    return "" if at is None else at.astimezone(NEW_YORK).strftime(" since %a %b %d %H:%M ET")


def _cause(exc: Exception) -> str:
    # Adapter errors carry names and causes only; anything else is reported by type alone.
    return f"{type(exc).__name__}: {exc}" if isinstance(exc, BrokerError) else type(exc).__name__


class Moved(Exception):
    """A start now would load another broker key or another environment than this process has:
    end, so the next start loads it. `kind`: the journal record that says which."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


class Sentinel:
    """The checks that run at every hour, also on days without a session: did the bot stop
    without a clean stop (or hang), is the data disk running low. Each finding alerts once
    while it lasts. What was alerted is kept in `<data_dir>/<watchdog_state_file>`, so a
    relaunched watchdog does not alert the same finding again, except once when it was stopped
    between an alert and its record (for the relayed feed, the lines of that one check). When
    that file cannot be written the finding is still alerted and the process keeps running, so a
    relaunch could repeat it then too."""

    def __init__(self, config: Config, *, alerter: Alerter, journal: Journal,
                 lock_path: Path, status_path: Path, data_dir: Path,
                 free: DiskFree = disk_free) -> None:
        self.config = config
        self._alerter = alerter
        self.journal = journal
        self._lock_path = lock_path
        self._status_path = status_path
        self._data_dir = data_dir
        self._free = free
        self._state_path = data_dir / config.runtime.watchdog_state_file
        self._state = self._load_state()
        self._candidate: str | None = None  # a bot finding seen once, alerted if seen again
        self._hold_checked: str | None = None  # the New York day whose hold check is done
        self.alerted = False

    # --- the alert state that survives a relaunch -----------------------------------------

    def _load_state(self) -> dict[str, Any]:
        try:
            state = json.loads(self._state_path.read_text("utf-8"))
            if not isinstance(state, dict):
                raise ValueError("not an object")
            return state
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            # Unknown: start empty (a finding may alert once more), and say so.
            self.journal.write(STATE_FAILED, {"read": type(exc).__name__})
            return {}

    def _remember(self, key: str, value: Any) -> bool:
        """False when the value could not be written, so a relaunch would not know it."""
        if self._state.get(key) == value:
            return True
        self._state[key] = value
        try:
            contract.write_atomic(self._state_path, json.dumps(self._state, sort_keys=True))
        except OSError as exc:
            self.journal.write(STATE_FAILED, {"write": type(exc).__name__})
            return False
        return True

    def alert(self, kind: AlertKind, text: str, origin: str | None = None) -> None:
        self.alerted = True
        self.journal.write(ALERT, self._alerter.alert(kind, text, origin).journal_body())

    def alert_once(self, field: str, key: str, kind: AlertKind, text: str) -> None:
        """Alert unless this finding (`key`) was already alerted, by this process or by an
        earlier one. Recorded only after it was handed to the channels: a watchdog that ends in
        between alerts it once more instead of never."""
        if self._state.get(field) == key:
            return
        self.alert(kind, text)
        self._remember(field, key)

    def completed(self, flush: bool = False) -> list[AlertOutcome]:
        """Finished background sends (Telegram); with `flush`, after waiting for them."""
        return self._alerter.flush() if flush else self._alerter.completed()

    def check(self, now: datetime) -> None:
        self.bot(now)
        self.disk(now)
        self.operator_hold(now)
        self.relay()
        self.blocked_summary(now)
        self.broker_key(now)
        if environment_moved(self.config):
            raise Moved(ENVIRONMENT_MOVED)

    def broker_key(self, now: datetime) -> None:
        """End (`Moved`) when a start would load another broker key, but follow the bot: while
        its database shows an open trade or a live order it stays on its key, whose account they
        are on. A key taken out stays in no process, whatever is held. It ends once for a key: a
        start that did not load it would not the next time either, so that one alerts and goes on
        with every check that needs no key. The same when the state file cannot keep that it
        ended."""
        if not key_change.key_moved(self.config):
            self._remember(KEY_ENDED_FOR, None)
            return
        handed = key_change.handed_generation(self.config)
        if handed is None or (handed and held(self.config.database)):
            return
        key = f"{self.config.environment_name} {handed}"  # each environment counts its own keys
        if self._state.get(KEY_ENDED_FOR) != key and self._remember(KEY_ENDED_FOR, key):
            raise Moved(KEY_MOVED)
        self.alert_once(KEY_NOT_LOADED, key, AlertKind.WATCHDOG_CANNOT_CHECK,
                        f"{_ny(now)}: the broker key changed, but the watchdog does not run with "
                        "the new one and a restart does not help, so it cannot check positions "
                        "and orders. Its other checks go on. Read watchdog.jsonl and check the "
                        "watchdog container's TICKR_KEY_FILES")

    # --- the API's relayed alerts (RELAYED_KINDS), to Telegram ------------------------------

    def relay(self) -> None:
        """Alert again, under its own kind, each line of a `RELAYED_KINDS` kind the API added to
        the alerts feed since the last check. Addresses blocked by the token budget wait for
        `blocked_summary`. The lines of other single blocked addresses go out as one alert, the
        first one's text and a count of the rest (the feed and api.log hold them all); a full
        table's line is always its own. A feed that cannot be read is journaled
        and tried at the next check."""
        path = feed_path(self.config.root, self.config.run.data_dir, self.config.alerts)
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return
        except OSError as exc:
            self.journal.write(STATE_FAILED, {"feed": type(exc).__name__})
            return
        offset = self._state.get(RELAY_OFFSET)
        if not isinstance(offset, int) or isinstance(offset, bool):
            self._remember(RELAY_OFFSET, size)  # a first run relays nothing from before it
            self._remember(BLOCKED_SUMMARY, {"day": None, "offset": size})
            return
        summed = self._summed()
        if summed is None:  # a state file from before the summary, or a malformed entry
            if BLOCKED_SUMMARY in self._state:
                self.journal.write(STATE_FAILED, {"read": BLOCKED_SUMMARY})
            summed = (None, offset)
            self._remember(BLOCKED_SUMMARY, {"day": None, "offset": offset})
        if size < offset:
            offset = 0  # the feed was replaced: read it from its start
            self._remember(BLOCKED_SUMMARY, {"day": summed[0], "offset": 0})
        if size == offset:
            return
        try:
            with path.open("rb") as handle:
                handle.seek(offset)
                chunk = handle.read(size - offset)
        except OSError as exc:
            self.journal.write(STATE_FAILED, {"feed": type(exc).__name__})
            return
        complete = chunk.rfind(b"\n") + 1  # a line still being written waits for the next check
        blocked: list[str] = []
        for raw in chunk[:complete].splitlines():
            if _token_block(raw) is not None:
                continue
            for kind in RELAYED_KINDS:
                relayed = _relayed_text(raw, kind)
                if relayed is None:
                    continue
                if (kind is AlertKind.REMOTE_AUTH_BLOCKED
                        and not relayed[0].startswith(authlimit.TABLE_FULL)):
                    blocked.append(relayed[0])
                    continue
                # A device-session line's sign-in gets no push of it (it did that itself);
                # a line of another kind names no device, so every app is pushed.
                self.alert(kind, f"{RELAYED} {relayed[0]}", relayed[1])
        if blocked:
            more = f"; {len(blocked) - 1} more since the last check" if len(blocked) > 1 else ""
            self.alert(AlertKind.REMOTE_AUTH_BLOCKED, f"{RELAYED} {blocked[0]}{more}")
        self._remember(RELAY_OFFSET, offset + complete)  # after its alerts, as in `alert_once`

    def _summed(self) -> tuple[str | None, int] | None:
        """The day last summed up and the feed's bytes summed up; None when the state has no
        entry or a malformed one."""
        entry = self._state.get(BLOCKED_SUMMARY)
        if not isinstance(entry, dict):
            return None
        day, offset = entry.get("day"), entry.get("offset")
        if not (day is None or isinstance(day, str)) or type(offset) is not int or offset < 0:
            return None
        return day, offset

    def blocked_summary(self, now: datetime) -> None:
        """The day's one alert of the addresses blocked after failed token checks since the last
        summary, at any check after its time; a day without any sends nothing. It reads what
        `relay` already passed, so a line is never both missed and unsaid. A feed that cannot be
        read is journaled and tried at the next check."""
        summed, end = self._summed(), self._state.get(RELAY_OFFSET)
        if summed is None or type(end) is not int:
            return  # no feed yet, or `relay` has not set this right (it does once it can read)
        last_day, start = summed
        local = now.astimezone(NEW_YORK)
        day = local.date().isoformat()
        at = jobtimes.blocked_summary(self.config.runtime)
        if (local.hour, local.minute) < (at.hour, at.minute) or last_day == day:
            return
        if end <= start:  # nothing new, so nothing to read
            self._remember(BLOCKED_SUMMARY, {"day": day, "offset": end})
            return
        path = feed_path(self.config.root, self.config.run.data_dir, self.config.alerts)
        try:
            with path.open("rb") as handle:
                handle.seek(start)
                chunk = handle.read(end - start)
        except FileNotFoundError:  # no feed, nothing to sum up, as in `relay`
            self._remember(BLOCKED_SUMMARY, {"day": day, "offset": start})
            return
        except OSError as exc:
            self.journal.write(STATE_FAILED, {"feed": type(exc).__name__})
            return
        blocks = [text for raw in chunk.splitlines() if (text := _token_block(raw)) is not None]
        if blocks:
            addresses = {match[1] for text in blocks if (match := BLOCKED_ADDRESS.match(text))}
            self.alert(AlertKind.REMOTE_AUTH_BLOCKED,
                       f"{RELAYED} once-a-day summary: blocks after failed token checks "
                       f"{len(blocks)}, addresses {len(addresses)}. First: {blocks[0]}. Nothing to "
                       "do: each was refused. All are in data/alerts.jsonl")
        self._remember(BLOCKED_SUMMARY, {"day": day, "offset": end})  # after it, as `alert_once`

    # --- the bot ---------------------------------------------------------------------------

    def _started_at(self) -> datetime | None:
        """When the live bot process took its lock (it writes its pid then), or None."""
        if recorded_holder(self._lock_path) is None:
            return None
        try:
            return datetime.fromtimestamp(self._lock_path.stat().st_mtime, UTC)
        except OSError:
            return None

    def _finding(self, now: datetime) -> tuple[str, str] | None:
        """(key, alert text) when the bot is down or hung, None when it runs, starts or
        stopped cleanly."""
        why = not_running(self.config, self._lock_path, self._status_path, now)
        if why is None:
            return None
        runtime = self.config.runtime
        try:
            status = contract.read_status(self._status_path)
        except FileNotFoundError:
            return None  # the bot never ran on this data folder: nothing stopped
        except (contract.ContractError, OSError) as exc:
            status, last = None, "an unreadable status file"
            key = f"unreadable {type(exc).__name__}"
        else:
            if status.bot_state is contract.BotState.STOPPED:
                return None  # a clean stop (deploy, operator, SIGTERM): nothing to say
            if (status.bot_state is contract.BotState.STOPPING
                    and contract.seconds_between(status.written_at, now)
                    <= runtime.bot_exit_timeout_seconds):
                return None  # still stopping: the supervisor alerts bot-did-not-stop
            key = status.written_at.isoformat()
            last = f"its last status ({status.bot_state.value}) at {_ny(status.written_at)}"
        started = self._started_at()
        if started is not None:
            # A live bot process: starting while its status is "starting" or older than the
            # process; quiet for the start grace, then hung. Never "start the bot job": a
            # kickstart does nothing while it holds the job.
            starting = status is not None and (
                status.bot_state is contract.BotState.STARTING or status.written_at < started)
            age = contract.seconds_between(started, now)
            if starting and age <= runtime.watchdog_start_grace_seconds:
                return None
            what = (f"still starting {age:.0f} s after it started" if starting
                    else f"not answering ({why})")
            return (f"hung {started.isoformat()} {key}",
                    f"the bot process is alive but {what}: {last}. It is hung: nothing trades "
                    "and nothing watches the stops. Read bot.log, then stop the bot job "
                    "(`docker compose stop bot`) and start it again when it is safe")
        return (key, f"the bot is not running ({why}) and did not stop cleanly: {last}. "
                     "Nothing trades and nothing watches the stops until it runs again. Read "
                     "bot.log for the cause, then start the bot job when it is safe")

    def bot(self, now: datetime) -> None:
        """A finding alerts when two checks in a row see it (one stale status right after the
        Mac wakes is not a crash), once per finding."""
        found = self._finding(now)
        if found is None:
            self._candidate = None
            self._remember("bot_down", None)
            return
        key, text = found
        if self._candidate != key:
            self._candidate = key
            return
        if self._state.get("bot_down") == key:
            return
        self.journal.write(BOT_DOWN, {"at": now.isoformat(), "finding": key})
        self.alert_once("bot_down", key, AlertKind.BOT_DOWN, text)

    # --- what holds trading until the operator ends it -------------------------------------

    def operator_hold(self, now: datetime) -> None:
        """The day's one reminder of what holds trading until the operator ends it, set before the
        reminder time: their stop, their entry-stop, the bot's own stops-refused. An unreadable
        database is journaled: a stop is reminded of anyway, saying that the pause and the
        block could not be read; without a stop it is tried again at the next check."""
        local = now.astimezone(NEW_YORK)
        day = local.date().isoformat()
        at = jobtimes.hold_reminder(self.config.runtime)
        due = datetime.combine(local.date(), time(at.hour, at.minute), tzinfo=NEW_YORK)
        if now < due or day in (self._hold_checked, self._state.get(HOLD_REMINDED)):
            return
        try:
            market_day(self.config, now)
        except CalendarRefused as refused:
            if refused.cause in CLOSED_CAUSES:
                self._hold_checked = day
                return  # no session: nothing would trade anyway
        parts = []
        if stopmarker.describe(self.config) is not None:
            stopped = stopmarker.since(self.config)
            if stopped is None or stopped < due:
                parts.append(f"the bot is stopped{_since(stopped)} by your command and stays "
                             "stopped until you press Start")
        holds: dict[Fence, datetime] = {}
        try:
            holds = entry_holds(self.config.database)
        except sqlite3.Error as exc:
            self.journal.write(HOLD_UNREADABLE, {"at": now.isoformat(),
                                                 "error": type(exc).__name__})
            if not parts:
                return
            parts.append("whether new entries are paused or blocked too could not be read")
        self._hold_checked = day
        paused, refused_at = holds.get(Fence.ENTRY_STOP), holds.get(Fence.STOPS_REFUSED)
        if paused is not None and paused < due:
            parts.append(f"new entries are paused{_since(paused)} by your command and stay "
                         "paused until you resume them")
        if refused_at is not None and refused_at < due:
            parts.append(f"the bot itself has blocked new entries{_since(refused_at)}, because the "
                         "stops of several trades in a row were refused or not confirmed: check "
                         "the broker, then resume entries")
        if parts:
            self.alert_once(HOLD_REMINDED, day, AlertKind.OPERATOR_HOLD,
                            "Reminder: " + "; ".join(parts))

    # --- the disk --------------------------------------------------------------------------

    def disk(self, now: datetime) -> None:
        runtime = self.config.runtime
        try:
            free_mb = self._free(self._data_dir) // BYTES_PER_MB
        except OSError as exc:
            self.journal.write(DISK, {"at": now.isoformat(), "error": type(exc).__name__})
            return
        if free_mb >= runtime.disk_warn_free_mb:
            self._remember("disk_level", None)
            return
        level = (runtime.min_free_disk_mb if free_mb < runtime.min_free_disk_mb
                 else runtime.disk_warn_free_mb)
        alerted = self._state.get("disk_level")
        if isinstance(alerted, int) and alerted <= level:
            return  # already alerted at this level or a lower one
        self.journal.write(DISK, {"at": now.isoformat(), "free_mb": free_mb, "below_mb": level})
        self.alert(AlertKind.DISK_LOW,
                   f"{free_mb} MB free on the bot's data disk, below {level} MB. Below "
                   f"{runtime.min_free_disk_mb} MB the bot does not start, and a full disk stops "
                   "it: free space now (research data, caches)")
        self._remember("disk_level", level)  # after its alert, as in `alert_once`


def watch_until(sentinel: Sentinel, until: datetime, *, clock: Callable[[], datetime],
                sleep: Callable[[float], None]) -> None:
    """The sentinel's checks alone until `until` (a day without a session or a calendar)."""
    interval = float(sentinel.config.runtime.watchdog_bot_check_seconds)
    while (now := clock()) < until:
        for outcome in sentinel.completed():
            sentinel.journal.write(ALERT, outcome.journal_body())
        sentinel.check(now)
        sleep(min(interval, (until - now).total_seconds()))
    for outcome in sentinel.completed(flush=True):
        sentinel.journal.write(ALERT, outcome.journal_body())


class Watchdog:
    def __init__(self, config: Config, day: MarketDay, *, connect: Callable[[], Reads],
                 alerter: Alerter, journal: Journal, clock: Callable[[], datetime],
                 sleep: Callable[[float], None], lock_path: Path, database: Path,
                 status_path: Path, runner: Runner, sentinel: Sentinel | None = None) -> None:
        self.config = config
        self.sentinel = sentinel
        self.day = day
        self.broker_name = config.broker.display_name  # the broker named in operator texts
        self.times = check_times(config, day)
        self.windows = trading_windows(day, config.session)
        last = self.windows[-1]
        assert last.flatten is not None  # the day's last window always flattens
        self.restart_at = last.flatten.astimezone(UTC) - timedelta(
            seconds=config.runtime.watchdog_restart_before_flatten_seconds)
        self._restart_file = restart_file(config)
        self._entry_restart_file = entry_restart_file(config)
        self._extended_restart_file = extended_restart_file(config)
        self._extended_failed: set[str] = set()  # windows whose restarts all failed, alerted
        self._runner = runner
        self.interval = float(config.runtime.watchdog_bot_check_seconds)
        self.db_checks = self._db_check_times(self.windows)
        self._status_path = status_path
        self._connect = connect
        self._reads: Reads | None = None
        self._alerter = alerter
        self.journal = journal
        self._clock = clock
        self._sleep = sleep
        self._lock_path = lock_path
        self._database = database
        self.alerted = False

    def alert(self, kind: AlertKind, text: str) -> None:
        self.alerted = True
        self.journal.write(ALERT, self._alerter.alert(kind, text).journal_body())

    def _db_check_times(self, windows: tuple[TradingWindow, ...]
                        ) -> list[tuple[datetime, str, WindowKind | None]]:
        """Database checks of the day (UTC, in time order): a bot check interval after each
        window boundary, every open trade must be of the window open now (a hand-over that
        did not finish); after a window's own flatten (no carry), none of its trades may be
        open; a bot check interval after the day's last close, no trade at all (held
        overnight). None with the regular session alone: its broker checks cover it."""
        if len(windows) == 1:
            return []
        after = timedelta(seconds=self.interval)
        checks: list[tuple[datetime, str, WindowKind | None]] = [
            (w.opens.astimezone(UTC) + after, "boundary", w.kind) for w in windows[1:]]
        checks += [(w.flatten.astimezone(UTC) + timedelta(
                        seconds=self.config.runtime.watchdog_after_flatten_seconds),
                    "window-flatten", w.kind)
                   for w in windows[:-1] if w.flatten is not None]
        checks.append((windows[-1].closes.astimezone(UTC) + after, "overnight", None))
        return sorted(checks, key=lambda c: c[0])

    def db_check(self, now: datetime, kind: str, window: WindowKind | None) -> None:
        """One database check (`_db_check_times`); never reads or sends to the broker."""
        try:
            trades = open_trade_windows(self._database)
        except sqlite3.Error as exc:
            self.alert(AlertKind.WATCHDOG_CANNOT_CHECK,
                       f"{_ny(now)}: the bot's database is unreadable ({type(exc).__name__}); "
                       f"check the {self.broker_name} app yourself")
            return
        if kind == "boundary":
            left = [w for w, _ in trades if w is not window]
            text = (f"{len(left)} trade(s) not handed over to the {window} at its open "
                    f"({', '.join(sorted(left))}): they may have no protection that works now")
        elif kind == "window-flatten":
            left = [w for w, _ in trades if w is window]
            text = f"{len(left)} {window} trade(s) still open after that window's flatten time"
        else:
            left = [w for w, _ in trades]
            text = (f"HELD OVERNIGHT: {len(left)} trade(s) still open after "
                    f"{_ny(self.windows[-1].closes)}; no order works until the next session")
        self.journal.write(CHECK, {"at": now.isoformat(), "database": kind,
                                   "window": window, "left": len(left)})
        if left:
            self.alert(AlertKind.WATCHDOG_NOT_FLAT,
                       f"{_ny(now)}: {text}. Open the {self.broker_name} app and check the "
                       "position")

    def _background_outcomes(self, flush: bool = False) -> None:
        """Journal finished background sends (Telegram); at exit wait for them first."""
        for outcome in self._alerter.flush() if flush else self._alerter.completed():
            self.journal.write(ALERT, outcome.journal_body())

    def run(self, until: datetime | None = None) -> int:
        """Until the last broker check, or until `until` when it is later (the sentinel's
        checks go on to it); 1 if anything alerted, else 0."""
        self.journal.write(START, {"day": self.day.ny_date.isoformat(),
                                   "checks": [t.isoformat() for t in self.times]})
        pending = list(self.times)
        db_pending = list(self.db_checks)
        while True:
            self._background_outcomes()
            now = self._clock()
            if pending and now >= pending[0]:
                pending = [t for t in pending if t > now]
                self.broker_check(now)
                continue
            if db_pending and now >= db_pending[0][0]:
                due = [c for c in db_pending if c[0] <= now]
                db_pending = [c for c in db_pending if c[0] > now]
                for _at, kind, window in due:
                    self.db_check(now, kind, window)
                continue
            wakes = pending[:1] + [c[0] for c in db_pending[:1]]
            if wakes:
                wake = min(wakes)
            elif until is not None and now < until:
                wake = until
            else:
                break
            if self.sentinel is not None:
                self.sentinel.check(now)
            if window_at(self.windows, now) is not None:
                self.bot_check(now)
            self._sleep(min(self.interval, (wake - now).total_seconds()))
        self._background_outcomes(flush=True)
        return 1 if self.alerted or (self.sentinel is not None and self.sentinel.alerted) else 0

    def _nothing_to_read(self) -> bool:
        """No broker key is connected and the bot left no open trade and no live order: there is
        no account to check."""
        return key_change.no_key(self.config) and not held(self._database)

    def _another_key(self) -> bool:
        """The bot's trades may be on another account than the one this process reads: the bot
        reported another key, or no key while its database shows something held."""
        if not self.config.environment.credential_state_file:
            return False
        bot = key_change.bot_generation(self.config)
        if bot is None:
            return held(self._database)
        return bot != key_change.running_generation(self.config)

    def broker_check(self, now: datetime) -> None:
        if self._nothing_to_read():
            self.journal.write(CHECK, {"at": now.isoformat(), "broker_read": False,
                                       "cause": "no broker key is connected"})
            return
        try:
            if self._reads is None:
                self._reads = self._connect()
            positions = [p for p in self._reads.positions() if p.quantity != 0]
            orders = self._reads.open_orders()
        except Exception as exc:  # noqa: BLE001 - any failure means "unknown", never "flat"
            cause = _cause(exc)
            self.journal.write(CHECK, {"at": now.isoformat(), "broker_read": False,
                                       "cause": cause})
            self.alert(AlertKind.WATCHDOG_CANNOT_CHECK,
                       f"{_ny(now)}: broker read failed ({cause}). Open the {self.broker_name} "
                       f"app and check positions and orders yourself: {self._stop_note(now)}")
            return
        left = ([f"position {p.symbol} {p.quantity}" for p in positions]
                + [f"order {o.client_order_id} {o.symbol} {o.side} {o.order_type}"
                   for o in orders])
        if not left and self._another_key():
            cause = "the bot last ran with another broker key than the watchdog"
            self.journal.write(CHECK, {"at": now.isoformat(), "broker_read": False,
                                       "cause": cause})
            self.alert(AlertKind.WATCHDOG_CANNOT_CHECK,
                       f"{_ny(now)}: {cause}, or did not say which, so the account it traded was "
                       f"not checked. Open the {self.broker_name} app and check positions and "
                       f"orders yourself: {self._stop_note(now)}")
            return
        self.journal.write(CHECK, {"at": now.isoformat(), "broker_read": True,
                                   "positions": len(positions), "open_orders": len(orders)})
        if self._restarted_today():
            self._after_restart(now, left)
        elif left:
            self.alert(AlertKind.WATCHDOG_NOT_FLAT,
                       f"{_ny(now)}: not flat after the flatten time: " + "; ".join(left)
                       + f". Open the {self.broker_name} app: close it by hand; "
                       + self._stop_note(now))

    def _stop_note(self, now: datetime) -> str:
        """What broker stop a position has at `now`: none before the regular open (Webull takes
        no stop in the pre-market; the bot's own watch protects it), a DAY stop until the regular
        close, none after it until the day's last close."""
        last_close = _ny(self.windows[-1].closes)
        if now < self.day.regular_open:
            return (f"{self.broker_name} holds no stop before {_ny(self.day.regular_open)}; "
                    f"sell before {last_close}")
        if now < self.day.regular_close:
            return f"the stop is DAY and expires at {_ny(self.day.regular_close)}"
        return (f"{self.broker_name} holds no stop after {_ny(self.day.regular_close)}; "
                f"sell before {last_close}")

    def not_running(self, now: datetime) -> str | None:
        """Why the bot does not count as running, or None when it does."""
        return not_running(self.config, self._lock_path, self._status_path, now)

    def down_with_open_trades(self, now: datetime) -> tuple[str, int] | None:
        """(why not running, open trades) when the bot is down while the database shows an
        open trade, else None. Raises sqlite3.Error when the database cannot be read."""
        why = self.not_running(now)
        if why is None:
            return None
        count = open_trades(self._database)
        return (why, count) if count else None

    def bot_check(self, now: datetime) -> None:
        try:
            down = self.down_with_open_trades(now)
        except sqlite3.Error as exc:
            self.alert(AlertKind.WATCHDOG_CANNOT_CHECK,
                       f"bot not running and its database is unreadable ({type(exc).__name__})")
            return
        if down is None:
            return
        why, count = down
        self.journal.write(BOT_DOWN, {"at": now.isoformat(), "open_trades": count,
                                      "why": why})
        window = window_at(self.windows, now)
        if window is not None:
            try:
                bare = without_broker_stop(open_trade_windows(self._database), window.kind)
            except Exception:  # noqa: BLE001 - whatever fails, the plain bot-down alert fires
                bare = 0  # unknown count: the alerts below still run
            if bare and self.extended_restart(now, why, bare, window):
                return
        if now >= self.restart_at and self.restart(now, why, count):
            return
        if now < self.restart_at and self._resting(now) and self.restart(
                now, why, count, record=self._entry_restart_file, early=True):
            return
        self.alert(AlertKind.BOT_DOWN_WITH_OPEN_TRADE,
                   f"the bot is not running ({why}) and the database shows {count} open "
                   "trade(s): "
                   f"nothing will flatten it. Open the {self.broker_name} app: close by hand; "
                   + self._stop_note(now))

    def _resting(self, now: datetime) -> bool:
        """An entry with a rest time may still work at the broker while the bot is down: a
        fill would stay without a stop until the bot starts. False when unreadable (the
        bot-down alert still fires)."""
        try:
            return resting_entries(self._database) > 0
        except sqlite3.Error as exc:
            self.journal.write(BOT_DOWN, {"at": now.isoformat(),
                                          "resting_entries": f"unreadable "
                                                             f"({type(exc).__name__})"})
            return False

    # --- the one restart a day (and one early one for a resting entry) ---------------------

    def _restarted_today(self) -> bool:
        try:
            return restarted_on(self._restart_file) == self.day.ny_date
        except (OSError, ValueError, KeyError, TypeError):
            return False  # unknown: the plain alerts apply (the refusal was alerted)

    def _refuse(self, now: datetime, cause: str, *,
                bare: tuple[int, TradingWindow] | None = None) -> bool:
        """Alert a refused start. `bare`: the count of positions Webull holds no stop for and
        the window they are in (the extended restart); otherwise the regular DAY-stop text."""
        self.journal.write(RESTART, {"at": now.isoformat(), "started": False, "cause": cause})
        if bare is None:
            act = f"close the position by hand; {self._stop_note(now)}"
        else:
            act = (f"{self.broker_name} holds no stop for {bare[0]} position(s); sell by hand "
                   f"before {_ny(bare[1].closes)}")
        self.alert(AlertKind.WATCHDOG_RESTART_REFUSED,
                   "the bot is not running with an open trade and the watchdog will not start "
                   f"it: {cause}. Open the {self.broker_name} app: {act}")
        return True

    def restart(self, now: datetime, why: str, count: int, *, record: Path | None = None,
                early: bool = False) -> bool:
        """Start the bot job once today; False when today's attempt was already made (the
        caller then alerts bot-down as usual), True when this call alerted. `early`: the
        restart for a resting entry, before the flatten restart time, recorded in its own
        file (`record`) so the flatten restart stays available."""
        path = self._restart_file if record is None else record
        if now.astimezone(NEW_YORK).date() != self.day.ny_date:
            return self._refuse(now, "the clock's New York date is not the calendar day "
                                     f"{self.day.ny_date.isoformat()}")
        try:
            last = restarted_on(path)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return self._refuse(now, f"restart record {path.name} unreadable "
                                     f"({type(exc).__name__})")
        if last == self.day.ny_date:
            return False
        marker = stopmarker.describe(self.config)
        if marker is not None:
            return self._refuse(now, f"{marker}; the watchdog never starts a bot the operator "
                                     "stopped")
        try:  # durable before the command: a day never gets a second attempt
            contract.write_atomic(path, json.dumps(
                {"ny_date": self.day.ny_date.isoformat(), "at": now.isoformat(),
                 "why": why, "open_trades": count, "early": early}) + "\n")
        except OSError as exc:
            return self._refuse(now, f"restart record cannot be written ({type(exc).__name__})")
        runtime = self.config.runtime
        try:
            code = self._runner(restart_command(self.config),
                                float(runtime.watchdog_restart_timeout_seconds))
            failure = None if code == 0 else f"restart command exited {code}"
        except (OSError, subprocess.SubprocessError) as exc:
            failure = f"restart command failed ({type(exc).__name__})"
        self.journal.write(RESTART, {"at": now.isoformat(), "started": failure is None,
                                     "why": why, "open_trades": count, "cause": failure,
                                     "early": early,
                                     "command": list(runtime.watchdog_restart_command)})
        if failure is not None:
            self.alert(AlertKind.WATCHDOG_RESTART_FAILED,
                       f"URGENT: the bot is not running ({why}) with {count} open trade(s) and "
                       f"the watchdog could not start it: {failure}. Open the {self.broker_name} "
                       f"app now: close the position by hand: {self._stop_note(now)}")
        else:
            purpose = ("an entry with a rest time may still work at the broker; the bot "
                       "cancels it at startup and protects any fill. New entries stay "
                       "blocked (fence watchdog-started) until the broker shows no "
                       "working entry and every position protected" if early else
                       "so it flattens at the flatten time")
            self.alert(AlertKind.WATCHDOG_RESTARTED_BOT,
                       f"the bot was not running ({why}) with {count} open trade(s): the "
                       f"watchdog started the bot job once: {purpose}. Watch for a quiet "
                       "check after the flatten time")
        return True

    def extended_restart(self, now: datetime, why: str, count: int,
                         trading_window: TradingWindow) -> bool:
        """The bot is down while `count` trades hold shares Webull keeps no working stop for
        in `window`: start it at once, a second time only after
        `watchdog_start_grace_seconds`, never a third; then one critical alert for the window.
        Each attempt is recorded before its command runs. False when nothing was done (the
        caller alerts bot-down as usual), True otherwise."""
        path = self._extended_restart_file
        window = trading_window.kind
        bare = (count, trading_window)
        if now.astimezone(NEW_YORK).date() != self.day.ny_date:
            return self._refuse(now, "the clock's New York date is not the calendar day "
                                     f"{self.day.ny_date.isoformat()}", bare=bare)
        try:
            record = json.loads(path.read_text("utf-8")) if path.exists() else {}
            same = (record.get("ny_date") == self.day.ny_date.isoformat()
                    and record.get("window") == window.value)
            attempts = [datetime.fromisoformat(a) for a in record["attempts"]] if same else []
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            return self._refuse(now, f"restart record {path.name} unreadable "
                                     f"({type(exc).__name__})", bare=bare)
        grace = float(self.config.runtime.watchdog_start_grace_seconds)
        if len(attempts) >= 2:
            if window.value not in self._extended_failed:
                self._extended_failed.add(window.value)
                self.alert(AlertKind.WATCHDOG_RESTART_FAILED,
                           f"URGENT: the bot is still not running ({why}) after two starts in "
                           f"the {window}, and {self.broker_name} holds no stop for {count} "
                           "position(s). "
                           f"Open the {self.broker_name} app now and sell by hand")
            return True
        if attempts and (now - attempts[-1]).total_seconds() < grace:
            return True  # the first start is still within its grace
        marker = stopmarker.describe(self.config)
        if marker is not None:
            return self._refuse(now, f"{marker}; the watchdog never starts a bot the operator "
                                     "stopped", bare=bare)
        try:  # durable before the command: never more than two attempts in a window
            contract.write_atomic(path, json.dumps(
                {"ny_date": self.day.ny_date.isoformat(), "window": window.value,
                 "attempts": [a.isoformat() for a in attempts] + [now.isoformat()]}) + "\n")
        except OSError as exc:
            return self._refuse(now, f"restart record cannot be written ({type(exc).__name__})",
                                bare=bare)
        runtime = self.config.runtime
        try:
            code = self._runner(restart_command(self.config),
                                float(runtime.watchdog_restart_timeout_seconds))
            failure = None if code == 0 else f"restart command exited {code}"
        except (OSError, subprocess.SubprocessError) as exc:
            failure = f"restart command failed ({type(exc).__name__})"
        self.journal.write(RESTART, {"at": now.isoformat(), "started": failure is None,
                                     "why": why, "open_trades": count, "cause": failure,
                                     "window": window, "attempt": len(attempts) + 1,
                                     "command": list(runtime.watchdog_restart_command)})
        if failure is not None:
            self.alert(AlertKind.WATCHDOG_RESTART_FAILED,
                       f"URGENT: the bot is not running ({why}) and {self.broker_name} holds no "
                       f"stop for {count} position(s) in the {window}; the watchdog could not "
                       f"start it: {failure}. Open the {self.broker_name} app now and sell by hand")
        else:
            self.alert(AlertKind.WATCHDOG_RESTARTED_BOT,
                       f"the bot was not running ({why}) and {self.broker_name} holds no stop for "
                       f"{count} position(s) in the {window}: the watchdog started the bot job "
                       f"(attempt {len(attempts) + 1} of 2). It watches and exits them; new "
                       "entries stay blocked (fence watchdog-started) until the broker "
                       "shows every position protected or closed")
        return True

    def _after_restart(self, now: datetime, left: list[str]) -> None:
        """A broker check on a day the watchdog restarted the bot: anything wrong is loud."""
        problems = list(left)
        try:
            down = self.down_with_open_trades(now)
        except sqlite3.Error as exc:
            down = None
            problems.append(f"bot database unreadable ({type(exc).__name__})")
        if down is not None:
            problems.append(f"bot still not running ({down[0]}) with {down[1]} open trade(s)")
        if problems:
            self.alert(AlertKind.WATCHDOG_RESTART_FAILED,
                       f"URGENT {_ny(now)}: the watchdog restarted the bot today and it did not "
                       "flatten: " + "; ".join(problems) + f". Open the {self.broker_name} app "
                       f"now: close by hand; {self._stop_note(now)}")
