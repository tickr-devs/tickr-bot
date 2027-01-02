"""The jobs' schedule and start-time checks (runtime/jobtimes.py), and the names the chart feed
may receive."""

from __future__ import annotations

import re

import baseline
import pytest

from tickr import config as config_module
from tickr import settings_schema
from tickr.runtime import jobtimes


def test_the_backtest_must_read_the_folder_the_nightly_job_fills(config_path):
    from dataclasses import replace

    cfg = config_module.load(config_path)
    jobtimes.check_backtest_folder(cfg)
    other = replace(cfg, api=replace(cfg.api, backtest_dir="nightly"))
    with pytest.raises(config_module.ConfigError, match="backtest_dir"):
        jobtimes.check_backtest_folder(other)
    jobtimes.check_timings(other)  # the bot's preflight never refuses over a Lab setting


@pytest.mark.parametrize("key,value,match", [
    ("preflight_start_local", '"8:30"', "HH:MM"),
    ("bot_start_local", '"24:00"', "time of day"),
    ("launch_weekdays", "[1, 1]", "distinct"),
    ("launch_weekdays", "[8]", "distinct"),
    ("launch_weekdays", "[]", "distinct"),
    ("bot_exit_timeout_seconds", "0", "positive"),
    ("stop_alert_after_seconds", "120", "below bot_exit_timeout_seconds"),
    ("stop_alert_after_seconds", "0", "below bot_exit_timeout_seconds"),
    ("supervisor_poll_seconds", "0", "positive"),
    ("min_free_disk_mb", "0", "positive"),
])
def test_bad_runtime_values_refused(config_path, key, value, match):
    text = re.sub(rf"(?m)^{key} = .*$", f"{key} = {value}", config_path.read_text("utf-8"))
    config_path.write_text(text, "utf-8")
    cfg = config_module.load(config_path)
    with pytest.raises(config_module.ConfigError, match=match):
        jobtimes.schedule(cfg.runtime)


@pytest.mark.parametrize("drain,match", [
    ("90", "shutdown_deadline_seconds"),    # equal to stop_alert_after_seconds
    ("100", "shutdown_deadline_seconds"),   # above it
    ("0", "shutdown_deadline_seconds"),
])
def test_engine_drain_must_end_before_supervisor_alert(config_path, drain, match):
    text = re.sub(r"(?m)^shutdown_deadline_seconds = .*$", f"shutdown_deadline_seconds = {drain}",
                  config_path.read_text("utf-8"))
    config_path.write_text(text, "utf-8")
    cfg = config_module.load(config_path)
    with pytest.raises(config_module.ConfigError, match=match):
        jobtimes.check_timings(cfg)


def test_the_most_open_positions_an_app_may_set_still_flatten_within_the_day_end_grace():
    from dataclasses import replace

    cfg = config_module.load(baseline.SHIPPED)
    settings = settings_schema.load(cfg.root / cfg.api.settings_schema_file)
    most = int(settings_schema.settings_of(
        settings, settings_schema.PLATFORM)["risk.max_open_positions"].maximum)

    def with_slots(count):
        return replace(cfg, risk=replace(cfg.risk, max_open_positions=count))

    jobtimes.check_timings(with_slots(most))
    with pytest.raises(config_module.ConfigError,
                       match="flatten_grace_seconds .* flatten of every slot"):
        jobtimes.check_timings(with_slots(most + 1))


def test_repository_deadlines_are_ordered(config_path):
    cfg = config_module.load(config_path)
    jobtimes.check_timings(cfg)
    assert (0 < cfg.orders.shutdown_deadline_seconds < cfg.runtime.stop_alert_after_seconds
            < cfg.runtime.bot_exit_timeout_seconds)


def test_flatten_grace_must_cover_a_reconcile_pass(config_path):
    text = re.sub(r"(?m)^flatten_grace_seconds = .*$", "flatten_grace_seconds = 10",
                  config_path.read_text("utf-8"))
    config_path.write_text(text, "utf-8")
    cfg = config_module.load(config_path)
    with pytest.raises(config_module.ConfigError, match="flatten_grace_seconds"):
        jobtimes.check_timings(cfg)


def test_flatten_grace_must_cover_the_flatten_of_every_slot(config_path):
    cfg = config_module.load(config_path)
    flatten = (cfg.risk.max_open_positions * cfg.orders.max_stops_per_trade * 2
               * cfg.orders.detail_poll_seconds)
    grace = flatten + cfg.orders.reconcile_interval_seconds  # not above: refused
    text = re.sub(r"(?m)^flatten_grace_seconds = .*$", f"flatten_grace_seconds = {grace}",
                  config_path.read_text("utf-8"))
    config_path.write_text(text, "utf-8")
    cfg = config_module.load(config_path)
    with pytest.raises(config_module.ConfigError, match="flatten of every slot"):
        jobtimes.check_timings(cfg)


@pytest.mark.parametrize("value", ["900", "-1"])
def test_close_order_cutoff_must_leave_the_flatten_its_close(config_path, value):
    text = re.sub(r"(?m)^close_order_cutoff_seconds = .*$",
                  f"close_order_cutoff_seconds = {value}", config_path.read_text("utf-8"))
    config_path.write_text(text, "utf-8")
    cfg = config_module.load(config_path)
    with pytest.raises(config_module.ConfigError, match="close_order_cutoff_seconds"):
        jobtimes.check_timings(cfg)


@pytest.mark.parametrize("key,value", [
    ("watchdog_after_flatten_seconds", "120"),   # not above flatten_grace_seconds
    ("watchdog_after_flatten_seconds", "850"),   # + before_close reaches the close
    ("watchdog_before_close_seconds", "0"),
    ("watchdog_status_stale_seconds", "10"),     # not above reconcile_interval_seconds
    ("watchdog_status_stale_seconds", "3"),      # not above detail_poll_seconds
    ("watchdog_restart_before_flatten_seconds", "0"),
    ("watchdog_restart_before_flatten_seconds", "600"),  # reaches the last entry time
    ("watchdog_restart_command", "[]"),
    ("watchdog_restart_timeout_seconds", "0"),
])
def test_watchdog_checks_must_fit_between_day_end_check_and_close(config_path, key, value):
    text = re.sub(rf"(?m)^{key} = .*$", f"{key} = {value}", config_path.read_text("utf-8"))
    config_path.write_text(text, "utf-8")
    with pytest.raises(config_module.ConfigError, match="watchdog_"):
        jobtimes.check_timings(config_module.load(config_path))


@pytest.mark.parametrize("key", ["watchdog_start_local", "operator_hold_reminder_local",
                                 "blocked_addresses_summary_local"])
def test_bad_watchdog_time_refused(config_path, key):
    text = re.sub(rf"(?m)^{key} = .*$", f'{key} = "9:05"',
                  config_path.read_text("utf-8"))
    config_path.write_text(text, "utf-8")
    with pytest.raises(config_module.ConfigError, match=key):
        jobtimes.schedule(config_module.load(config_path).runtime)


@pytest.mark.parametrize(("key", "value", "match"), [
    ("watchdog_start_local", '"04:01"', "watchdog_start_local must be at or before"),
    ("disk_warn_free_mb", "2048", "disk_warn_free_mb must be above min_free_disk_mb"),
    ("disk_clear_free_mb", "2048", "disk_clear_free_mb must be above min_free_disk_mb")])
def test_watchdog_after_the_bot_or_a_warning_below_the_floor_refused(config_path, key, value,
                                                                     match):
    text = re.sub(rf"(?m)^{key} = .*$", f"{key} = {value}", config_path.read_text("utf-8"))
    config_path.write_text(text, "utf-8")
    with pytest.raises(config_module.ConfigError, match=match):
        jobtimes.schedule(config_module.load(config_path).runtime)


def test_the_chart_feed_reads_the_massive_key_only(config_path):
    from dataclasses import replace

    cfg = config_module.load(config_path)
    assert cfg.chart.massive_enabled
    assert jobtimes.chart_feed_credential_variables(cfg) == (cfg.massive.api_key_variable,)
    env = cfg.connection
    assert not {env.app_key_variable, env.app_secret_variable, env.account_variable,
                env.access_token_variable} & set(
        jobtimes.chart_feed_credential_variables(cfg))
    bad = replace(cfg, massive=replace(cfg.massive, api_key_variable="K; id"))
    with pytest.raises(config_module.ConfigError, match="shell variable name"):
        jobtimes.chart_feed_credential_variables(bad)
    off = replace(cfg, chart=replace(cfg.chart, massive_enabled=False))
    assert jobtimes.chart_feed_credential_variables(off) == ()


def test_the_nightly_fetch_reads_the_massive_key_only(config_path):
    from dataclasses import replace

    cfg = config_module.load(config_path)
    assert jobtimes.nightly_credential_variables(cfg) == (cfg.massive.api_key_variable,)
    env = cfg.connection
    for bad, match in ((env.app_key_variable, "broker credential"),
                       (env.access_token_variable, "broker credential"),
                       ("KEY; id", "shell variable name")):
        changed = replace(cfg, massive=replace(cfg.massive, api_key_variable=bad))
        with pytest.raises(config_module.ConfigError, match=match):
            jobtimes.nightly_credential_variables(changed)


def test_start_grace_must_cover_the_token_wait(config_path):
    text = re.sub(r"(?m)^watchdog_start_grace_seconds = .*$", "watchdog_start_grace_seconds = 300",
                  config_path.read_text("utf-8"))
    config_path.write_text(text, "utf-8")
    with pytest.raises(config_module.ConfigError, match="watchdog_start_grace_seconds"):
        jobtimes.check_timings(config_module.load(config_path))



def test_the_watchdog_bounds_follow_the_days_last_window(config_path):
    from dataclasses import replace

    from tickr.runtime.jobtimes import check_timings, flattening_windows

    base = config_module.load(config_path)
    cfg = replace(base, session=replace(base.session, premarket_enabled=True,
                                        postmarket_enabled=True, carry_across_sessions=True,
                                        postmarket_last_entry_minutes_before_close=60,
                                        postmarket_flatten_minutes_before_close=30))
    assert flattening_windows(cfg.session) == ((
        "post-market", cfg.session.postmarket_last_entry_minutes_before_close,
        cfg.session.postmarket_flatten_minutes_before_close),)
    regular = replace(cfg.session, premarket_enabled=False, postmarket_enabled=False)
    assert flattening_windows(regular) == ((
        "regular", cfg.session.last_entry_minutes_before_close,
        cfg.session.flatten_minutes_before_close),)
    split = replace(cfg.session, carry_across_sessions=False)
    assert [name for name, _, _ in flattening_windows(split)] == [
        "pre-market", "regular", "post-market"]
    # A restart lead that fits the post-market's 30-minute gap but not the regular 10 minutes.
    late = replace(cfg, runtime=replace(cfg.runtime, watchdog_restart_before_flatten_seconds=900))
    check_timings(late)
    with pytest.raises(config_module.ConfigError, match="regular last-entry-to-flatten"):
        check_timings(replace(late, session=regular))


def test_the_regular_flatten_bounds_hold_while_its_trades_carry_on(config_path):
    from dataclasses import replace

    base = config_module.load(config_path)
    carried = replace(base.session, premarket_enabled=True, postmarket_enabled=True,
                      carry_across_sessions=True)
    cutoff_minutes = base.session.close_order_cutoff_seconds // 60
    short = replace(carried, flatten_minutes_before_close=cutoff_minutes)
    with pytest.raises(config_module.ConfigError, match="close_order_cutoff_seconds"):
        jobtimes.check_timings(replace(base, session=short))
