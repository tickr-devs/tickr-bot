"""The jobs' schedule and start-time checks, shared by the server units (runtime/systemd.py),
preflight, GET /jobs and GET /schedule.

`schedule` validates the [runtime] start times and weekdays; `check_timings` refuses a config whose
drain, alert and kill times do not nest; `chart_feed_credential_variables` names the only env-file
variables the chart feed may receive. `render_text` fills `{{NAME}}` placeholders of a unit
template, refusing an unknown one.
"""

from __future__ import annotations

import re
import stat
from dataclasses import dataclass
from pathlib import Path

from tickr.config import Config, ConfigError, RuntimeConfig, SessionConfig

# The nightly fetch writes its outcome here, in [runtime] nightly_fetch_out (backtest/nightly.py);
# GET /jobs reads it.
NIGHTLY_OUTCOME_FILE = "nightly.json"
# The nightly fetch's last good data, in [runtime] nightly_fetch_out; the Lab replays it.
NIGHTLY_CURRENT = "current"
_PLACEHOLDER = re.compile(r"\{\{([A-Z_]+)\}\}")
_HHMM = re.compile(r"^(\d{2}):(\d{2})$")
# Calendar units (protocol constants): hours 0-23, minutes 0-59, weekdays 0-7 where both 0
# and 7 are Sunday ([runtime] launch_weekdays).
_HOURS = 24
_MINUTES = 60
_WEEKDAY_MAX = 7
SECONDS_PER_MINUTE = 60


@dataclass(frozen=True)
class LocalTime:
    hour: int
    minute: int


@dataclass(frozen=True)
class Schedule:
    preflight: LocalTime
    bot: LocalTime
    watchdog: LocalTime
    nightly: LocalTime
    weekdays: tuple[int, ...]


def _local_time(key: str, value: str) -> LocalTime:
    match = _HHMM.match(value)
    if match is None:
        raise ConfigError(f"[runtime] {key}: expected HH:MM, got {value!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour >= _HOURS or minute >= _MINUTES:
        raise ConfigError(f"[runtime] {key}: not a time of day: {value!r}")
    return LocalTime(hour, minute)


def hold_reminder(runtime: RuntimeConfig) -> LocalTime:
    """`[runtime] operator_hold_reminder_local`, validated."""
    return _local_time("operator_hold_reminder_local", runtime.operator_hold_reminder_local)


def blocked_summary(runtime: RuntimeConfig) -> LocalTime:
    """`[runtime] blocked_addresses_summary_local`, validated."""
    return _local_time("blocked_addresses_summary_local", runtime.blocked_addresses_summary_local)


def schedule(runtime: RuntimeConfig) -> Schedule:
    """Validated job schedule from [runtime]; refuses bad times, weekdays and timeouts."""
    preflight = _local_time("preflight_start_local", runtime.preflight_start_local)
    bot = _local_time("bot_start_local", runtime.bot_start_local)
    watchdog = _local_time("watchdog_start_local", runtime.watchdog_start_local)
    nightly = _local_time("nightly_fetch_start_local", runtime.nightly_fetch_start_local)
    hold_reminder(runtime)
    blocked_summary(runtime)
    if (preflight.hour, preflight.minute) >= (bot.hour, bot.minute):
        raise ConfigError("[runtime] preflight_start_local must be before bot_start_local")
    if (watchdog.hour, watchdog.minute) > (bot.hour, bot.minute):
        raise ConfigError("[runtime] watchdog_start_local must be at or before bot_start_local")
    days = runtime.launch_weekdays
    if not days or len(set(days)) != len(days) or any(d < 0 or d > _WEEKDAY_MAX for d in days):
        raise ConfigError(
            f"[runtime] launch_weekdays: expected distinct days 0..7, got {list(days)!r}")
    if runtime.bot_exit_timeout_seconds <= 0:
        raise ConfigError("[runtime] bot_exit_timeout_seconds must be positive")
    if not 0 < runtime.stop_alert_after_seconds < runtime.bot_exit_timeout_seconds:
        raise ConfigError("[runtime] stop_alert_after_seconds must be positive and below "
                          "bot_exit_timeout_seconds")
    if runtime.supervisor_poll_seconds <= 0:
        raise ConfigError("[runtime] supervisor_poll_seconds must be positive")
    if runtime.min_free_disk_mb <= 0:
        raise ConfigError("[runtime] min_free_disk_mb must be positive")
    if runtime.disk_warn_free_mb <= runtime.min_free_disk_mb:
        raise ConfigError("[runtime] disk_warn_free_mb must be above min_free_disk_mb")
    if runtime.disk_clear_free_mb <= runtime.min_free_disk_mb:
        raise ConfigError("[runtime] disk_clear_free_mb must be above min_free_disk_mb")
    if runtime.watchdog_bot_check_seconds <= 0:
        raise ConfigError("[runtime] watchdog_bot_check_seconds must be positive")
    for key in ("nightly_fetch_out", "nightly_fetch_seed"):
        if not getattr(runtime, key) or Path(getattr(runtime, key)).is_absolute():
            raise ConfigError(f"[runtime] {key} must be a folder relative to the repo root")
    return Schedule(preflight=preflight, bot=bot, watchdog=watchdog, nightly=nightly,
                    weekdays=tuple(days))


def check_lab_folder(config: Config) -> None:
    """Refuse unless the Lab replays the nightly job's current/ folder, so its data is refreshed.
    Only check-config and the Lab call this: a Lab setting never stops the bot's preflight.
    """
    lab = (config.root / config.run.data_dir / config.api.lab_replay_data_dir).resolve()
    nightly = (config.root / config.runtime.nightly_fetch_out / NIGHTLY_CURRENT).resolve()
    if lab != nightly:
        raise ConfigError(f"[api] lab_replay_data_dir must be the nightly job's "
                          f"{NIGHTLY_CURRENT}/ folder ([runtime] nightly_fetch_out), or the Lab "
                          "replays data never refreshed")


def flattening_windows(session: SessionConfig) -> tuple[tuple[str, int, int], ...]:
    """The enabled windows that flatten their own trades, in time order, as (name, last-entry
    minutes before close, flatten minutes before close): the day's last enabled window always,
    and every other one when `carry_across_sessions` is false (as `risk.timers.trading_windows`
    sets `flatten`). The watchdog checks and restart follow the last one."""
    enabled = []
    if session.premarket_enabled:
        enabled.append(("pre-market", session.premarket_last_entry_minutes_before_close,
                        session.premarket_flatten_minutes_before_close))
    enabled.append(("regular", session.last_entry_minutes_before_close,
                    session.flatten_minutes_before_close))
    if session.postmarket_enabled:
        enabled.append(("post-market", session.postmarket_last_entry_minutes_before_close,
                        session.postmarket_flatten_minutes_before_close))
    return tuple(enabled) if not session.carry_across_sessions else (enabled[-1],)


def check_timings(config: Config) -> None:
    """Refuse unless the engine drain ends before the supervisor alert, which ends before SIGKILL:
    0 < [orders] shutdown_deadline_seconds < [runtime] stop_alert_after_seconds
      < [runtime] bot_exit_timeout_seconds;
    and unless a reconcile pass fits inside the day-end grace:
    [orders] reconcile_interval_seconds < [session] flatten_grace_seconds, and the flatten of
    every slot plus a reconcile pass fits in it too (bound below);
    and unless both watchdog checks fall between the bot's day-end check and the close:
    flatten_grace_seconds < watchdog_after_flatten_seconds and
    watchdog_after_flatten_seconds + watchdog_before_close_seconds
      < flatten_minutes_before_close (in seconds), watchdog_before_close_seconds > 0;
    and unless the watchdog's restart of a down bot comes after the last entry time:
    0 < watchdog_restart_before_flatten_seconds
      < (last_entry_minutes_before_close - flatten_minutes_before_close) in seconds,
    with a restart command and a positive timeout for it;
    and unless the session flatten can still send its close, for every slot:
    0 <= [session] close_order_cutoff_seconds < flatten_minutes_before_close (in seconds) and
    max_open_positions x max_stops_per_trade x 2 x detail_poll_seconds <= that time minus
    the cutoff, with max_stops_per_trade >= 3 (the cap holds only with several slots; one
    slot's position has the whole window);
    and unless every working entry can fill in the same poll and still have its stops verified
    in time, with a poll to spare: (working + 1 + stop_listing_polls) x detail_poll_seconds
    <= [orders] max_unprotected_seconds - detail_poll_seconds, where working is the lesser of
    [risk] max_working_entries and max_open_positions (a working entry takes a slot).
    The flatten and cutoff bounds hold for the regular flatten (the operator's resume flattens
    there) and for every window that flattens its own trades (`flattening_windows`); the
    watchdog bounds use the day's last one (the post-market's keys when it is on)."""
    schedule(config.runtime)
    drain = config.orders.shutdown_deadline_seconds
    alert_after = config.runtime.stop_alert_after_seconds
    if not 0 < drain < alert_after:
        raise ConfigError(
            f"[orders] shutdown_deadline_seconds ({drain}) must be positive and below "
            f"[runtime] stop_alert_after_seconds ({alert_after})")
    grace = config.session.flatten_grace_seconds
    if not config.orders.reconcile_interval_seconds < grace:
        raise ConfigError(
            f"[session] flatten_grace_seconds ({grace}) must be above "
            f"[orders] reconcile_interval_seconds ({config.orders.reconcile_interval_seconds})")
    runtime = config.runtime
    stale = runtime.watchdog_status_stale_seconds
    token_wait = max(e.token_check_duration_seconds for e in config.webull_connections.values())
    if not runtime.watchdog_start_grace_seconds > max(stale, token_wait):
        raise ConfigError(
            f"[runtime] watchdog_start_grace_seconds ({runtime.watchdog_start_grace_seconds}) "
            f"must be above watchdog_status_stale_seconds ({stale}) and every environment's "
            f"token_check_duration_seconds ({token_wait})")
    floor = max(config.orders.detail_poll_seconds, config.orders.reconcile_interval_seconds)
    if not stale > floor:
        raise ConfigError(
            f"[runtime] watchdog_status_stale_seconds ({stale}) must be above [orders] "
            f"detail_poll_seconds and reconcile_interval_seconds ({floor})")
    after, before = runtime.watchdog_after_flatten_seconds, runtime.watchdog_before_close_seconds
    if not grace < after:
        raise ConfigError(f"[runtime] watchdog_after_flatten_seconds ({after}) must be above "
                          f"[session] flatten_grace_seconds ({grace})")
    flattening = flattening_windows(config.session)
    last_name, last_entry_minutes, last_flatten_minutes = flattening[-1]
    last_window = last_flatten_minutes * SECONDS_PER_MINUTE
    if not (before > 0 and after + before < last_window):
        raise ConfigError(
            f"[runtime] watchdog_after_flatten_seconds ({after}) + watchdog_before_close_seconds "
            f"({before}) must be below the {last_name} flatten-to-close time ({last_window} s), "
            "both positive")
    cutoff = config.session.close_order_cutoff_seconds
    # The regular flatten bounds always hold: `tickr resume` flattens at the regular session's
    # flatten (engine.manual.operator_flatten_deadline) even when its trades carry on.
    window = min([config.session.flatten_minutes_before_close,
                  *(minutes for _, _, minutes in flattening)]) * SECONDS_PER_MINUTE
    if not 0 <= cutoff < window:
        raise ConfigError(f"[session] close_order_cutoff_seconds ({cutoff}) must be from 0 to "
                          f"below the shortest flatten-to-close time ({window} s): the regular "
                          "session's and every flattening window's")
    # The session flatten cancels one stop at a time across every trade: the cancel goes out,
    # the next poll's read confirms it and the shares' close goes out at once (at most two
    # polls per stop): every slot's stops must be closed before the cutoff. It counts no entry
    # reads, which go ahead of a cancel's read (`Engine._read_first`): it relies on no entry
    # working at flatten time (working entries are cancelled at the last-entry time, before
    # the flatten).
    stops = config.orders.max_stops_per_trade
    if stops < 3:
        raise ConfigError(f"[orders] max_stops_per_trade ({stops}) must be at least 3: one "
                          "fill observation adds up to 2 stops")
    flatten = config.risk.max_open_positions * stops * 2 * config.orders.detail_poll_seconds
    if flatten > window - cutoff:
        raise ConfigError(
            f"[risk] max_open_positions x [orders] max_stops_per_trade x 2 x detail_poll_seconds "
            f"({flatten} s) must fit between the shortest flatten and [session] "
            f"close_order_cutoff_seconds ({window - cutoff} s)")
    # The day-end check reads the broker `grace` after the flatten time: every slot's flatten
    # and one reconcile pass after it must be done by then, or a sound flatten alerts.
    if not flatten + config.orders.reconcile_interval_seconds < grace:
        raise ConfigError(
            f"[session] flatten_grace_seconds ({grace}) must be above the flatten of every slot "
            f"({flatten} s) plus [orders] reconcile_interval_seconds "
            f"({config.orders.reconcile_interval_seconds})")
    # Every working entry may fill in the same poll (resting limits); a position already held
    # needs no new stop. One Detail read per poll serves the fills in turn (a moved symbol's
    # entry is read ahead of the other moved orders: `Engine._read_first`); each fill's stops
    # go out at once and the next poll's open-orders read verifies every new stop it lists (a
    # stop may be listed up to stop_listing_polls reads late), so the last fill waits
    # working + 1 + that many polls for its verified stops; a poll is kept spare.
    poll = config.orders.detail_poll_seconds
    working = min(config.risk.max_working_entries, config.risk.max_open_positions)
    burst = (working + 1 + config.broker.stop_listing_polls) * poll
    limit = config.orders.max_unprotected_seconds - poll
    if burst > limit:
        raise ConfigError(
            f"([risk] max_working_entries + 1 + [brokers.{config.environment.broker}] "
            f"stop_listing_polls) x "
            f"detail_poll_seconds ({burst} s) must not exceed [orders] "
            f"max_unprotected_seconds less one poll ({limit} s): fills arriving together are "
            "read one at a time")
    restart = runtime.watchdog_restart_before_flatten_seconds
    entry_gap = (last_entry_minutes - last_flatten_minutes) * SECONDS_PER_MINUTE
    if not 0 < restart < entry_gap:
        raise ConfigError(
            f"[runtime] watchdog_restart_before_flatten_seconds ({restart}) must be positive and "
            f"below the {last_name} last-entry-to-flatten time ({entry_gap} s): a restarted bot "
            "must never "
            "be able to open a trade (an early restart for a resting entry is fenced instead)")
    if not runtime.watchdog_restart_command or runtime.watchdog_restart_timeout_seconds <= 0:
        raise ConfigError("[runtime] watchdog_restart_command must be non-empty and "
                          "watchdog_restart_timeout_seconds positive")


# Permission bits of the group and others: a file or folder holding secrets has none of them.
PRIVATE_MODE_MASK = stat.S_IRWXG | stat.S_IRWXO


# A POSIX shell variable name: the only form a name taken from config may have before the
# chart feed's entrypoint exports it (protocol constant of sh).
_SHELL_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def chart_feed_credential_variables(config: Config) -> tuple[str, ...]:
    """The NAMES of the env-file variables the chart feed job receives: with `[chart]
    massive_enabled` the Massive API key only (tickr.data.massive_history), none otherwise.
    Never a Webull credential, never any other."""
    if not config.chart.massive_enabled:
        return ()
    name = config.massive.api_key_variable
    if not _SHELL_NAME.match(name):
        raise ConfigError(f"[massive] api_key_variable must be a shell variable name, got "
                          f"{name!r}")
    return (name,)


def nightly_credential_variables(config: Config) -> tuple[str, ...]:
    """The NAMES of the env-file variables the nightly fetch job receives: the Massive API key
    only (`[massive] api_key_variable`), which its history reads need. Never a broker
    credential, the account id or any other value of the env file."""
    name = config.massive.api_key_variable
    if not _SHELL_NAME.match(name):
        raise ConfigError(f"[massive] api_key_variable must be a shell variable name, got {name!r}")
    brokers = {n for env in config.webull_connections.values()
               for n in (env.app_key_variable, env.app_secret_variable, env.account_variable,
                         env.access_token_variable)}
    if name in brokers:
        raise ConfigError("[massive] api_key_variable must not name a broker credential")
    return (name,)


def render_text(template: str, filled: dict[str, str]) -> str:
    names = set(_PLACEHOLDER.findall(template))
    unknown = sorted(names - set(filled))
    if unknown:
        raise ConfigError(f"template has unknown placeholders: {', '.join(unknown)}")
    return _PLACEHOLDER.sub(lambda m: filled[m.group(1)], template)
