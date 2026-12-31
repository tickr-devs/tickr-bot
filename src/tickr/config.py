"""Strict configuration loader and the trading gate.

- Unknown or missing keys refuse to load (ConfigError).
- Every key in a TOML file must carry a comment (`uncommented_keys`), enforced by tests.
- Environments are plain config tables with identical keys; code never branches on their names.
- `trading_gate` is the single place that decides whether trading requests may be sent.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tomllib
import warnings
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, get_type_hints

from tickr import overrides, settings_schema

HISTORY_ROUTE = "/trading/orders/historical-orders/list"
SECONDS_PER_MINUTE = 60
PERCENT_WHOLE = 100  # unit factor: a whole in percent
MAX_NICE = 19  # the last place of a Unix process priority
# One folder name: no separator, no "..", never absolute (keeps a cache inside [run] data_dir).
PLAIN_FOLDER = re.compile(r"^[A-Za-z0-9_-]+$")
# The [environments.*] keys that each name a file of that environment's own in the data folder.
ENVIRONMENT_FILES = ("account_choice_file", "account_handle_key_file", "runs_database_file")
PLAIN_FILE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9]+$")  # one file name, no folder


class ConfigError(ValueError):
    """The configuration is invalid; the bot must not start."""


class RenamedKeyWarning(UserWarning):
    """A config key was read under its old name; rename it in `config/bot.toml`."""


# Keys renamed after release: (section, old name) -> new name. An old local
# `config/bot.toml` keeps loading with a warning; giving both names is refused. Display keys
# only: a renamed risk or order number stays a loud refusal. Drop an entry once the owner's
# file uses the new name.
RENAMED_KEYS: dict[tuple[str, str], str] = {
    ("api", "watching_check_decimal_places"): "check_decimal_places",
}


def apply_renamed_keys(name: str, table: Any, found: list[str]) -> Any:
    """Return `table` with old key names moved to their new names. Each rename is appended to
    `found` as `[section] old -> new` and warned about; giving both names is refused."""
    if not isinstance(table, dict):
        return table
    table = dict(table)
    for (section, old), new in RENAMED_KEYS.items():
        if section != name or old not in table:
            continue
        if new in table:
            raise ConfigError(f"[{name}] has both {old} (old name) and {new}; keep only {new}")
        rename = f"[{name}] {old} -> {new}"
        warnings.warn(f"old config key name {rename}: rename it in config/bot.toml",
                      RenamedKeyWarning, stacklevel=2)
        found.append(rename)
        table[new] = table.pop(old)
    return table


@dataclass(frozen=True)
class RunConfig:
    environment: str
    data_dir: str
    database_busy_timeout_seconds: Decimal
    code_version_timeout_seconds: Decimal
    backups_dir: str
    backup_retry_seconds: Decimal
    maintain_keep_sessions: int
    maintain_archive_max_age_days: int
    diagnostics_days: int
    diagnostics_logs_dir: str


@dataclass(frozen=True)
class StrategySelection:
    active: str
    observers: tuple[str, ...]
    extended_hours_strategies: tuple[str, ...]


@dataclass(frozen=True)
class RiskConfig:
    planned_loss_usd: Decimal
    position_notional_cap_usd: Decimal
    max_daily_loss_usd: Decimal
    min_daily_room_usd: Decimal
    buying_power_max_age_seconds: Decimal
    max_open_positions: int
    max_working_entries: int
    max_quote_age_seconds: Decimal
    max_clock_skew_seconds: Decimal
    max_entry_rest_bars: int
    max_weekly_loss_usd: Decimal
    """0 = the weekly loss ceiling is off (backlog T11)."""
    stop_out_streak_limit: int
    """0 = the stop-out streak lock is off (backlog T11)."""
    planned_loss_percent: Decimal
    position_notional_cap_percent: Decimal
    max_daily_loss_percent: Decimal


@dataclass(frozen=True)
class SessionConfig:
    timezone: str
    calendar_file: str
    last_entry_minutes_before_close: int
    flatten_minutes_before_close: int
    flatten_grace_seconds: Decimal
    close_order_cutoff_seconds: Decimal
    half_days_enabled: bool
    carry_across_sessions: bool
    premarket_enabled: bool
    premarket_first_entry_minutes_after_open: int
    premarket_last_entry_minutes_before_close: int
    premarket_flatten_minutes_before_close: int
    premarket_size_fraction: Decimal
    postmarket_enabled: bool
    postmarket_first_entry_minutes_after_open: int
    postmarket_last_entry_minutes_before_close: int
    postmarket_flatten_minutes_before_close: int
    postmarket_size_fraction: Decimal
    premarket_max_quote_age_seconds: Decimal
    postmarket_max_quote_age_seconds: Decimal
    premarket_max_spread_ratio: Decimal
    postmarket_max_spread_ratio: Decimal
    extended_stop_confirm_checks: int
    extended_stop_trails: bool
    extended_watch_max_gap_seconds: Decimal
    handover_max_unwatched_seconds: Decimal
    extended_blind_seconds: Decimal
    extended_stream_down_blind_seconds: Decimal
    extended_liveness_seconds: Decimal
    extended_exit_max_spread_ratio: Decimal
    watch_prints_max: int
    extended_exit_offset_percent: Decimal
    extended_exit_offset_step_percent: Decimal
    extended_exit_max_offset_percent: Decimal
    extended_exit_reprice_seconds: Decimal
    extended_exit_slow_after_attempts: int
    extended_exit_slow_seconds: Decimal
    regular_stop_trails: bool
    regular_trail_min_step_percent: Decimal
    regular_trail_min_interval_seconds: Decimal
    regular_trail_replaces_per_minute: int
    regular_trail_confirm_seconds: Decimal
    regular_trail_escalate_seconds: Decimal
    regular_trail_max_spread_ratio: Decimal


@dataclass(frozen=True)
class OrdersConfig:
    client_order_id_prefix: str
    probe_client_order_id_prefix: str
    detail_poll_seconds: Decimal
    stop_retry_attempts: int
    stops_refused_trades_limit: int
    stop_retry_spacing_seconds: Decimal
    detail_reads_per_step: int
    cancel_retry_attempts: int
    cancel_retry_spacing_seconds: Decimal
    cancel_not_sent_alert_seconds: Decimal
    max_unprotected_seconds: Decimal
    max_stops_per_trade: int
    stop_split_tick_share: Decimal
    history_fill_poll_seconds: Decimal
    detail_unreadable_seconds: Decimal
    max_exit_seconds: Decimal
    shutdown_deadline_seconds: Decimal
    reconcile_interval_seconds: Decimal
    broker_read_max_age_seconds: Decimal
    unknown_absent_reads: int
    stop_held_proof_seconds: Decimal
    reconcile_proof_seconds: Decimal
    reconcile_max_gap_seconds: Decimal
    balance_read_seconds: Decimal
    fees_unknown_alert_seconds: Decimal
    trade_event_wakes: bool
    event_wake_connect_seconds: Decimal
    event_wake_reconnect_seconds: Decimal
    event_wake_head_start_seconds: Decimal


@dataclass(frozen=True)
class ProbeConfig:
    """`[probe]`: settings shared by the probes (`evidence_dir`) and the Massive overnight probe
    (`prev_day_*`, tickr.model.prevday_probe)."""

    evidence_dir: str
    prev_day_window_start: str
    prev_day_window_end: str
    prev_day_poll_seconds: int
    prev_day_tick_prefixes: tuple[str, ...]


@dataclass(frozen=True)
class WebullProbeConfig:
    """`[brokers.webull.probe]`: the Webull probes (tickr probe-*, tickr trade): measurements of
    the broker, never part of trading."""

    quantity: int
    max_price_usd: Decimal
    stop_percent_below_fill: Decimal
    max_loss_usd: Decimal
    window_start: str
    window_end: str
    entry_wait_seconds: int
    hold_seconds: int
    replace_max_move_usd: Decimal
    replace_observe_seconds: int
    extended_end_margin_minutes: int
    extended_max_quote_age_seconds: Decimal
    extended_far_stop_percent: Decimal
    extended_stop_limit_percent: Decimal
    extended_observe_seconds: int
    extended_trigger_seconds: int
    extended_close_percent: Decimal
    extended_position_agree_seconds: int
    attached_far_percent: Decimal
    attached_observe_seconds: int
    attached_stop_wait_seconds: int
    trailing_wide_percent: Decimal
    trailing_tight_percents: tuple[Decimal, ...]
    trailing_amount_steps_usd: tuple[Decimal, ...]
    trailing_observe_seconds: int
    trailing_trigger_seconds: int
    trailing_close_percent: Decimal
    trailing_unit_factor: Decimal
    history_wait_seconds: int
    listing_stops: int
    listing_far_percent: Decimal
    listing_wait_seconds: int
    history_max_pages: int
    paging_orders: int
    paging_far_percent: Decimal
    paging_send_interval_seconds: int
    open_orders_paging_orders: int
    open_orders_end_margin_minutes: int
    trade_events_minutes: int
    trade_events_reconnect_seconds: int


@dataclass(frozen=True)
class BrokerProfileConfig:
    """`[brokers.<name>]`: the facts of one broker that the engine, the order ids and the
    start-time checks depend on (each proven by a probe); an environment names its broker in
    `[environments.*] broker`."""

    display_name: str
    client_order_id_max_length: int
    open_orders_per_read: int
    history_fill_max_pages: int
    stop_listing_polls: int
    row_price_step: Decimal
    refuses_identical_stops: bool
    replaces_stops: bool


@dataclass(frozen=True)
class ApiConfig:
    host: str
    port: int
    allowed_hosts: tuple[str, ...]
    remote_hosts_file: str
    remote_port: int
    remote_token_hash_file: str
    remote_devices_file: str
    remote_simulator_token_hash_file: str
    remote_simulator_token_file: str
    remote_token_bytes: int
    remote_pairing_file: str
    remote_pairing_code_file: str
    remote_pairing_code_ttl_seconds: int
    remote_auth_trusted_proxy: str
    remote_auth_window_seconds: int
    remote_auth_failures: int
    remote_pair_window_seconds: int
    remote_pair_failures: int
    remote_signin_accounts: tuple[str, ...]
    remote_signin_key_file: str
    remote_signin_issuer: str
    remote_signin_audience: str
    remote_signin_scope: str
    remote_signin_clients: tuple[str, ...]
    remote_signin_max_lifetime_seconds: int
    remote_signin_clock_skew_seconds: int
    remote_signin_used_file: str
    remote_signin_require_version: bool
    remote_revocation_file: str
    revoke_port: int
    revoke_token_hash_file: str
    revoke_pull_url: str
    revoke_pull_token_file: str
    revoke_pull_seconds: int
    revoke_pull_timeout_seconds: int
    revoke_pull_max_bytes: int
    revoke_pull_alert_seconds: int
    auth_sync_enabled: bool
    auth_sync_checkpoint_file: str
    auth_sync_max_age_seconds: int
    auth_sync_live_max_age_seconds: int
    auth_sync_socket: str
    auth_sync_uid: int
    auth_sync_timeout_seconds: int
    auth_sync_max_snapshot_bytes: int
    auth_sync_poll_seconds: int
    auth_sync_enroll_socket: str
    auth_sync_deployment: str
    auth_sync_recipient: str
    auth_sync_host_dir: str
    web_session_enabled: bool
    web_origin: str
    web_signin_audience: str
    web_signin_clients: tuple[str, ...]
    web_signin_issuer: str
    web_signin_key_file: str
    web_signin_require_version: bool
    web_cookie_name: str
    web_idle_seconds: int
    web_absolute_seconds: int
    web_activity_write_seconds: int
    web_cors_max_age_seconds: int
    web_read_routes: tuple[str, ...]
    web_broker_keys_enabled: bool
    web_places_proof_audience: str
    web_places_proof_max_seconds: int
    devices_enabled: bool
    onboarding_file: str
    account_recovery_file: str
    device_sign_out_limit: int
    device_sign_out_window_seconds: int
    device_addresses_enabled: bool
    device_places_file: str
    device_places_attribution: str
    remote_access_token_seconds: int
    remote_refresh_token_seconds: int
    remote_session_max_seconds: int
    bound_sessions_enabled: bool
    bound_session_origin: str
    bound_session_nonce_seconds: int
    bound_session_alert_seconds: int
    remote_auth_max_addresses: int
    remote_auth_ipv6_prefix_length: int
    app_min_build_ios: int
    step_up_challenge_seconds: int
    step_up_challenge_bytes: int
    step_up_max_open_challenges: int
    step_up_ios_app_ids: tuple[str, ...]
    step_up_mac_app_ids: tuple[str, ...]
    step_up_attest_environments: tuple[str, ...]
    step_up_attested_only: bool
    signin_max_request_bytes: int
    app_min_build_macos: int
    demo_port: int
    status_file: str
    account_file: str
    broker_accounts_file: str  # broker-accounts-v1, relative to data_dir
    broker_file: str  # broker-v1, relative to data_dir
    account_stale_seconds: Decimal
    commands_dir: str
    status_stale_seconds: Decimal
    broker_read_warn_seconds: Decimal
    live_quote_max_age_seconds: Decimal
    quotes_file: str
    quotes_write_seconds: Decimal
    quotes_poll_seconds: Decimal
    poll_seconds: Decimal
    max_request_body_bytes: int
    request_timeout_seconds: Decimal
    live_max_sockets: int
    live_max_sockets_per_device: int
    live_beat_seconds: Decimal
    live_silent_seconds: Decimal
    live_auth_recheck_seconds: Decimal
    live_read_workers: int
    live_fast_read_workers: int
    live_max_frame_bytes: int
    live_max_watches: int
    live_frames_per_minute: int
    live_send_timeout_seconds: Decimal
    live_fast_watch_paths: tuple[str, ...]
    live_fast_watch_seconds: Decimal
    live_watch_seconds: Decimal
    max_pending_commands: int
    command_max_age_seconds: Decimal
    status_recent_commands: int
    idempotency_key_ttl_seconds: int
    replay_settings_file: str
    settings_schema_file: str
    settings_history_file: str
    settings_overrides_file: str
    observer_trades_max_rows: int
    journal_rows: int
    start_bot_command: tuple[str, ...]
    start_bot_timeout_seconds: Decimal
    advisor_runs: int
    watching_closeness_decimal_places: int
    check_decimal_places: int
    flow_change_pct_decimal_places: int
    performance_max_range_days: int
    performance_decimal_places: int
    price_after_minutes: tuple[int, ...]
    after_r_decimal_places: int
    lab_replay_sessions: int
    lab_replay_data_dir: str
    lab_replay_results_dir: str
    lab_replay_niceness: int
    lab_replay_outside_session_only: bool
    trade_whatif_outside_session_only: bool
    next_session_search_days: int
    training_progress_file: str
    settled_cache_dir: str
    settled_memory_days: int
    settled_disk_days: int
    past_day_build_timeout_seconds: int
    readiness_clean_days: int


@dataclass(frozen=True)
class MarketDataConfig:
    discovery_interval_seconds: Decimal
    allowed_exchanges: tuple[str, ...]
    allowed_currencies: tuple[str, ...]
    allowed_security_types: tuple[str, ...]
    discovery_first_book_wait_seconds: Decimal
    discovery_first_book_poll_seconds: Decimal
    symbols_per_pass: int
    bars_per_symbol: int
    history_max_lookback_days: int
    history_sessions: int
    history_memory_symbols: int
    refused_symbol_recheck_seconds: Decimal
    failure_detail_max_chars: int
    history_dir: str
    history_cache_max_age_days: int
    history_preload_minutes_before_open: int
    screener_record_seconds: Decimal
    history_preload_retry_seconds: Decimal
    stream_ticks_enabled: bool
    stream_ticks_buffer: int
    quiet_after_seconds: Decimal
    capture_dir: str


@dataclass(frozen=True)
class ChartConfig:
    massive_enabled: bool
    read_timeout_seconds: int
    bars_per_request: int
    live_ttl_seconds: Decimal
    closed_day_settle_seconds: Decimal
    cache_dir: str
    cache_max_age_days: int
    session_lookback_days: int
    feed_dir: str
    feed_poll_seconds: Decimal
    feed_answer_timeout_seconds: Decimal
    daily_reach_slack_days: int
    live_dir: str
    live_write_seconds: Decimal
    live_want_seconds: Decimal
    live_max_symbols: int
    live_closed_minutes: int
    live_stale_seconds: Decimal
    live_max_lag_seconds: Decimal


@dataclass(frozen=True)
class ObserversConfig:
    strategy_modules: tuple[str, ...]
    max_observers: int
    max_evaluation_seconds: Decimal
    max_slow_evaluations_in_row: int
    queue_size: int
    watching_seconds: Decimal
    decisions_dir: str
    forget_symbol_seconds: Decimal
    history_sends_per_pass: int


@dataclass(frozen=True)
class AdvisorConfig:
    api_key_variable: str
    model: str
    effort: str
    max_output_tokens: int
    request_timeout_seconds: int
    min_days: int
    max_changes: int
    max_evidence_bytes: int
    proposals_dir: str
    backtest_min_fitting_trades: int
    backtest_price_edges_usd: tuple[Decimal, ...]
    backtest_stop_distance_edges_percent: tuple[Decimal, ...]
    backtest_excursion_edges_r: tuple[Decimal, ...]


@dataclass(frozen=True)
class ModelConfig:
    enabled: bool
    bundles_dir: str
    bundle: str
    exit_bundle: str
    tick_groups: int
    live_marker_quote: bool
    live_wait_after_minute_seconds: str
    live_table_workers: int
    tick_enter_symbols: int
    follow_ahead_rank: int
    backfill_workers: int
    backfill_wait_seconds: Decimal
    backfill_look_seconds: Decimal
    stream_gap_hold_seconds: Decimal
    history_step_seconds: Decimal
    relay_max_waiting_bytes: int
    process_lead_minutes: int
    process_nice: int
    live_tick_dir: str
    relay_mark_seconds: Decimal

    @property
    def version(self) -> str:
        """The version the model's decisions carry: both bundles' names."""
        return f"{self.bundle}+{self.exit_bundle}"


@dataclass(frozen=True)
class SizingConfig:
    by_confidence: bool
    min_usd: Decimal
    max_usd: Decimal


@dataclass(frozen=True)
class ParityConfig:
    disk_reserve_gb: int
    memory_reserve_gb: int
    duckdb_memory_gb: int
    probe_rows: int
    disk_poll_seconds: Decimal
    engine_diagnostics: tuple[str, ...]


@dataclass(frozen=True)
class MassiveConfig:
    api_host: str
    stream_host: str
    stream_path: str
    files_host: str
    files_bucket: str
    files_region: str
    minute_aggs_prefix: str
    api_key_variable: str
    files_key_id_variable: str
    files_secret_variable: str
    history_dir: str
    stock_types: tuple[str, ...]
    http_timeout_seconds: int
    page_limit: int
    max_pages: int
    stream_max_message_bytes: int
    stream_reconnect_seconds: Decimal
    stream_release_pause_seconds: Decimal
    stream_refused_retry_seconds: Decimal
    stream_refused_retry_max_seconds: Decimal
    bars_backfill_settle_seconds: Decimal
    bars_before_lookback_days: int
    rest_read_workers: int
    bars_lane_lag_seconds: Decimal
    bars_stale_seconds: Decimal
    calendar_lookback_days: int
    revision_poll_enabled: bool
    revision_store_dir: str
    revision_poll_overlap_seconds: int
    tick_subscription: str
    tick_page_limit: int
    massive_news_path: str
    benzinga_news_path: str
    benzinga_earnings_path: str
    news_probe_poll_seconds: int
    news_probe_news_lookback_seconds: int
    news_probe_earnings_lookback_days: int
    news_probe_dir: str
    arrival_dir: str
    arrival_log_enabled: bool
    arrival_flush_seconds: Decimal
    arrival_loop_seconds: Decimal
    arrival_tail_seconds: int
    arrival_report_points_seconds: tuple[Decimal, ...]
    stream_day_dir: str
    revision_report_quantiles: tuple[Decimal, ...]
    security_types_dir: str
    profile_cache_dir: str
    profile_security_types: dict[str, str]
    profile_unknown_refresh_seconds: Decimal
    lists_size: int
    lists_load_retry_seconds: Decimal
    snapshot_path: str
    last_quote_path: str
    previous_closes_file: str
    discovery_follow_max_lag_seconds: Decimal
    stream_stats_log_seconds: Decimal
    stream_lag_down_seconds: Decimal
    stream_silent_seconds: Decimal
    watch_rest_workers: int
    watch_rest_retry_seconds: Decimal
    watch_rest_timeout_seconds: int
    unfollow_after_seconds: Decimal
    grouped_daily_path: str
    previous_closes_workers: int
    previous_closes_read_attempts: int
    previous_closes_resend_seconds: Decimal


@dataclass(frozen=True)
class RuntimeConfig:
    min_free_disk_mb: int
    disk_clear_free_mb: int
    disk_warn_free_mb: int
    supervisor_poll_seconds: Decimal
    bot_exit_timeout_seconds: int
    api_memory_limit_mb: int
    authorization_host_dir: str
    stop_alert_after_seconds: int
    preflight_start_local: str
    bot_start_local: str
    launch_weekdays: tuple[int, ...]
    watchdog_start_local: str
    operator_hold_reminder_local: str
    blocked_addresses_summary_local: str
    nightly_fetch_start_local: str
    nightly_fetch_out: str
    nightly_fetch_seed: str
    watchdog_after_flatten_seconds: int
    watchdog_before_close_seconds: int
    watchdog_bot_check_seconds: int
    watchdog_status_stale_seconds: int
    watchdog_journal_file: str
    watchdog_state_file: str
    watchdog_running_file: str
    watchdog_start_grace_seconds: int
    watchdog_restart_before_flatten_seconds: int
    watchdog_restart_command: tuple[str, ...]
    watchdog_restart_timeout_seconds: int
    watchdog_restart_file: str
    watchdog_entry_restart_file: str
    watchdog_extended_restart_file: str
    server_restart_request_file: str
    server_start_request_file: str
    evaluation_budget_seconds: Decimal
    evaluation_slice_seconds: Decimal
    discovery_stop_seconds: Decimal
    stop_marker_file: str
    preflight_result_file: str
    run_facts_file: str


MAIN_CHANNELS = ("telegram", "push")  # [alerts] main_channel, as named in runtime.alerts


@dataclass(frozen=True)
class AlertsConfig:
    dedupe_window_seconds: Decimal
    notification_timeout_seconds: Decimal
    fence_alert_after_seconds: Decimal
    feed_file: str
    routing_file: str
    main_channel: str  # one of MAIN_CHANNELS: the bot does not start without it
    bot_token_variable: str
    chat_id_variable: str
    telegram_host: str
    push_tokens_file: str
    apns_key_id_variable: str
    apns_team_id_variable: str
    apns_key_variable: str
    apns_hosts: dict[str, str]
    apns_channel_hosts: dict[str, str]
    apns_topics: tuple[str, ...]
    apns_token_lifetime_seconds: int


# The two APNs priorities a Live Activity push may carry (Apple: 10 = at once, 5 = when the
# device's budget allows); protocol constants.
APNS_PRIORITIES = (5, 10)


@dataclass(frozen=True)
class LiveActivityConfig:
    enabled: bool
    app_bundle_id: str
    attributes_type: str
    pnl_refresh_seconds: int
    keepalive_seconds: int
    routine_priority: int
    stale_after_seconds: int
    end_linger_seconds: int
    restart_after_seconds: int
    all_day: bool
    renew_after_seconds: int
    channels: bool
    channel_delete_after_seconds: int
    state_file: str
    test_seconds: int
    test_updates: int
    probe_intervals_seconds: tuple[int, ...]
    probe_pushes: int
    start_alert_title: str
    start_alert_body: str


@dataclass(frozen=True)
class OffsiteAlarmConfig:
    enabled: bool
    file: str
    refresh_seconds: int
    push_title: str
    push_body: str
    telegram_text: str


@dataclass(frozen=True)
class LiveConfig:
    """`[live]`: the owner's switch for an environment that requires owner authorization
    (docs/live-control.md)."""

    store_file: str
    record_keep_days: int
    holding_max_age_seconds: int
    absent_after_request_times: int
    environment_file: str
    follow_seconds: int
    confirm_seconds: int


@dataclass(frozen=True)
class BrokerKeysConfig:
    """`[broker_keys]`: broker keys entered on the site (docs/broker-keys.md): the credentials
    worker, and the folders the bot shares with it. An environment takes part when its
    `credential_state_file` is named."""

    grant_key_file: str
    grant_audience: str
    grant_max_lifetime_seconds: int
    read_grant_max_lifetime_seconds: int
    private_key_variable: str
    data_key_variable: str
    digest_key_variable: str
    socket_dir: str
    worker_uid: int
    relay_timeout_seconds: int
    reader_uid: int
    answer_timeout_seconds: int
    socket_backlog: int
    max_request_bytes: int
    store_dir: str
    state_dir: str
    handover_dir: str
    report_dir: str
    loop_seconds: int
    approve_seconds: int
    choose_seconds: int
    handle_bytes: int
    shown_digits: int
    report_max_age_seconds: int


@dataclass(frozen=True)
class EnvironmentConfig:
    """`[environments.<name>]`: what an environment is, whatever its broker: the broker it
    trades with, the trading gate and the broker keys entered on the site. How the adapter
    connects there lives under the broker (`[brokers.webull.<name>]`)."""

    broker: str
    trading_enabled: bool
    requires_owner_authorization: bool
    authorization_file: str
    # Broker keys entered on the site (docs/api.md "Broker keys"): the state file the credentials
    # worker writes, an absolute path directly in [broker_keys] state_dir; "" = the keys come
    # from the env file alone and no generation is checked.
    credential_state_file: str
    # Name of the env variable holding the credential generation this process was started with
    # (a counter, not a credential); read by the trading gate when credential_state_file is set.
    generation_variable: str
    # The broker account the operator chose in the app (broker/choice.py): a keyed digest of
    # it, never its id, relative to [run] data_dir; written by the bot, read at its start.
    account_choice_file: str
    # This bot's random key the account digests are keyed by (broker/choice.py), relative to
    # [run] data_dir; made once by the broker adapter at the start.
    account_handle_key_file: str
    # The environment's own database (runs, trades, journal), relative to [run] data_dir: runs of
    # two environments never share one.
    runs_database_file: str


@dataclass(frozen=True)
class WebullConnectionConfig:
    """`[brokers.webull.<environment>]`: how the Webull adapter connects in one environment."""

    http_host: str
    http_port: int
    events_host: str
    events_port: int
    app_key_variable: str
    app_secret_variable: str
    account_variable: str
    access_token_variable: str
    token_dir: str
    requests_per_route_per_minute: int
    rate_limit_cooldown_seconds: Decimal
    region_id: str
    http_connect_timeout_seconds: int
    http_read_timeout_seconds: int
    token_check_duration_seconds: int
    token_check_interval_seconds: int
    follow_account_class: bool
    account_relist_seconds: int
    open_orders_max_pages: int
    history_max_pages: int
    cash_activities_max_pages: int
    route_limits: dict[str, tuple[int, Decimal]]

    @property
    def hosts(self) -> frozenset[str]:
        """Every host this environment may contact (the outbound allowlist)."""
        return frozenset({self.http_host, self.events_host})


@dataclass(frozen=True)
class Config:
    run: RunConfig
    strategy: StrategySelection
    risk: RiskConfig
    session: SessionConfig
    orders: OrdersConfig
    probe: ProbeConfig
    webull_probe: WebullProbeConfig
    api: ApiConfig
    runtime: RuntimeConfig
    alerts: AlertsConfig
    live_activity: LiveActivityConfig
    offsite_alarm: OffsiteAlarmConfig
    market_data: MarketDataConfig
    chart: ChartConfig
    observers: ObserversConfig
    advisor: AdvisorConfig
    model: ModelConfig
    confidence_sizing: SizingConfig
    massive: MassiveConfig
    parity: ParityConfig
    broker_keys: BrokerKeysConfig
    live: LiveConfig
    environments: dict[str, EnvironmentConfig]
    brokers: dict[str, BrokerProfileConfig]
    webull_connections: dict[str, WebullConnectionConfig]  # by environment name
    root: Path
    digest: str
    text: bytes = field(repr=False)  # what `digest` is the SHA-256 of
    default_environment: str  # the text's [run] environment; `run.environment` is the one in use
    # Old key names read under their new names (`[section] old -> new`); preflight reports them.
    renamed_keys: tuple[str, ...] = ()

    @property
    def environment_name(self) -> str:
        return self.run.environment

    @property
    def environment(self) -> EnvironmentConfig:
        return self.environments[self.run.environment]

    @property
    def database(self) -> Path:
        """The active environment's database."""
        return self.root / self.run.data_dir / self.environment.runs_database_file

    @property
    def broker(self) -> BrokerProfileConfig:
        """The profile of the broker the active environment trades with."""
        return self.brokers[self.environment.broker]

    @property
    def connection(self) -> WebullConnectionConfig:
        """How the Webull adapter connects in the active environment."""
        return self.webull_connections[self.run.environment]


_SECTIONS: dict[str, type] = {
    "run": RunConfig,
    "strategy": StrategySelection,
    "risk": RiskConfig,
    "session": SessionConfig,
    "orders": OrdersConfig,
    "probe": ProbeConfig,
    "api": ApiConfig,
    "runtime": RuntimeConfig,
    "alerts": AlertsConfig,
    "live_activity": LiveActivityConfig,
    "offsite_alarm": OffsiteAlarmConfig,
    "market_data": MarketDataConfig,
    "chart": ChartConfig,
    "observers": ObserversConfig,
    "advisor": AdvisorConfig,
    "model": ModelConfig,
    "confidence_sizing": SizingConfig,
    "massive": MassiveConfig,
    "parity": ParityConfig,
    "broker_keys": BrokerKeysConfig,
    "live": LiveConfig,
}


def _coerce(where: str, value: Any, target: Any) -> Any:
    if target is bool:
        if not isinstance(value, bool):
            raise ConfigError(f"{where}: expected true/false, got {value!r}")
        return value
    if target is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{where}: expected an integer, got {value!r}")
        return value
    if target is Decimal:
        if (isinstance(value, bool) or not isinstance(value, int | float)
                or not math.isfinite(value)):
            raise ConfigError(f"{where}: expected a finite number, got {value!r}")
        return Decimal(str(value))
    if target is str:
        if not isinstance(value, str):
            raise ConfigError(f"{where}: expected a string, got {value!r}")
        return value
    if target == tuple[int, ...]:
        if not isinstance(value, list) or not all(
                isinstance(v, int) and not isinstance(v, bool) for v in value):
            raise ConfigError(f"{where}: expected a list of integers, got {value!r}")
        return tuple(value)
    if target == tuple[Decimal, ...]:
        if not isinstance(value, list) or not value or not all(
                isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)
                for v in value):
            raise ConfigError(f"{where}: expected a non-empty list of finite numbers, got "
                              f"{value!r}")
        numbers = tuple(Decimal(str(v)) for v in value)
        if any(b <= a for a, b in zip(numbers, numbers[1:], strict=False)):
            raise ConfigError(f"{where}: expected strictly increasing numbers, got {value!r}")
        return numbers
    if target == tuple[str, ...]:
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConfigError(f"{where}: expected a list of strings, got {value!r}")
        return tuple(value)
    if target == dict[str, str]:
        if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
            raise ConfigError(f"{where}: expected a table of strings, got {value!r}")
        return dict(value)
    if target == dict[str, tuple[int, Decimal]]:
        if not isinstance(value, dict):
            raise ConfigError(f"{where}: expected a table of route limits, got {value!r}")
        limits: dict[str, tuple[int, Decimal]] = {}
        for route, pair in value.items():
            if (not isinstance(pair, list) or len(pair) != 2
                    or isinstance(pair[0], bool) or not isinstance(pair[0], int)
                    or isinstance(pair[1], bool) or not isinstance(pair[1], int | float)
                    or pair[0] <= 0 or pair[1] <= 0):
                raise ConfigError(
                    f"{where} {route!r}: expected [requests > 0, window seconds > 0], got {pair!r}")
            limits[route] = (pair[0], Decimal(str(pair[1])))
        return limits
    raise ConfigError(f"{where}: unsupported type {target!r}")  # pragma: no cover


def live_wait_seconds(model: ModelConfig) -> Decimal | None:
    """The measured wait after a minute's end before the live features close it, or None when
    the key is empty (not measured) or not a number of at least 0."""
    try:
        value = Decimal(model.live_wait_after_minute_seconds)
    except ArithmeticError:
        return None
    return value if value.is_finite() and value >= 0 else None


# What the model needs before it may decide; each is empty until it is chosen or measured.
MODEL_NEEDS = ("bundle", "exit_bundle", "live_wait_after_minute_seconds")


def check_model_switch(model: ModelConfig) -> None:
    """[model] enabled = true only with everything the model decides by: both bundles, the
    measured wait, and the marker quote its tick features were compared with. Nothing is decided by
    default. The levels are the bundles' own (tickr.model.rules)."""
    if not model.enabled:
        return
    missing = [key for key in MODEL_NEEDS if getattr(model, key) == ""]
    if missing or not model.live_marker_quote:
        raise ConfigError("[model] enabled cannot be true: " + ", ".join(
            [f"{key} is empty" for key in missing]
            + ([] if model.live_marker_quote else ["live_marker_quote is false"])))


# The probe settings of each broker the code has an adapter for (`[brokers.<name>.probe]`).
BROKER_PROBES: dict[str, type] = {"webull": WebullProbeConfig}


def build_brokers(raw: Any, environments: dict[str, EnvironmentConfig],
                  ) -> tuple[dict[str, BrokerProfileConfig], WebullProbeConfig,
                             dict[str, WebullConnectionConfig]]:
    """`[brokers.*]`: one profile per broker the code has an adapter for, each with its probe
    table and one connection table per environment that trades with it
    (`[brokers.<name>.<environment>]`). A broker without an adapter is refused, and so is a
    profile value no broker has, a missing connection table and one for no such environment."""
    if not isinstance(raw, dict) or not raw:
        raise ConfigError("[brokers] must define at least one broker")
    if unknown := sorted(set(raw) - set(BROKER_PROBES)):
        raise ConfigError(f"[brokers] has no adapter for: {', '.join(unknown)}")
    profiles: dict[str, BrokerProfileConfig] = {}
    probes: dict[str, Any] = {}
    connections: dict[str, WebullConnectionConfig] = {}
    for name, table in raw.items():
        if not isinstance(table, dict):
            raise ConfigError(f"[brokers.{name}] must be a table")
        rest = dict(table)
        probes[name] = build_section(f"brokers.{name}.probe", rest.pop("probe", None),
                                     BROKER_PROBES[name])
        for env_name, env in environments.items():
            if env.broker != name:
                continue
            if env_name not in rest:
                raise ConfigError(f"[brokers.{name}.{env_name}] is missing: "
                                  f"[environments.{env_name}] trades with {name}")
            connections[env_name] = build_section(f"brokers.{name}.{env_name}",
                                                  rest.pop(env_name), WebullConnectionConfig)
            if connections[env_name].account_relist_seconds < 1:
                raise ConfigError(f"[brokers.{name}.{env_name}] account_relist_seconds must "
                                  "be at least 1")
        if stray := sorted(k for k in rest if isinstance(rest[k], dict)):
            raise ConfigError(f"[brokers.{name}] has tables for no environment trading with "
                              f"it: {', '.join(stray)}")
        profile: BrokerProfileConfig = build_section(f"brokers.{name}", rest, BrokerProfileConfig)
        if not profile.display_name.strip():
            raise ConfigError(f"[brokers.{name}] display_name must not be empty")
        if (profile.client_order_id_max_length < 1 or profile.open_orders_per_read < 1
                or profile.history_fill_max_pages < 1):
            raise ConfigError(f"[brokers.{name}] client_order_id_max_length, "
                              "open_orders_per_read and history_fill_max_pages must be at least 1")
        if profile.stop_listing_polls < 0:
            raise ConfigError(f"[brokers.{name}] stop_listing_polls must not be negative")
        step = profile.row_price_step.normalize()
        if not 0 < step <= 1 or step != Decimal(1).scaleb(step.as_tuple().exponent):
            raise ConfigError(f"[brokers.{name}] row_price_step must be a power of ten above 0 "
                              "and at most 1 (0.01: cents)")
        profiles[name] = profile
    # Webull is the one broker with an adapter, so it is always here.
    return profiles, probes["webull"], connections


def build_section(name: str, table: Any, cls: type) -> Any:
    """Build a frozen dataclass from a TOML table, refusing unknown and missing keys."""
    if not isinstance(table, dict):
        raise ConfigError(f"[{name}] must be a table")
    hints = get_type_hints(cls)
    expected = {f.name for f in fields(cls)}
    unknown = sorted(set(table) - expected)
    missing = sorted(expected - set(table))
    if unknown:
        raise ConfigError(f"[{name}] unknown keys: {', '.join(unknown)}")
    if missing:
        raise ConfigError(f"[{name}] missing keys: {', '.join(missing)}")
    values = {k: _coerce(f"[{name}] {k}", table[k], hints[k]) for k in expected}
    return cls(**values)



def check_broker_keys(keys: BrokerKeysConfig) -> None:
    """Refuse values the credentials worker or the API's way to it could not work with, whether
    or not they are on: a zero
    wait asks the broker without a pause, a zero report age reads every report as absent."""
    for name in ("grant_max_lifetime_seconds", "read_grant_max_lifetime_seconds",
                 "answer_timeout_seconds", "socket_backlog", "max_request_bytes",
                 "loop_seconds", "approve_seconds", "choose_seconds",
                 "handle_bytes", "shown_digits", "report_max_age_seconds",
                 "relay_timeout_seconds"):
        if getattr(keys, name) < 1:
            raise ConfigError(f"[broker_keys] {name} must be at least 1")
    if keys.report_max_age_seconds <= keys.loop_seconds:
        raise ConfigError("[broker_keys] report_max_age_seconds must be above loop_seconds")
    for name in ("reader_uid", "worker_uid"):
        if getattr(keys, name) < 1:
            raise ConfigError(f"[broker_keys] {name} must be an account other than root")
    for name in ("socket_dir", "store_dir", "state_dir", "handover_dir", "report_dir"):
        if not Path(getattr(keys, name)).is_absolute():
            raise ConfigError(f"[broker_keys] {name} must be an absolute path")
    variables = (keys.private_key_variable, keys.data_key_variable, keys.digest_key_variable)
    if not all(variables) or len(set(variables)) != len(variables):
        raise ConfigError("[broker_keys] private_key_variable, data_key_variable and "
                          "digest_key_variable must be three different names")


def check_key_states(environments: Mapping[str, EnvironmentConfig], keys: BrokerKeysConfig) -> None:
    """Refuse a key state outside the one folder the worker writes and the containers mount, or
    one file for two environments."""
    states = [Path(env.credential_state_file) for env in environments.values()
              if env.credential_state_file]
    if any(s.parent != Path(keys.state_dir) or s.name == ".." for s in states):
        raise ConfigError("[environments.*] credential_state_file must be a file directly in "
                          "[broker_keys] state_dir, an absolute path")
    if len(set(states)) != len(states):
        raise ConfigError("[environments.*] credential_state_file names one file twice")


EXTENDED_SESSIONS = ("premarket", "postmarket")


def check_extended_sessions(session: SessionConfig) -> None:
    """Refuse offsets or a size the extended windows could never use. Whether the offsets
    fit the day's session length is checked by `risk.timers.trading_windows`, which has the
    calendar."""
    for name in EXTENDED_SESSIONS:
        first = getattr(session, f"{name}_first_entry_minutes_after_open")
        last = getattr(session, f"{name}_last_entry_minutes_before_close")
        flatten = getattr(session, f"{name}_flatten_minutes_before_close")
        if not (first >= 0 and last > flatten > 0):
            raise ConfigError(f"[session] {name}: needs first_entry_minutes_after_open >= 0 and "
                              f"last_entry_minutes_before_close > "
                              f"flatten_minutes_before_close > 0")
        fraction = getattr(session, f"{name}_size_fraction")
        if not 0 < fraction <= 1:
            raise ConfigError(f"[session] {name}_size_fraction must be above 0 and at most 1")
        if getattr(session, f"{name}_max_quote_age_seconds") <= 0:
            raise ConfigError(f"[session] {name}_max_quote_age_seconds must be above 0")
        if not 0 < getattr(session, f"{name}_max_spread_ratio") < 1:
            raise ConfigError(f"[session] {name}_max_spread_ratio must be above 0 and below 1")
    if session.extended_stop_confirm_checks < 1:
        raise ConfigError("[session] extended_stop_confirm_checks must be at least 1")
    if not 0 < session.extended_watch_max_gap_seconds < session.extended_blind_seconds:
        raise ConfigError("[session] needs 0 < extended_watch_max_gap_seconds < "
                          "extended_blind_seconds")
    if not 0 < session.handover_max_unwatched_seconds:
        raise ConfigError("[session] handover_max_unwatched_seconds must be above 0")
    if not (0 < session.extended_exit_offset_percent <= session.extended_exit_max_offset_percent
            < 100):
        raise ConfigError("[session] needs 0 < extended_exit_offset_percent <= "
                          "extended_exit_max_offset_percent < 100")
    if session.extended_liveness_seconds <= 0:
        raise ConfigError("[session] extended_liveness_seconds must be above 0")
    if not (max(session.premarket_max_spread_ratio, session.postmarket_max_spread_ratio)
            <= session.extended_exit_max_spread_ratio < 1):
        raise ConfigError("[session] extended_exit_max_spread_ratio must be at least both "
                          "windows' max_spread_ratio and below 1")
    if session.watch_prints_max < 1:
        raise ConfigError("[session] watch_prints_max must be at least 1")
    if session.regular_trail_min_step_percent <= 0:
        raise ConfigError("[session] regular_trail_min_step_percent must be above 0")
    if session.regular_trail_min_interval_seconds <= 0:
        raise ConfigError("[session] regular_trail_min_interval_seconds must be above 0")
    if session.regular_trail_replaces_per_minute < 1:
        raise ConfigError("[session] regular_trail_replaces_per_minute must be at least 1")
    if session.regular_trail_confirm_seconds <= 0:
        raise ConfigError("[session] regular_trail_confirm_seconds must be above 0")
    if session.regular_trail_escalate_seconds <= session.regular_trail_confirm_seconds:
        raise ConfigError("[session] regular_trail_escalate_seconds must be above "
                          "regular_trail_confirm_seconds")
    if not 0 < session.regular_trail_max_spread_ratio < 1:
        raise ConfigError("[session] regular_trail_max_spread_ratio must be above 0 and below 1")
    if session.extended_stream_down_blind_seconds < session.extended_blind_seconds:
        raise ConfigError("[session] extended_stream_down_blind_seconds must be at least "
                          "extended_blind_seconds")
    if session.extended_exit_offset_step_percent < 0:
        raise ConfigError("[session] extended_exit_offset_step_percent must not be negative")
    if not 0 < session.extended_exit_reprice_seconds <= session.extended_exit_slow_seconds:
        raise ConfigError("[session] needs 0 < extended_exit_reprice_seconds <= "
                          "extended_exit_slow_seconds")
    if session.extended_exit_slow_after_attempts < 1:
        raise ConfigError("[session] extended_exit_slow_after_attempts must be at least 1")


def beside(config_path: Path, given: Path | None, name: str) -> Path:
    """The settings file `given` on the command line, else the file `name` in the folder of
    the bot config `config_path`. The settings files sit next to bot.toml (config/), so a tool
    started from any working folder (the server image runs its jobs in /app/data) finds the
    ones of the bot config it was given, never a file relative to where it was started."""
    return given if given is not None else config_path.parent / name


def load(path: Path | str, root: Path | str | None = None) -> Config:
    """Load and validate `config/bot.toml` with the owner's settings over it (`effective`).
    `root` is the repo root for relative paths."""
    path = Path(path)
    return loads(effective(path, root), path, root)


def effective(path: Path, root: Path | str | None = None) -> bytes:
    """The text of `path` with the settings changed from the apps over it (tickr.overrides):
    what the bot runs on, and what `Config.digest` is the SHA-256 of."""
    try:
        return overrides.Effective(root_of(path, root))(path)
    except overrides.OverridesRefused as exc:
        raise ConfigError(str(exc)) from exc


def root_of(path: Path, root: Path | str | None = None) -> Path:
    """The repo root for relative paths: `root`, else the parent of the config folder."""
    return Path(root) if root is not None else path.resolve().parent.parent


def environment_in_use(run: RunConfig, live: LiveConfig,
                       environments: Mapping[str, EnvironmentConfig], root: Path) -> str:
    """The environment to load: `[run] environment`, unless the running bot moved to another one
    when the owner turned Live on (`[live] environment_file`, runtime/live_switch.py). Only an
    environment that requires owner authorization can be named there, so the file opens nothing by
    itself: that one trades only with its authorization, its key and the Live switch."""
    try:
        found = (root / run.data_dir / live.environment_file).read_text("ascii").strip()
    except FileNotFoundError:
        return run.environment
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"[live] environment_file is unreadable ({type(exc).__name__})") from exc
    if found not in environments or not environments[found].requires_owner_authorization:
        raise ConfigError("[live] environment_file names no environment that requires owner "
                          "authorization")
    return found


def environment_moved(config: Config) -> bool:
    """Whether a start now would load another environment than this process runs. False when the
    file does not read: a start would not get further."""
    try:
        return environment_in_use(replace(config.run, environment=config.default_environment),
                                  config.live, config.environments, config.root) \
            != config.environment_name
    except ConfigError:
        return False


def loads(raw_bytes: bytes, path: Path, root: Path | str | None = None,
          environment: str | None = None) -> Config:
    """`load` on bytes already read by `effective` (one read, so the digest and the values come
    from the same bytes: the running bot's live protection check, runtime/liveprotection.py).
    `environment`: the one the process already runs; None: `environment_in_use`."""
    try:
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc

    expected_tables = set(_SECTIONS) | {"environments", "brokers"}
    unknown = sorted(set(data) - expected_tables)
    missing = sorted(expected_tables - set(data))
    if unknown:
        raise ConfigError(f"unknown sections: {', '.join(unknown)}")
    if missing:
        raise ConfigError(f"missing sections: {', '.join(missing)}")

    renamed: list[str] = []
    built = {name: build_section(name, apply_renamed_keys(name, data[name], renamed), cls)
             for name, cls in _SECTIONS.items()}

    envs_raw = data["environments"]
    if not isinstance(envs_raw, dict) or not envs_raw:
        raise ConfigError("[environments] must define at least one environment")
    environments = {
        name: build_section(f"environments.{name}", table, EnvironmentConfig)
        for name, table in envs_raw.items()
    }

    for name, env in environments.items():
        for key in ENVIRONMENT_FILES:
            if not PLAIN_FILE.match(getattr(env, key)):
                raise ConfigError(f"[environments.{name}] {key} must be one plain file name in "
                                  "the data folder")
        if env.broker not in BROKER_PROBES:
            raise ConfigError(f"[environments.{name}] broker {env.broker!r} is not one of: "
                              f"{', '.join(BROKER_PROBES)}")
    files = [f for env in environments.values()
             for f in (getattr(env, key) for key in ENVIRONMENT_FILES)]
    if len(set(files)) != len(files):
        raise ConfigError(f"[environments.*] {', '.join(ENVIRONMENT_FILES)} must name a file of "
                          "their own for each environment")
    brokers, webull_probe, webull_connections = build_brokers(data["brokers"], environments)
    for name, env in environments.items():
        if env.broker not in brokers:
            raise ConfigError(f"[environments.{name}] broker {env.broker!r} is not one of: "
                              f"{', '.join(brokers)}")

    run: RunConfig = built["run"]
    if run.environment not in environments:
        raise ConfigError(
            f"[run] environment {run.environment!r} is not one of: {', '.join(environments)}"
        )
    if run.maintain_keep_sessions < 1:
        raise ConfigError("[run] maintain_keep_sessions must be at least 1 (today is always kept)")
    if run.maintain_archive_max_age_days < 0:
        raise ConfigError("[run] maintain_archive_max_age_days must be 0 (never delete archives) "
                          "or a number of days")
    if run.diagnostics_days < 1:
        raise ConfigError("[run] diagnostics_days must be at least 1")
    if not PLAIN_FOLDER.match(run.diagnostics_logs_dir):
        raise ConfigError("[run] diagnostics_logs_dir must be one plain folder name under "
                          "data_dir (letters, digits, '_' and '-'), "
                          f"not {run.diagnostics_logs_dir!r}")
    if run.code_version_timeout_seconds <= 0:
        raise ConfigError("[run] code_version_timeout_seconds must be above 0")
    if run.backup_retry_seconds <= 0:
        # 0 would try (and journal backup-failed) on every loop pass while the disk fails.
        raise ConfigError("[run] backup_retry_seconds must be above 0")
    if built["runtime"].api_memory_limit_mb <= 0:
        # compose reads 0m as no limit at all, and a negative one refuses every compose command
        # (the bot's start too).
        raise ConfigError("[runtime] api_memory_limit_mb must be above 0")
    check_broker_keys(built["broker_keys"])
    check_key_states(environments, built["broker_keys"])
    md: MarketDataConfig = built["market_data"]
    if md.stream_ticks_buffer < 1:
        raise ConfigError("[market_data] stream_ticks_buffer must be at least 1")
    if md.discovery_first_book_wait_seconds < 0 or md.discovery_first_book_poll_seconds <= 0:
        raise ConfigError("[market_data] discovery_first_book_wait_seconds must be at least 0 "
                          "and discovery_first_book_poll_seconds above 0")
    if md.refused_symbol_recheck_seconds <= 0:
        raise ConfigError("[market_data] refused_symbol_recheck_seconds must be above 0")
    if md.failure_detail_max_chars < 1:
        raise ConfigError("[market_data] failure_detail_max_chars must be at least 1")
    if md.history_memory_symbols < 1:
        raise ConfigError("[market_data] history_memory_symbols must be at least 1")
    if md.history_cache_max_age_days < 1:
        raise ConfigError("[market_data] history_cache_max_age_days must be at least 1 (today's "
                          "cache is in use)")
    if (md.history_preload_minutes_before_open < 0 or md.screener_record_seconds <= 0
            or md.history_preload_retry_seconds <= 0):
        raise ConfigError("[market_data] history_preload_minutes_before_open must be at least 0, "
                          "screener_record_seconds and history_preload_retry_seconds "
                          "above 0")
    if built["observers"].watching_seconds <= 0:
        raise ConfigError("[observers] watching_seconds must be above 0")
    if built["observers"].forget_symbol_seconds <= 0:
        raise ConfigError("[observers] forget_symbol_seconds must be above 0")
    if built["observers"].max_slow_evaluations_in_row < 1:
        raise ConfigError("[observers] max_slow_evaluations_in_row must be at least 1")
    if built["observers"].history_sends_per_pass < 1:
        raise ConfigError("[observers] history_sends_per_pass must be at least 1")
    model: ModelConfig = built["model"]
    if model.tick_groups < 1:
        raise ConfigError("[model] tick_groups must be at least 1")
    if model.live_wait_after_minute_seconds != "" and live_wait_seconds(model) is None:
        raise ConfigError("[model] live_wait_after_minute_seconds must be empty (not measured "
                          "yet) or a number of seconds of at least 0 written as text")
    if model.live_table_workers < 1:
        raise ConfigError("[model] live_table_workers must be at least 1")
    if model.tick_enter_symbols < 1:
        raise ConfigError("[model] tick_enter_symbols must be at least 1")
    if model.backfill_workers < 1:
        raise ConfigError("[model] backfill_workers must be at least 1")
    if model.backfill_wait_seconds < 0:
        raise ConfigError("[model] backfill_wait_seconds must be at least 0")
    if model.backfill_look_seconds <= 0:
        raise ConfigError("[model] backfill_look_seconds must be above 0")
    if model.stream_gap_hold_seconds < 0:
        raise ConfigError("[model] stream_gap_hold_seconds must be at least 0")
    if model.history_step_seconds <= 0:
        raise ConfigError("[model] history_step_seconds must be above 0")
    if not PLAIN_FOLDER.match(model.live_tick_dir):
        raise ConfigError("[model] live_tick_dir must be one plain folder name")
    if model.process_lead_minutes < 1 or not 0 <= model.process_nice <= MAX_NICE:
        raise ConfigError("[model] process_lead_minutes must be at least 1 and process_nice "
                          f"between 0 and {MAX_NICE}")
    if model.relay_max_waiting_bytes < 1 or model.relay_mark_seconds <= 0:
        raise ConfigError("[model] relay_max_waiting_bytes must be at least 1 and "
                          "relay_mark_seconds above 0")
    check_model_switch(model)
    check_sizing(built["confidence_sizing"])
    parity: ParityConfig = built["parity"]
    if (min(parity.disk_reserve_gb, parity.memory_reserve_gb, parity.duckdb_memory_gb,
            parity.probe_rows) < 1 or parity.disk_poll_seconds <= 0):
        raise ConfigError("[parity] reserves, duckdb_memory_gb and probe_rows must be at least "
                          "1, disk_poll_seconds above 0")
    massive: MassiveConfig = built["massive"]
    if (massive.http_timeout_seconds < 1 or massive.page_limit < 1 or massive.max_pages < 1
            or massive.stream_max_message_bytes < 1 or massive.stream_reconnect_seconds <= 0
            or massive.stream_release_pause_seconds < 0
            or massive.stream_refused_retry_seconds <= 0
            or massive.stream_refused_retry_max_seconds < massive.stream_refused_retry_seconds
            or massive.calendar_lookback_days < 1
            or not all(0 < q < 1 for q in massive.revision_report_quantiles)
            or massive.revision_poll_overlap_seconds < 0 or not massive.stock_types
            or massive.bars_backfill_settle_seconds < 0 or massive.bars_before_lookback_days < 1
            or massive.rest_read_workers < 1
            or massive.bars_lane_lag_seconds < 0 or massive.bars_stale_seconds <= 0
            or massive.lists_size < 1 or massive.previous_closes_workers < 1
            or massive.previous_closes_read_attempts < 1
            or massive.previous_closes_resend_seconds < 0
            or massive.lists_load_retry_seconds <= 0
            or massive.discovery_follow_max_lag_seconds <= 0
            or massive.stream_stats_log_seconds <= 0 or massive.stream_lag_down_seconds <= 0
            or massive.stream_silent_seconds <= 0
            or massive.watch_rest_workers < 1 or massive.watch_rest_retry_seconds <= 0
            or massive.watch_rest_timeout_seconds < 1
            or massive.unfollow_after_seconds <= 0):
        raise ConfigError("[massive] timeouts, page sizes and the message limit must be at least "
                          "1, stream_reconnect_seconds above 0, stream_release_pause_seconds "
                          "not below 0, stream_refused_retry_seconds "
                          "above 0 and stream_refused_retry_max_seconds not below it, "
                          "stock_types not empty, "
                          "revision_report_quantiles each above 0 and below 1, "
                          "revision_poll_overlap_seconds at least 0, "
                          "bars_backfill_settle_seconds not below 0, bars_before_lookback_days "
                          "and rest_read_workers at least 1, bars_lane_lag_seconds not below 0, "
                          "bars_stale_seconds above 0, lists_size and "
                          "previous_closes_workers and previous_closes_read_attempts at least 1, "
                          "previous_closes_resend_seconds not below 0, lists_load_retry_seconds, "
                          "discovery_follow_max_lag_seconds, stream_stats_log_seconds, "
                          "stream_lag_down_seconds, stream_silent_seconds, "
                          "watch_rest_retry_seconds and unfollow_after_seconds above 0, "
                          "watch_rest_workers and watch_rest_timeout_seconds at least 1")
    if massive.bars_before_lookback_days < built["market_data"].history_max_lookback_days:
        raise ConfigError("[massive] bars_before_lookback_days must be at least [market_data] "
                          "history_max_lookback_days: one history read covers the whole window")
    if massive.tick_subscription not in ("symbols", "market") or massive.tick_page_limit < 1:
        raise ConfigError("[massive] tick_subscription must be \"symbols\" or \"market\", "
                          "tick_page_limit at least 1")
    points = massive.arrival_report_points_seconds
    if (massive.arrival_flush_seconds <= 0 or massive.arrival_loop_seconds <= 0
            or massive.arrival_tail_seconds < 0 or points[0] < 0
            or list(points) != sorted(set(points))):
        raise ConfigError("[massive] arrival_flush_seconds and arrival_loop_seconds must be above "
                          "0, arrival_tail_seconds at least 0, arrival_report_points_seconds "
                          "rising and not below 0")
    risk: RiskConfig = built["risk"]
    probe: WebullProbeConfig = webull_probe
    if (probe.trailing_wide_percent <= 0 or not probe.trailing_tight_percents
            or not probe.trailing_amount_steps_usd
            or min(probe.trailing_tight_percents + probe.trailing_amount_steps_usd) <= 0
            or probe.trailing_close_percent <= 0 or probe.trailing_observe_seconds <= 0
            or probe.trailing_trigger_seconds <= 0 or probe.trailing_unit_factor <= 1
            or probe.history_wait_seconds <= 0 or probe.listing_stops < 1
            or probe.listing_far_percent <= 0 or probe.listing_wait_seconds <= 0):
        raise ConfigError("[brokers.webull.probe] trailing_*, history_wait_seconds and listing_* "
                          "values must be above 0 and trailing_unit_factor above 1")
    if max(probe.trailing_tight_percents) >= probe.trailing_wide_percent:
        raise ConfigError("[brokers.webull.probe] trailing_tight_percents must be below "
                          "trailing_wide_percent")
    if probe.history_max_pages < 1:
        raise ConfigError("[brokers.webull.probe] history_max_pages must be at least 1")
    if (probe.paging_orders < 1 or probe.open_orders_paging_orders < 1
            or probe.open_orders_end_margin_minutes < 1
            or not 0 < probe.paging_far_percent < PERCENT_WHOLE
            or probe.paging_send_interval_seconds <= 0):
        raise ConfigError("[brokers.webull.probe] paging_orders, open_orders_paging_orders, "
                          "open_orders_end_margin_minutes and paging_send_interval_seconds "
                          "must be above "
                          "0 and paging_far_percent between 0 and 100")
    for name, values in (("trailing_tight_percents", probe.trailing_tight_percents),
                         ("trailing_amount_steps_usd", probe.trailing_amount_steps_usd)):
        if list(values) != sorted(set(values)):
            raise ConfigError(f"[brokers.webull.probe] {name} must be ascending, without repeats")
    shared: ProbeConfig = built["probe"]
    if (shared.prev_day_poll_seconds < 1 or not shared.prev_day_tick_prefixes
            or not all(re.fullmatch(r"\d{2}:\d{2}", w) for w in (
                shared.prev_day_window_start, shared.prev_day_window_end))):
        raise ConfigError("[probe] prev_day_window_start/end must be HH:MM, "
                          "prev_day_poll_seconds at least 1, prev_day_tick_prefixes not empty")
    if risk.max_open_positions < 1:
        raise ConfigError("[risk] max_open_positions must be at least 1")
    if risk.max_working_entries < 1:
        raise ConfigError("[risk] max_working_entries must be at least 1")
    check_extended_sessions(built["session"])
    run, session = built["runtime"], built["session"]
    if not 0 < run.evaluation_slice_seconds:
        raise ConfigError("[runtime] evaluation_slice_seconds must be above 0")
    if (run.evaluation_slice_seconds + built["orders"].detail_poll_seconds
            >= session.extended_watch_max_gap_seconds):
        raise ConfigError("[runtime] evaluation_slice_seconds plus [orders] detail_poll_seconds "
                          "must be below [session] extended_watch_max_gap_seconds (a watched "
                          "trade is checked once per loop pass)")
    if risk.max_entry_rest_bars < 1:
        raise ConfigError("[risk] max_entry_rest_bars must be at least 1")
    if not 0 <= risk.min_daily_room_usd < risk.max_daily_loss_usd:
        raise ConfigError("[risk] min_daily_room_usd must be >= 0 and below max_daily_loss_usd")
    if risk.buying_power_max_age_seconds <= 0:
        raise ConfigError("[risk] buying_power_max_age_seconds must be above 0")
    if risk.max_weekly_loss_usd < 0 or risk.stop_out_streak_limit < 0:
        raise ConfigError("[risk] max_weekly_loss_usd and stop_out_streak_limit must be at "
                          "least 0 (0 = that lock is off)")
    for name in ("planned_loss_percent", "position_notional_cap_percent",
                 "max_daily_loss_percent"):
        if not 0 <= getattr(risk, name) <= 100:
            raise ConfigError(f"[risk] {name} must be between 0 (off) and 100")
    if built["orders"].stops_refused_trades_limit < 1:
        raise ConfigError("[orders] stops_refused_trades_limit must be at least 1")
    if built["orders"].detail_unreadable_seconds <= 0:
        raise ConfigError("[orders] detail_unreadable_seconds must be above 0")
    if built["orders"].stop_held_proof_seconds <= 0:
        raise ConfigError("[orders] stop_held_proof_seconds must be above 0")
    if built["orders"].balance_read_seconds <= 0:
        raise ConfigError("[orders] balance_read_seconds must be above 0")
    for key in ("event_wake_connect_seconds", "event_wake_reconnect_seconds",
                "event_wake_head_start_seconds"):
        if getattr(built["orders"], key) <= 0:
            raise ConfigError(f"[orders] {key} must be above 0")
    if built["orders"].fees_unknown_alert_seconds <= built["orders"].balance_read_seconds:
        raise ConfigError("[orders] fees_unknown_alert_seconds must be above "
                          "balance_read_seconds")
    if built["orders"].reconcile_proof_seconds <= 0:
        raise ConfigError("[orders] reconcile_proof_seconds must be above 0")
    if not built["orders"].reconcile_max_gap_seconds > built["orders"].reconcile_proof_seconds:
        raise ConfigError("[orders] reconcile_max_gap_seconds must be above "
                          "reconcile_proof_seconds")
    if built["api"].account_stale_seconds <= built["orders"].reconcile_interval_seconds:
        raise ConfigError("[api] account_stale_seconds must be above [orders] "
                          "reconcile_interval_seconds (the account file is written per reconcile)")
    if built["api"].next_session_search_days < 1:
        raise ConfigError("[api] next_session_search_days must be at least 1 (tomorrow)")
    if built["massive"].profile_unknown_refresh_seconds < 0:
        raise ConfigError("[massive] profile_unknown_refresh_seconds must not be negative")
    chart: ChartConfig = built["chart"]
    if chart.bars_per_request < 1 or chart.read_timeout_seconds < 1:
        raise ConfigError("[chart] bars_per_request and read_timeout_seconds must be at least 1")
    if chart.closed_day_settle_seconds < 0:
        raise ConfigError("[chart] closed_day_settle_seconds must not be negative")
    if chart.live_ttl_seconds <= 0 or chart.session_lookback_days < 1:
        raise ConfigError("[chart] live_ttl_seconds must be above 0 and session_lookback_days "
                          "at least 1")
    if not PLAIN_FOLDER.match(chart.cache_dir):
        raise ConfigError("[chart] cache_dir must be one plain folder name under [run] data_dir "
                          f"(letters, digits, '_' and '-'), not {chart.cache_dir!r}")
    if not PLAIN_FOLDER.match(chart.feed_dir) or chart.feed_dir == chart.cache_dir:
        raise ConfigError("[chart] feed_dir must be one plain folder name under [run] data_dir, "
                          f"other than cache_dir, not {chart.feed_dir!r}")
    if chart.feed_poll_seconds <= 0:
        raise ConfigError("[chart] feed_poll_seconds must be above 0")
    if chart.feed_answer_timeout_seconds <= chart.read_timeout_seconds + chart.feed_poll_seconds:
        raise ConfigError("[chart] feed_answer_timeout_seconds must be above one Massive read "
                          "(read_timeout_seconds + feed_poll_seconds)")
    if chart.daily_reach_slack_days < 0:
        raise ConfigError("[chart] daily_reach_slack_days must not be negative")
    if not PLAIN_FOLDER.match(chart.live_dir) or chart.live_dir in (chart.cache_dir,
                                                                      chart.feed_dir):
        raise ConfigError("[chart] live_dir must be one plain folder name under [run] data_dir, "
                          f"other than cache_dir and feed_dir, not {chart.live_dir!r}")
    if chart.live_write_seconds <= 0 or chart.live_max_symbols < 1 or chart.live_closed_minutes < 1:
        raise ConfigError("[chart] live_write_seconds must be above 0, live_max_symbols and "
                          "live_closed_minutes at least 1")
    if chart.live_want_seconds <= chart.live_write_seconds:
        raise ConfigError("[chart] live_want_seconds must be above live_write_seconds (the API "
                          "rewrites an asked-for symbol at most that often)")
    if chart.live_stale_seconds <= chart.live_write_seconds:
        raise ConfigError("[chart] live_stale_seconds must be above live_write_seconds (the bot "
                          "rewrites the file that often while a symbol is charted)")
    if not 0 < chart.live_max_lag_seconds < built["massive"].discovery_follow_max_lag_seconds:
        raise ConfigError("[chart] live_max_lag_seconds must be above 0 and below [massive] "
                          "discovery_follow_max_lag_seconds (the chart gives way first)")
    if chart.cache_max_age_days < chart.session_lookback_days:
        raise ConfigError("[chart] cache_max_age_days must be at least session_lookback_days (a "
                          "pruned day a 1d or 5d range still reads is read again from Massive)")
    default_environment = built["run"].environment
    live: LiveConfig = built["live"]
    for key in ("store_file", "environment_file"):
        if not PLAIN_FILE.match(getattr(live, key)):
            raise ConfigError(f"[live] {key} must be one plain file name in the data folder")
    for key in ("record_keep_days", "holding_max_age_seconds", "absent_after_request_times",
                "follow_seconds", "confirm_seconds"):
        if getattr(live, key) < 1:
            raise ConfigError(f"[live] {key} must be at least 1")
    built["run"] = replace(built["run"], environment=environment or environment_in_use(
        built["run"], live, environments, root_of(path, root)))
    orders, api = built["orders"], built["api"]
    if not 0 < orders.stop_split_tick_share <= 1:
        raise ConfigError("[orders] stop_split_tick_share must be above 0 and at most 1")
    if orders.history_fill_poll_seconds < orders.detail_poll_seconds:
        raise ConfigError("[orders] history_fill_poll_seconds must be at least "
                          "detail_poll_seconds")
    for name, env in environments.items():
        check_history_share(orders, brokers[env.broker], name, env,
                            webull_connections[name])
        if built["session"].regular_stop_trails and not brokers[env.broker].replaces_stops:
            raise ConfigError(f"[session] regular_stop_trails needs a broker that replaces a "
                              f"working stop's price: [brokers.{env.broker}] replaces_stops is "
                              f"false ([environments.{name}])")
    if not orders.reconcile_interval_seconds < api.broker_read_warn_seconds \
            < orders.broker_read_max_age_seconds:
        raise ConfigError("[api] broker_read_warn_seconds must be above [orders] "
                          "reconcile_interval_seconds and below [orders] "
                          "broker_read_max_age_seconds")
    for key in ("quotes_write_seconds", "quotes_poll_seconds", "live_quote_max_age_seconds"):
        if not getattr(api, key) > 0:
            raise ConfigError(f"[api] {key} must be above 0")
    if not api.quotes_file.strip():
        raise ConfigError("[api] quotes_file must name a file")
    if not PLAIN_FILE.match(built["api"].settings_overrides_file):
        raise ConfigError("[api] settings_overrides_file must be one plain file name in the data "
                          "folder")
    if not built["alerts"].feed_file.strip():
        raise ConfigError("[alerts] feed_file must name a file")
    alerts_cfg = built["alerts"]
    if alerts_cfg.main_channel not in MAIN_CHANNELS:
        raise ConfigError("[alerts] main_channel must be one of " + ", ".join(MAIN_CHANNELS))
    if bool(alerts_cfg.bot_token_variable.strip()) != bool(alerts_cfg.chat_id_variable.strip()):
        raise ConfigError("[alerts] bot_token_variable and chat_id_variable must both name a "
                          "variable or both be empty")
    if alerts_cfg.bot_token_variable and not alerts_cfg.telegram_host.strip():
        raise ConfigError("[alerts] telegram_host must name a host while Telegram has variables")
    apns_names = (alerts_cfg.apns_key_id_variable, alerts_cfg.apns_team_id_variable,
                  alerts_cfg.apns_key_variable)
    if any(name.strip() for name in apns_names) and not all(name.strip() for name in apns_names):
        raise ConfigError("[alerts] apns_key_id_variable, apns_team_id_variable and "
                          "apns_key_variable must all name a variable or all be empty")
    if apns_names[0].strip():
        if not alerts_cfg.apns_hosts or not all(h.strip()
                                                for h in alerts_cfg.apns_hosts.values()):
            raise ConfigError("[alerts] apns_hosts must name a host for each APNs environment "
                              "while APNs has variables")
        if not alerts_cfg.apns_topics or not all(t.strip() for t in alerts_cfg.apns_topics):
            raise ConfigError("[alerts] apns_topics must list the apps' bundle ids while APNs "
                              "has variables")
        if alerts_cfg.apns_token_lifetime_seconds <= 0:
            raise ConfigError("[alerts] apns_token_lifetime_seconds must be above 0")
    if not alerts_cfg.push_tokens_file.strip():
        raise ConfigError("[alerts] push_tokens_file must name a file")
    check_live_activity(built["live_activity"], alerts_cfg)
    if (built["live_activity"].keepalive_seconds > 0
            and built["live_activity"].keepalive_seconds <= built["api"].poll_seconds):
        # The keep-alive goes one look early so the next push meets refresh_at.
        raise ConfigError("[live_activity] keepalive_seconds must be above [api] poll_seconds")
    check_offsite_alarm(built["offsite_alarm"])
    strategy: StrategySelection = built["strategy"]
    if strategy.active in strategy.observers:
        raise ConfigError("[strategy] the active strategy cannot also be an observer")
    repeated = sorted({name for name in strategy.observers if strategy.observers.count(name) > 1})
    if repeated:
        raise ConfigError(f"[strategy] observers lists {', '.join(repeated)} more than once")

    return Config(
        **built,
        webull_probe=webull_probe,
        environments=environments,
        webull_connections=webull_connections,
        brokers=brokers,
        root=root_of(path, root),
        digest=hashlib.sha256(raw_bytes).hexdigest(),
        text=raw_bytes,
        default_environment=default_environment,
        renamed_keys=tuple(renamed),
    )


def check_sizing(sizing: SizingConfig) -> None:
    """Size by confidence (backlog R30): refused until the order path sizes by it, never accepted
    and ignored. Its bounds are `risk.confidence_sizing`'s to check."""
    if sizing.by_confidence:
        raise ConfigError("[confidence_sizing] by_confidence cannot be on: the order path does "
                          "not size by the model's probability yet")


# The format sign of iOS's localized alert strings, refused in texts sent as catalog keys.
FORMAT_SIGN = "%"


def check_offsite_alarm(offsite: OffsiteAlarmConfig) -> None:
    """[offsite_alarm]: a file and every text named, since the AWS function sends them as they
    are and has no text of its own."""
    texts = (offsite.file, offsite.push_title, offsite.push_body, offsite.telegram_text)
    if not all(text.strip() for text in texts):
        raise ConfigError("[offsite_alarm] file, push_title, push_body and telegram_text must "
                          "not be empty")
    if FORMAT_SIGN in offsite.push_title + offsite.push_body:
        # Sent as String Catalog keys: iOS reads the found text as a format string.
        raise ConfigError("[offsite_alarm] push_title and push_body must not hold %")
    if offsite.refresh_seconds <= 0:
        raise ConfigError("[offsite_alarm] refresh_seconds must be above 0")


def check_live_activity(live: LiveActivityConfig, alerts: AlertsConfig) -> None:
    """[live_activity]: never negative; switched on only with APNs set up for its app."""
    if live.pnl_refresh_seconds < 0 or live.end_linger_seconds < 0:
        raise ConfigError("[live_activity] pnl_refresh_seconds and end_linger_seconds must be 0 "
                          "(off) or above")
    if live.restart_after_seconds < 0:
        raise ConfigError("[live_activity] restart_after_seconds must be 0 (off) or above")
    if live.renew_after_seconds < 0:
        raise ConfigError("[live_activity] renew_after_seconds must be 0 (off) or above")
    if live.channel_delete_after_seconds < 0:
        raise ConfigError("[live_activity] channel_delete_after_seconds must be 0 or above")
    if live.test_seconds <= 0:
        raise ConfigError("[live_activity] test_seconds must be above 0")
    if live.test_updates < 0:
        raise ConfigError("[live_activity] test_updates must be 0 (none) or above")
    if not live.probe_intervals_seconds or min(live.probe_intervals_seconds) <= 0:
        raise ConfigError("[live_activity] probe_intervals_seconds must list seconds above 0")
    if live.probe_pushes <= 0:
        raise ConfigError("[live_activity] probe_pushes must be above 0")
    if live.keepalive_seconds < 0:
        raise ConfigError("[live_activity] keepalive_seconds must be 0 (off) or above")
    if live.routine_priority not in APNS_PRIORITIES:
        raise ConfigError("[live_activity] routine_priority must be 5 or 10 (APNs priorities)")
    if live.keepalive_seconds > 0 and live.stale_after_seconds <= live.keepalive_seconds:
        # A stale date the next keep-alive cannot beat would mark every calm activity stale.
        raise ConfigError("[live_activity] stale_after_seconds must be above keepalive_seconds")
    if not live.start_alert_title.strip() or not live.start_alert_body.strip():
        raise ConfigError("[live_activity] start_alert_title and start_alert_body must not be "
                          "empty")
    if FORMAT_SIGN in live.start_alert_title + live.start_alert_body:
        # Sent as String Catalog keys: iOS reads the found text as a format string.
        raise ConfigError("[live_activity] start_alert_title and start_alert_body must not hold %")
    if not all(_dialable(host) for host in alerts.apns_channel_hosts.values()):
        raise ConfigError("[alerts] apns_channel_hosts: each value must be host or host:port")
    if not live.enabled:
        return
    if not alerts.apns_key_id_variable.strip():
        raise ConfigError("[live_activity] enabled needs APNs: [alerts] apns_*_variable name "
                          "no variable")
    if live.app_bundle_id not in alerts.apns_topics:
        raise ConfigError("[live_activity] app_bundle_id must be one of [alerts] apns_topics")
    if not live.attributes_type.strip() or not live.state_file.strip():
        raise ConfigError("[live_activity] attributes_type and state_file must not be empty")
    if live.channels and not all(alerts.apns_channel_hosts.get(env, "").strip()
                                 for env in alerts.apns_hosts):
        raise ConfigError("[live_activity] channels needs [alerts] apns_channel_hosts to name a "
                          "host for each environment of apns_hosts")


# A management host as alerts._tls_connect dials it: "host" (port 443) or "host:port".
_AUTHORITY = re.compile(r"[A-Za-z0-9.-]+(:([0-9]+))?")
# The largest TCP port number (protocol constant).
_TCP_PORT_MAX = 65535


def _dialable(authority: str) -> bool:
    """Whether `authority` is "host" or "host:port" with a port from 1 to 65535."""
    match = _AUTHORITY.fullmatch(authority)
    if match is None:
        return False
    port = match.group(2)
    return port is None or 1 <= int(port) <= _TCP_PORT_MAX


def check_history_share(orders: OrdersConfig, broker: BrokerProfileConfig, name: str,
                        env: EnvironmentConfig, connection: WebullConnectionConfig) -> None:
    """The engine's fill reads (the broker's `history_fill_max_pages` every `[orders]
    history_fill_poll_seconds`) must fit the order-history route limit of `env` on their own;
    a read our budget refuses (the display's reads share the route) is tried again the next
    step, nothing being sent."""
    count, window = connection.route_limits.get(
        HISTORY_ROUTE, (connection.requests_per_route_per_minute, SECONDS_PER_MINUTE))
    engine = broker.history_fill_max_pages * math.ceil(window / orders.history_fill_poll_seconds)
    if engine > count:
        raise ConfigError(
            f"[brokers.{env.broker}] history_fill_max_pages every [orders] "
            f"history_fill_poll_seconds ({engine} per {window} s) must fit the order-history "
            f"route limit of [brokers.{env.broker}.{name}] ({count} per {window} s)")


_KEY_LINE = re.compile(r"^\s*([A-Za-z0-9_\-\"\.]+)\s*=")


def _has_trailing_comment(value: str) -> bool:
    """True if a `#` appears outside any quoted string in the value part of a line."""
    quote: str | None = None
    escaped = False
    for char in value:
        if quote is None:
            if char == "#":
                return True
            if char in "\"'":
                quote = char
        elif escaped:
            escaped = False
        elif char == "\\" and quote == '"':
            escaped = True
        elif char == quote:
            quote = None
    return False


def uncommented_keys(text: str) -> list[tuple[int, str]]:
    """Return (line number, key) for every key without a comment on its line or the line above.

    A comment on the line above may be part of a block of consecutive comment lines.
    """
    problems: list[tuple[int, str]] = []
    previous = ""
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        match = _KEY_LINE.match(line)
        if match and not stripped.startswith("#"):
            inline = _has_trailing_comment(line.split("=", 1)[1])
            if not inline and not previous.startswith("#"):
                problems.append((number, match.group(1)))
        if stripped:
            previous = stripped
    return problems


@dataclass(frozen=True)
class GateResult:
    open: bool
    cause: str


@dataclass(frozen=True)
class ConfigDigests:
    """Two SHA-256 fingerprints of the values of a configuration (comments do not count), split by
    who may change them while live trading is on."""

    # Every value no app can change, without the name of the running environment: what an owner
    # authorization is for.
    fixed: str
    # The money limits (settings_schema `money_limit`) in force: what live trading is on with.
    limits: str
    limit_values: Mapping[str, str]  # those limits, as the digest reads them


def config_digests(config: Config) -> ConfigDigests:
    """Raises SchemaUnreadable when the settings schema, which says who may change what, is
    unusable."""
    try:
        fixed, limits = _config_values(config.text, config.root / config.api.settings_schema_file)
        # The values in force, not the text's: a running bot adopts a tightened limit
        # (runtime/liveprotection.py).
        values = {key: getattr(config.risk, key.removeprefix(RISK_PREFIX)) for key in limits}
        return ConfigDigests(fixed, _values_digest(values),
                             {key: str(value) for key, value in values.items()})
    except (OSError, ValueError) as exc:
        raise SchemaUnreadable(f"settings schema unreadable: {type(exc).__name__}") from exc


class SchemaUnreadable(ConfigError):
    """The settings schema cannot be read; `cause` holds no path and no text of the file."""

    @property
    def cause(self) -> str:
        return str(self)


RISK_PREFIX = "risk."  # every money limit is a [risk] key
RUN_ENVIRONMENT = "run.environment"  # the record names its environment in a field of its own


@lru_cache(maxsize=1)  # the running bot asks at every send, about one text
def _config_values(text: bytes, schema_file: Path) -> tuple[str, tuple[str, ...]]:
    """The digest of the values no app can change, and the keys of the money limits."""
    values = settings_schema.flatten(tomllib.loads(text.decode("utf-8"), parse_float=Decimal))
    owners = settings_schema.settings_of(settings_schema.load(schema_file),
                                         settings_schema.PLATFORM)
    limits = tuple(k for k, s in owners.items() if s.money_limit)
    if other := [k for k in limits if not k.startswith(RISK_PREFIX)]:
        raise ValueError(f"money limits outside [risk]: {', '.join(other)}")
    return _values_digest({k: v for k, v in values.items()
                           if k not in owners and k != RUN_ENVIRONMENT}), limits


def _values_digest(values: Mapping[str, object]) -> str:
    text = "\n".join(f"{key} = {values[key]!r}" for key in sorted(values))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def authorization_revision(config: Config, env: EnvironmentConfig) -> int:
    """The revision of the owner authorization in place; 0 when there is none to read. Says
    nothing of its validity (`trading_gate`)."""
    try:
        found = tomllib.loads((config.root / env.authorization_file).read_text("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return 0
    revision = found.get("revision")
    return revision if type(revision) is int else 0


# Fields of an owner authorization file, and those that bind it to a committed broker key.
AUTHORIZATION_FIELDS = frozenset({"environment", "config_digest", "approved_on", "statement",
                                  "revision"})
AUTHORIZATION_KEY_FIELDS = frozenset({"owner", "account_digest", "generation"})


def _authorization_valid(config: Config, env: EnvironmentConfig,
                         key: Mapping[str, object] | None) -> GateResult:
    """`key`: what the record must say of the broker key; None = keys are not committed here."""
    if not env.authorization_file:
        return GateResult(False, "owner authorization required but no authorization_file is set")
    path = config.root / env.authorization_file
    if not path.is_file():
        return GateResult(False, f"owner authorization file not found: {env.authorization_file}")
    try:
        record = tomllib.loads(path.read_text("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        return GateResult(False, "owner authorization file is not valid TOML")
    required = AUTHORIZATION_FIELDS
    if key is not None:  # bound to the committed key: a new key or account voids it
        required |= AUTHORIZATION_KEY_FIELDS
    if set(record) != required:
        return GateResult(False, "owner authorization file must have exactly: " + ", ".join(
            sorted(required)))
    if record["environment"] != config.environment_name:
        return GateResult(False, "owner authorization is for another environment")
    if type(record["revision"]) is not int or record["revision"] < 1:
        return GateResult(False, "owner authorization has no revision number")
    try:
        digest = config_digests(config).fixed
    except ConfigError as exc:
        return GateResult(False, f"owner authorization cannot be checked: {exc}")
    if record["config_digest"] != digest:
        return GateResult(False, "owner authorization does not match the current config digest")
    if key is not None and (type(record["generation"]) is not int  # TOML true == 1
                            or any(record[name] != value for name, value in key.items())):
        return GateResult(False, "owner authorization is for another broker key")
    return GateResult(True, "owner authorization valid")


def key_variables(config: Config, environment: str) -> tuple[str, str, str, str, str]:
    """The NAMES of the variables one environment's broker key is read from: app key, app secret,
    account, access token, generation."""
    conn = config.webull_connections[environment]
    return (conn.app_key_variable, conn.app_secret_variable, conn.account_variable,
            conn.access_token_variable, config.environments[environment].generation_variable)


def credential_variables(config: Config) -> frozenset[str]:
    """The NAMES of every environment variable the configuration says holds a credential or a
    private detail (rule 4): processes that need none of them are started without them."""
    names = {config.advisor.api_key_variable, config.massive.api_key_variable,
             config.massive.files_key_id_variable, config.massive.files_secret_variable}
    names |= {name for name in (config.alerts.bot_token_variable,
                                config.alerts.chat_id_variable,
                                config.alerts.apns_key_id_variable,
                                config.alerts.apns_team_id_variable,
                                config.alerts.apns_key_variable) if name}
    for conn in config.webull_connections.values():
        names |= {conn.app_key_variable, conn.app_secret_variable, conn.account_variable,
                  conn.access_token_variable}
    return frozenset(names)


def environ_without(names: frozenset[str]) -> dict[str, str]:
    """A copy of this process's environment without `names` (credential variables), for a child
    process that needs none of them. Never printed or logged."""
    env = os.environ.copy()
    for name in names:
        env.pop(name, None)
    return env


def trading_gate(config: Config, *, protective: bool = False,
                 started_now: bool = False) -> GateResult:
    """The single decision whether this process may send trading requests. The broker adapter
    checks it before every send (place, cancel, stop replace).

    `protective`: the send can only reduce or protect a position (a sell, a stop move, a
    cancel). The broker key state can close the gate during a session, and a position the bot
    holds then still needs its stop and its exit, so such a send needs only the key this process
    was started with, not taken out by the owner (`protective_key`). Everything else that
    closes the gate closes it for these sends too.

    `started_now`: the answer for a bot started now, asked by a process that runs no broker key
    (the API, for GET /readiness): the committed key stands for the one it would run. Never
    asked before a send."""
    env = config.environment
    if not env.trading_enabled:
        return GateResult(False, f"trading is disabled for environment {config.environment_name!r}")
    key: dict[str, object] | None = None
    if env.credential_state_file:
        read = (committed_key if started_now else credential_state)(config, env)
        if isinstance(read, CredentialState):
            key = read.bound
        else:
            running = protective_key(config, env) if protective else None
            if running is None:
                return read
            key = {"generation": running}
    if env.requires_owner_authorization:
        return _authorization_valid(config, env, key)
    return GateResult(True, "trading enabled by configuration")


CREDENTIAL_STATE_FORMAT = 1  # layout version of the credentials worker's state file
CREDENTIAL_STATE_KEYS = frozenset({"format", "environment", "owner", "generation",
                                   "issued", "account_digest", "key_last4", "account_label",
                                   "pending", "changing_since"})
SHOWN_OF_KEY = ("key_last4", "account_label")
ACCOUNT_DIGEST = re.compile(r"^[0-9a-f]{64}$")  # HMAC-SHA256, hex (broker/enrollment.py)


@dataclass(frozen=True)
class CredentialState:
    """The committed broker key of one environment, as the credentials worker wrote it."""

    owner: str
    generation: int
    account_digest: str
    key_last4: str  # what may be shown of the key
    account_label: str  # the account's number, masked

    @property
    def bound(self) -> dict[str, object]:
        """What an owner authorization must say of this key (AUTHORIZATION_KEY_FIELDS)."""
        return {"owner": self.owner, "account_digest": self.account_digest,
                "generation": self.generation}


def credential_state(config: Config, env: EnvironmentConfig) -> CredentialState | GateResult:
    """The committed key, or the closed gate that says why entries cannot use it: the file is
    missing or malformed, a change is pending, no key is connected, or this process runs another
    generation than the committed one (a restart is pending). Never guessed."""
    key = committed_key(config, env)
    if isinstance(key, GateResult):
        return key
    running = os.environ.get(env.generation_variable)
    if running is None:
        return GateResult(False, f"broker key generation variable {env.generation_variable} is "
                                 "not set")
    if not (running.isascii() and running.isdigit()) or int(running) != key.generation:
        return GateResult(False, f"restart pending: broker key generation {key.generation} is "
                                 "committed, this process runs another")
    return key


NO_KEY = "no broker key is connected"  # the one cause that says for certain there is no key


def committed_key(config: Config, env: EnvironmentConfig) -> CredentialState | GateResult:
    """`credential_state` without the question which key this process runs."""
    path = Path(env.credential_state_file)
    try:
        record = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return GateResult(False, "broker credential state not found")
    except (OSError, UnicodeDecodeError, ValueError):
        return GateResult(False, "broker credential state is unreadable")
    if not isinstance(record, dict) or set(record) != CREDENTIAL_STATE_KEYS \
            or record["format"] != CREDENTIAL_STATE_FORMAT:
        return GateResult(False, "broker credential state is malformed")
    if record["environment"] != config.environment_name:
        return GateResult(False, "broker credential state is for another environment")
    pending, generation = record["pending"], record["generation"]
    if pending is not None:
        if not isinstance(pending, str) or not PLAIN_FOLDER.match(pending):
            return GateResult(False, "broker credential state is malformed")
        return GateResult(False, f"broker credentials are changing ({pending})")
    owner, digest = record["owner"], record["account_digest"]
    issued = record["issued"]  # the highest generation ever given out (broker/keystate.py)
    if type(generation) is not int or type(issued) is not int or not 0 <= generation <= issued:
        return GateResult(False, "broker credential state is malformed")
    if generation == 0:
        return GateResult(False, NO_KEY)
    if not isinstance(owner, str) or not owner or not isinstance(digest, str) \
            or not ACCOUNT_DIGEST.match(digest) \
            or not all(isinstance(record[shown], str) and record[shown] for shown in SHOWN_OF_KEY):
        return GateResult(False, "broker credential state is malformed")
    return CredentialState(owner, generation, digest, *(record[shown] for shown in SHOWN_OF_KEY))


REMOVED_NOW = "remove_now"  # the pending change that ends every use of the key at once


def protective_key(config: Config, env: EnvironmentConfig) -> int | None:
    """The generation this process runs, if it may still protect positions although the key state
    keeps entries closed; None if not. Only the owner taking the key out ends it: no key
    connected, or its removal at once. A replacement under way, a restart still to come and a
    state that is lost or damaged do not, because the process holds a key that opened its
    positions and refusing would leave them without a stop."""
    running = os.environ.get(env.generation_variable, "")
    if not (running.isascii() and running.isdigit()) or int(running) == 0:
        return None
    try:
        record = json.loads(Path(env.credential_state_file).read_text("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return int(running)
    if isinstance(record, dict) and (record.get("generation") == 0
                                     or record.get("pending") == REMOVED_NOW):
        return None
    return int(running)
