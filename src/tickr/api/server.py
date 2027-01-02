"""Local HTTP API: GET /status and the status page, POST operator commands.

stdlib only. Binds a loopback address and refuses any request whose Host (or Origin, when sent)
is not in the configured allowlist, which blocks DNS rebinding and cross-site requests from a
browser. Remote access (the phone, through an HTTPS proxy on this machine, Caddy on the server)
has its own loopback listener, `[api] remote_port`: every request there must carry the paired
bearer token of a paired device whatever its Host, and its Host must be one of the names in
`[api] remote_hosts_file`. Several devices can be paired, each with its own token, revoked one by
one (api/devices.py). Whether a token is needed is decided by the listener a request
arrives on, never by a header the caller chooses.
The one exception is POST /pair there: the phone redeems the one-time pairing code `pair` left
in the pairing link, once and before it expires, for a new device token. The server keeps only
SHA-256 digests of the code and the tokens.
Commands additionally require `Content-Type: application/json`, which a cross-site form
cannot send without a CORS preflight, and this server answers no preflight.

The API never talks to the broker's trading or account routes and never changes bot state
itself: it reads the bot's status file and drops command files into the inbox. The bot decides,
acts and journals. The one market-data read, GET /chart, goes through its own source and request
budget (api/chart.py), off unless `[chart] massive_enabled`.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import hmac
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from email.message import Message
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Any, overload
from urllib.parse import parse_qsl, urlencode, urlsplit

import tickr.version as running_code
from tickr.api import (
    accountrecovery,
    attest,
    authlimit,
    authpoll,
    authsocket,
    authsync,
    brokerview,
    contract,
    devicelist,
    devices,
    dpop,
    flow,
    keyrelay,
    live,
    livetrading,
    onboarding,
    places,
    revocation,
    sessions,
    settled,
    signin,
    stepup,
    symbols,
    trade_whatif,
    websession,
)
from tickr.api.advisor import DecisionRefused, advisor_document, record_decision
from tickr.api.after import AfterSettings, SkippedAfter
from tickr.api.alerts import AlertsSettings, alerts_document, push_token_document
from tickr.api.botstart import StartRefused, StartSettings, run_command, start_bot
from tickr.api.brokergrant import Action
from tickr.api.causes import safe_cause
from tickr.api.chart import Chart, ChartRefused, ChartSettings, parse_before, parse_query
from tickr.api.chart_live import LiveCharts, LiveChartSettings
from tickr.api.configview import config_document
from tickr.api.contract import (
    AccountResponseV1,
    BotStartV1,
    CommandAcceptedV1,
    CommandKind,
    ContractError,
    ErrorV1,
    LiveActivityV1,
    PairedV1,
    PendingCommandsV1,
    QuotesResponseV1,
    RiskSettings,
    SessionSettings,
    SessionV1,
    SettingsDevice,
    SettingsHistoryV1,
    SettingsV1,
    StatusResponseV1,
)
from tickr.api.decision_cache import DecisionCache
from tickr.api.history import SYMBOL_PATTERN, History, HistoryPaths, HistoryUnavailable
from tickr.api.jobs import JobsSettings, jobs_document, next_day_opens
from tickr.api.journal import day_events, journal_document
from tickr.api.lab_replay import LabReplay, LabReplayRefused, LabReplaySettings
from tickr.api.livetrading import LiveTrading
from tickr.api.observer_results import ObserverResults, SimulationPaths
from tickr.api.readiness import ReadinessSettings, readiness_document
from tickr.api.schedule import ScheduleSettings, bot_schedule
from tickr.api.settingsapply import (
    ApplyRefused,
    SettingsPaths,
    applied_document,
    bot_may_run,
    next_day_session,
    not_flat,
    parse_apply,
    parse_rollback,
    read_history,
)
from tickr.api.settingsapply import apply as apply_settings
from tickr.api.settingsview import (
    BadDraft,
    SettingsUnavailable,
    draft_document,
    load_classes,
    load_schema,
    parse_draft,
    schema_document,
    values_document,
)
from tickr.api.simulation import (
    Simulation,
    SimulationSettings,
    SimulationUnavailable,
)
from tickr.api.system import SystemSettings, system_document
from tickr.api.warm import PastDayWarmer
from tickr.broker.keystate import KeyStateRefused
from tickr.calendar import ny_date_of
from tickr.config import Config, ConfigError, SchemaUnreadable
from tickr.data.capture import CapturedBarsDays, CaptureError
from tickr.data.discovery import DiscoverySettings
from tickr.data.history import SYMBOL_PATTERN as TICKER_PATTERN
from tickr.live.control import LiveRefused, StoreUnusable
from tickr.live.environments import live_environments, open_store
from tickr.observers.errors import ObserverError
from tickr.observers.loader import STRATEGIES_DIR, read_identity, read_values
from tickr.observers.log import DecisionLog
from tickr.research.errors import RecordFileError
from tickr.research.records import DecisionRecord
from tickr.runtime.alert_routing import RefusalCause, RoutingRefused
from tickr.runtime.alerts import Alerter, AlertKind
from tickr.runtime.preflight import BYTES_PER_MB
from tickr.runtime.push_tokens import (
    LOCAL,
    BadRegistration,
    StoreError,
    parse_kind,
    parse_registration,
)
from tickr.simulation.errors import SimulationRefused
from tickr.strategy.base import MODEL_STRATEGY, Role

STATIC_DIR = Path(__file__).resolve().parent / "static"
BUILD_DAY = "build-day"  # python -m tickr.api command: build one past day's answers and end


PastDayBuildFailed = settled.PastDayBuildFailed
# What a failed read of a past day's files raises while warming it (api/warm.py).
WARM_ERRORS = (HistoryUnavailable, CaptureError, RecordFileError, ObserverError, OSError,
               PastDayBuildFailed)
COMMAND_SOURCE = "api"
JSON_TYPE = "application/json"
LOCAL_DEVICE = devices.LOCAL  # the device name of a request on the local port (no token there)
SIMULATOR_DEVICE = devices.SIMULATOR  # the iOS Simulator's token on the remote loopback address
LOCAL_PORT, REMOTE_PORT = "local", "remote"  # the port named in a risk-command-used alert
ENTRY_STOP_STATES = {"on": CommandKind.ENTRY_STOP_ON, "off": CommandKind.ENTRY_STOP_OFF}
STOP_MODES = {m.value: m for m in contract.StopMode}  # POST /commands/stop-bot {"mode": ...}
COMMAND_ROUTES = {
    "/commands/entry-stop": None,  # kind comes from the body
    "/commands/cancel-own-orders": CommandKind.CANCEL_OWN_ORDERS,
    "/commands/flatten": CommandKind.FLATTEN,
    "/commands/stop-bot": CommandKind.STOP_BOT,
    "/commands/emergency": CommandKind.EMERGENCY,
    "/commands/sold-by-hand": CommandKind.SOLD_BY_HAND,
    "/commands/choose-account": CommandKind.CHOOSE_ACCOUNT,
}
ACCOUNT_HANDLE = re.compile(r"^[0-9a-f]{64}$")  # a broker-accounts-v1 handle
BROKER = "/broker"  # the broker keys per environment (broker-v1)
BROKER_ACCOUNTS = "/broker-accounts"  # the broker key's accounts (broker-accounts-v1)
# Optional on every POST /commands/*: a repeat with the same key returns the first answer.
IDEMPOTENCY_HEADER = "Idempotency-Key"
IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
IDEMPOTENCY = "idempotency"  # folder under <commands_dir> holding one file per key
# GET with an Idempotency-Key: the answer that key got, or that it queued nothing (no write).
RECEIPT_ROUTE = "/commands/receipt"


# A remote Host header: a lowercase DNS name with at least one dot, optionally ":port".
_LABEL = r"[a-z0-9]([a-z0-9-]*[a-z0-9])?"
REMOTE_HOST = re.compile(rf"^{_LABEL}(\.{_LABEL})+(:[0-9]+)?$")
BEARER = "Bearer "
PRIVATE_FILE_MODE = 0o600  # owner read and write only (POSIX mode bits)
LOCK_SUFFIX = ".lock"  # the pairing lock file: next to the code file, never holds data
PAIR_ROUTE = "/pair"  # POST on the remote port only: redeem the one-time pairing code
# On the remote port only: POST with an account grant buys a device token; DELETE with
# a device's token ends that device's session (its token is revoked).
# Reconciliation causes (api/authsync.py) that end the client's sign-in (401) rather than ask it
# to try again (503): tickr-auth does not let the account sign in, or the session is not bound to
# an account reconciliation can check.
UNBOUND_SESSION = "unbound_session"
AUTHORITY_SIGNS_OUT = frozenset({authsync.NOT_ELIGIBLE, authsync.UNKNOWN_ACCOUNT,
                                 authsync.VERSION_BEHIND, UNBOUND_SESSION})
SESSION_ROUTE = "/session"
# GET: the account's signed-in devices (devices-v1, api/devicelist.py); DELETE ?id=<row id>
# signs one out, DELETE ?others=1 every one but the caller. Off unless [api] devices_enabled.
DEVICES_ROUTE = "/devices"
# POST on the remote port, for an app's sign-in with a step-up key: .../challenge {} a one-use
# challenge, then {"challenge", "signature"} the account's sign-ins' addresses and places once
# (devices-places-v1). Off unless [api] devices_enabled and device_addresses_enabled.
PLACES_CHALLENGE_ROUTE = "/devices/places/challenge"
PLACES_ROUTE = "/devices/places"
# Bytes of the site's places binding: tickr-auth takes base64url (no padding) of exactly 32.
PLACES_BINDING_BYTES = 32
# GET: the caller's account's onboarding marks (onboarding-v1, api/onboarding.py); POST
# .../tour-seen sets the tour's once. A caller without a tickr.bot account gets 409.
ONBOARDING_ROUTE = "/account/onboarding"
TOUR_SEEN_ROUTE = "/account/onboarding/tour-seen"
# GET: whether a recovery of the caller's account is open (signin-recovery-v1,
# api/accountrecovery.py). POST on the remote port, for an app's sign-in with a step-up key:
# .../challenge {} a one-use challenge, then .../cancel {"challenge", "signature"} the token that
# cancels it at tickr-auth (signin-recovery-cancel-v1).
RECOVERY_ROUTE = "/signin/recovery"
RECOVERY_CHALLENGE_ROUTE = "/signin/recovery/challenge"
RECOVERY_CANCEL_ROUTE = "/signin/recovery/cancel"
# On the remote port only: POST with a signed-in device's refresh token buys a new token pair.
REFRESH_ROUTE = "/session/refresh"
# POST on the remote port: a one-use live-on challenge for a signed-in device with a step-up key.
CHALLENGE_ROUTE = "/commands/challenge"
# The remote routes that take no bearer token: the code, grant or refresh token is in the body.
BODY_CREDENTIAL_ROUTES = (PAIR_ROUTE, SESSION_ROUTE, REFRESH_ROUTE)
# Read-only GET routes a browser session may be given on its live socket (`[api] web_read_routes`
# names a subset).
# Commands, Live, settings, push and step-up routes are never here: a cookie cannot reach them.
WEB_READABLE = ("/status", "/account", "/days", "/bars", "/performance", "/journal", "/events",
                "/skipped", "/jobs", "/alerts", DEVICES_ROUTE, ONBOARDING_ROUTE, BROKER)
# Fewest random bytes in a token or pairing code: 128 bits, the usual floor for a bearer secret.
MIN_SECRET_BYTES = 16
ORIGIN = re.compile(r"^https://[a-z0-9.-]+$")  # a public origin: scheme and host only
IPV6_BITS = 128  # length of an IPv6 address (protocol constant)
TOKEN_ROUTE_KIND = authlimit.TOKEN_ROUTE_KIND
PAIR_ROUTE_KIND = authlimit.PAIR_ROUTE_KIND


@dataclass(frozen=True)
class StepUpSettings:
    challenge_seconds: int  # [api] step_up_challenge_seconds
    challenge_bytes: int  # [api] step_up_challenge_bytes
    max_open: int  # [api] step_up_max_open_challenges
    attest: attest.AttestRules  # [api] step_up_*_app_ids, step_up_attest_environments
    attested_only: bool  # [api] step_up_attested_only
    sign_in_bytes: int  # [api] signin_max_request_bytes


# A sign-in's step-up key as sent, with its (key id, attestation) when one came with it.
SentKey = tuple[str, tuple[str, str] | None]


@dataclass(frozen=True)
class BoundSessions:
    enabled: bool  # [api] bound_sessions_enabled: a sign-in that proves a key is bound to it
    origin: str  # [api] bound_session_origin
    nonce_seconds: int  # [api] bound_session_nonce_seconds
    alert_seconds: int  # [api] bound_session_alert_seconds


@dataclass(frozen=True)
class ApiSettings:
    host: str
    port: int
    allowed_hosts: tuple[str, ...]
    remote_hosts: tuple[str, ...]  # read from remote_hosts_path at start; empty = remote off
    remote_hosts_path: Path
    remote_port: int
    token_hash_path: Path  # the single phone token's hash before devices: migrated, then gone
    devices_path: Path  # the paired devices: name, token SHA-256, created and last-used time
    simulator_token_hash_path: Path  # the Simulator's own token (`pair-simulator`), beside it
    simulator_token_path: Path  # the Simulator's token itself, 0600, for the app to read
    token_bytes: int
    step_up: StepUpSettings  # live-on challenges (api/stepup.py)
    live_trading: Callable[[], LiveTrading] | None  # opens the Live switch; None: not usable
    pairing_path: Path
    pairing_code_path: Path  # SHA-256 of the waiting one-time code and its expiry
    pairing_code_ttl_seconds: int
    auth_trusted_proxy: str  # the proxy's TCP peer address: only its X-Forwarded-For counts
    auth_window_seconds: int  # device-token budget: failed checks per address per window
    auth_failures: int
    pair_window_seconds: int  # POST /pair budget, stricter
    pair_failures: int
    # tickr.bot sign-in (POST /session): None while [api] remote_signin_accounts is empty (off).
    signin_rules: signin.Rules | None
    signin_key: signin.PublicKey | None
    signin_used_path: Path  # SHA-256 of each redeemed grant id until the grant expires
    revocation_path: Path  # each account's revocation floor (api/revocation.py)
    revoke_port: int  # tickr-auth's loopback port for POST /internal/revoke; 0 = off
    revoke_token_hash_path: Path  # SHA-256 of tickr-auth's revoke bearer token
    revoke_pull: RevokePull | None  # where its events are fetched instead; None = they are not
    # Reconciliation with tickr-auth (api/authsync.py): its checkpoint file, freshness, where
    # snapshots come from (api/authsocket.py) and how often (api/authpoll.py); None while
    # [api] auth_sync_enabled is false.
    auth_sync: authpoll.SyncSettings | None
    web: websession.WebRules | None  # the site's browser sessions; None while off
    session_lifetimes: sessions.Lifetimes  # a signed-in device's access, refresh, sign-in limits
    bound_sessions: BoundSessions  # refresh tokens bound to a device's key (api/dpop.py)
    auth_max_addresses: int  # addresses each budget tracks; full of live ones = fail closed
    auth_ipv6_prefix_length: int  # an IPv6 client counts as its network of this length
    # [api] app_min_build_<platform>: the oldest app build per platform the remote port serves.
    app_min_builds: dict[contract.PushPlatform, int]
    status_path: Path
    run_facts_path: Path  # the bot's run-facts-v1 file, shown with a status of its run
    inbox: Path
    idempotency: Path  # <commands_dir>/idempotency: remembered Idempotency-Key answers
    idempotency_ttl_seconds: int
    status_stale_seconds: Decimal
    poll_seconds: Decimal
    max_request_body_bytes: int
    request_timeout_seconds: Decimal  # per socket read or write, both listeners
    live: live.LiveSettings  # [api] live_*: the apps' live socket, GET /live (api/live.py)
    max_pending_commands: int
    history: HistoryPaths
    decisions: Path  # <decisions_dir>/<environment>, read by GET /explain
    shown: SettingsV1  # served at GET /settings
    strategies_root: Path  # holds strategies/<folder>/strategy.toml, read by GET /observers
    account_path: Path  # the bot's account-v1 file, served at GET /account
    broker_accounts_path: Path  # the bot's broker-accounts-v1 file, GET /broker-accounts
    broker_path: Path  # the bot's broker-v1 file, GET /broker
    key_states: dict[str, Path]  # key state files, of environments with keys from the site
    real_money: frozenset[str]  # environments that trade real money
    account_stale_seconds: Decimal
    quotes_path: Path  # the bot's quotes-v1 file, served at GET /quotes
    # the watchdog's Live Activity state file, served at GET /live-activity
    live_activity_path: Path
    live_activity_on: bool  # [live_activity] enabled: GET /live-activity serves none while off
    simulation: SimulationPaths  # inputs of the observers' simulated day results
    observer_trades_max_rows: int  # most simulated trades per observer at GET /observers
    universe: DiscoverySettings  # the universe filter GET /flow applies to captured passes
    journal_rows: int  # GET /journal: latest journal rows served
    devices_enabled: bool  # [api] devices_enabled: GET and DELETE /devices answer
    onboarding_path: Path  # each account's first-run tour mark (api/onboarding.py)
    recovery_path: Path  # each account's open recovery (api/accountrecovery.py)
    sign_out_limit: int  # DELETE /devices calls per sign-in per window (api/devicelist.py)
    sign_out_window_seconds: int
    # [api] device_addresses_enabled: sign-ins keep their addresses and POST /devices/places
    # answers; the IP-to-city file places are named from (None: no place), and its attribution.
    device_addresses: bool
    places_file: Path | None
    places_attribution: str
    advisor_dir: Path  # [advisor] proposals_dir: one folder per AI advisor run, GET /advisor
    advisor_runs: int  # GET /advisor: newest runs served
    closeness_places: int  # decimal places of GET /watching closeness
    check_places: int  # decimal places of check values in every document that shows checks
    change_pct_places: int  # decimal places of GET /flow change_pct
    performance_max_range_days: int  # longest GET /performance range, both ends counted
    performance_decimal_places: int  # rounding of GET /performance quotients
    chart: ChartSettings  # GET /chart: source switch, cache and calendar
    chart_live: LiveChartSettings  # GET /chart/live: the bot's live minutes and the wants file
    after: AfterSettings  # prices after, overshoot (day-v1) and what-if (skipped-v1)
    jobs: JobsSettings  # GET /jobs: schedule, database and calendar
    schedule: ScheduleSettings  # GET /status schedule: the bot's timer and the calendar
    system: SystemSettings  # GET /system: links, preflight record, training, model
    readiness: ReadinessSettings  # GET /readiness: the readiness view
    alerts: AlertsSettings  # GET /alerts and PUT /alerts/routing: the notification settings
    history_simulation: SimulationSettings | str  # the /simulation routes, or why they refuse
    lab: LabReplaySettings  # GET and POST /lab/replay: the Lab's simulated replay
    start: StartSettings  # POST /commands/start-bot: the start of the bot job
    trade_whatif: trade_whatif.TradeWhatIfSettings  # GET /trades/whatif
    config_file: Path | None  # the bot.toml this API loaded, shown at GET /config
    config_root: Path  # GET /config shows the file's path relative to this
    config_digest: str  # sha256 of the file when this API loaded it
    settings_schema_file: Path  # [api] settings_schema_file: GET /settings/schema and siblings
    settings_history: Path  # <data_dir>/<[api] settings_history_file>: the settings journal
    settled_dir: Path  # <data_dir>/<[api] settled_cache_dir>/<environment>: past days' answers
    settled_memory_days: int  # [api] settled_memory_days
    settled_disk_days: int  # [api] settled_disk_days
    past_day_build_timeout_seconds: int  # [api] past_day_build_timeout_seconds
    warm_min_free_disk_mb: int  # [runtime] disk_clear_free_mb: the floor for building days ahead


def read_remote_hosts(path: Path) -> tuple[str, ...]:
    """The Host names the remote port answers to: the non-blank lines of `path`, in order. A
    missing file means remote access is off. The names are this machine's, so they live in its
    data folder, never in the shared bot.toml."""
    try:
        text = path.read_text("utf-8")
    except FileNotFoundError:
        return ()
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"remote_hosts_file {path}: unreadable ({type(exc).__name__})") from exc
    return tuple(line.strip() for line in text.splitlines() if line.strip())


def settings_from_config(cfg: Config, config_path: Path | None = None) -> ApiSettings:
    """`config_path` is the file `cfg` was loaded from; without it POST /lab/replay refuses."""
    api = cfg.api
    try:
        loopback = ipaddress.ip_address(api.host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise ConfigError(f"[api] host {api.host!r} is not a loopback IP address")
    if not api.allowed_hosts:
        raise ConfigError("[api] allowed_hosts is empty")
    data = cfg.root / cfg.run.data_dir
    remote_hosts_path = data / api.remote_hosts_file
    remote_hosts = read_remote_hosts(remote_hosts_path)
    for name in remote_hosts:
        if not REMOTE_HOST.match(name):
            raise ConfigError(f"remote_hosts_file {remote_hosts_path}: {name!r} is not a "
                              "lowercase DNS name (optionally with :port)")
        if name.split(":", 1)[0] in api.allowed_hosts:
            raise ConfigError(f"remote_hosts_file {remote_hosts_path}: {name!r} is also a "
                              "local allowed host")
    if api.remote_port == api.port:
        raise ConfigError("[api] remote_port must differ from port")
    if api.request_timeout_seconds <= 0:
        raise ConfigError("[api] request_timeout_seconds must be positive")
    if min(api.live_max_sockets, api.live_max_sockets_per_device, api.live_read_workers,
           api.live_fast_read_workers,
           api.live_max_frame_bytes, api.live_max_watches, api.live_frames_per_minute) <= 0 \
            or min(api.live_beat_seconds, api.live_auth_recheck_seconds,
                   api.live_send_timeout_seconds, api.live_fast_watch_seconds,
                   api.live_watch_seconds) <= 0:
        raise ConfigError("[api] live_* counts and seconds must be positive")
    if api.live_silent_seconds <= api.live_beat_seconds:
        raise ConfigError("[api] live_silent_seconds must be above live_beat_seconds")
    if not 0 <= api.demo_port <= MAX_PORT or api.demo_port in (api.port, api.remote_port):
        raise ConfigError(f"[api] demo_port must be 0 (none) or a port 1-{MAX_PORT} other than "
                          "port and remote_port")
    if api.remote_token_bytes < MIN_SECRET_BYTES:
        raise ConfigError(f"[api] remote_token_bytes must be at least {MIN_SECRET_BYTES}")
    if api.step_up_challenge_bytes < MIN_SECRET_BYTES:
        raise ConfigError(f"[api] step_up_challenge_bytes must be at least {MIN_SECRET_BYTES}")
    if min(api.step_up_challenge_seconds, api.step_up_max_open_challenges) <= 0:
        raise ConfigError("[api] step_up_challenge_seconds and step_up_max_open_challenges must "
                          "be positive")
    if set(api.step_up_attest_environments) - set(attest.AAGUIDS):
        raise ConfigError("[api] step_up_attest_environments must be of "
                          f"{', '.join(sorted(attest.AAGUIDS))}")
    if set(api.step_up_ios_app_ids) & set(api.step_up_mac_app_ids):
        raise ConfigError("[api] step_up_ios_app_ids and step_up_mac_app_ids share an app")
    if api.signin_max_request_bytes < api.max_request_body_bytes:
        raise ConfigError("[api] signin_max_request_bytes must not be below "
                          "max_request_body_bytes")
    if api.bound_session_nonce_seconds <= 0:
        raise ConfigError("[api] bound_session_nonce_seconds must be positive")
    if api.bound_session_alert_seconds <= 0:
        raise ConfigError("[api] bound_session_alert_seconds must be positive")
    if not ORIGIN.match(api.bound_session_origin):
        raise ConfigError("[api] bound_session_origin must be https://<host>, nothing after it")
    if api.remote_pairing_code_ttl_seconds <= 0:
        raise ConfigError("[api] remote_pairing_code_ttl_seconds must be positive")
    try:
        ipaddress.ip_address(api.remote_auth_trusted_proxy)
    except ValueError:
        raise ConfigError("[api] remote_auth_trusted_proxy must be an IP address") from None
    if min(api.device_sign_out_limit, api.device_sign_out_window_seconds) <= 0:
        raise ConfigError("[api] device_sign_out_limit and device_sign_out_window_seconds must be "
                          "positive")
    if min(api.remote_auth_window_seconds, api.remote_auth_failures, api.remote_pair_failures,
           api.remote_auth_max_addresses) <= 0:
        raise ConfigError("[api] remote_auth_window_seconds, remote_auth_failures, "
                          "remote_pair_failures and remote_auth_max_addresses must be positive")
    if api.remote_pair_window_seconds < api.remote_pairing_code_ttl_seconds:
        raise ConfigError("[api] remote_pair_window_seconds must be at least "
                          "remote_pairing_code_ttl_seconds, so one window covers a code's life")
    if not 0 < api.remote_auth_ipv6_prefix_length <= IPV6_BITS:
        raise ConfigError(f"[api] remote_auth_ipv6_prefix_length must be 1-{IPV6_BITS}")
    if min(api.app_min_build_ios, api.app_min_build_macos) < 0:
        raise ConfigError("[api] app_min_build_ios and app_min_build_macos must be 0 (none) or "
                          "a build number")
    if api.idempotency_key_ttl_seconds <= api.command_max_age_seconds:
        raise ConfigError("[api] idempotency_key_ttl_seconds must be above "
                          "command_max_age_seconds, so a repeat can never queue a command twice")
    if api.observer_trades_max_rows <= 0:
        raise ConfigError("[api] observer_trades_max_rows must be positive")
    if api.journal_rows <= 0:
        raise ConfigError("[api] journal_rows must be positive")
    if api.start_bot_timeout_seconds <= 0:
        raise ConfigError("[api] start_bot_timeout_seconds must be positive")
    if api.advisor_runs <= 0:
        raise ConfigError("[api] advisor_runs must be positive")
    if min(api.watching_closeness_decimal_places, api.flow_change_pct_decimal_places,
           api.check_decimal_places) < 0:
        raise ConfigError("[api] decimal places must not be negative")
    if api.performance_max_range_days <= 0:
        raise ConfigError("[api] performance_max_range_days must be positive")
    if api.performance_decimal_places < 0:
        raise ConfigError("[api] performance_decimal_places must not be negative")
    minutes = api.price_after_minutes
    if not minutes or minutes[0] <= 0 or list(minutes) != sorted(set(minutes)):
        raise ConfigError("[api] price_after_minutes must be strictly increasing minutes > 0")
    if api.after_r_decimal_places < 0:
        raise ConfigError("[api] after_r_decimal_places must not be negative")
    if api.lab_replay_sessions <= 0:
        raise ConfigError("[api] lab_replay_sessions must be positive")
    if not 0 <= api.lab_replay_niceness <= MAX_NICENESS:
        raise ConfigError(f"[api] lab_replay_niceness must be 0-{MAX_NICENESS}")
    if min(api.settled_memory_days, api.settled_disk_days) < 1:
        raise ConfigError("[api] settled_memory_days and settled_disk_days must be at least 1")
    if api.past_day_build_timeout_seconds <= 0:
        raise ConfigError("[api] past_day_build_timeout_seconds must be positive")
    for key in ("lab_replay_data_dir", "lab_replay_results_dir", "settled_cache_dir"):
        parts = PurePosixPath(getattr(api, key)).parts
        if not parts or parts[0] == "/" or any(p in (".", "..") for p in parts) \
                or "\\" in getattr(api, key):
            raise ConfigError(f"[api] {key} must be a plain subfolder of data_dir")
    if PurePosixPath(api.lab_replay_data_dir) == PurePosixPath(api.lab_replay_results_dir):
        raise ConfigError("[api] lab_replay_data_dir and lab_replay_results_dir must be "
                          "two different folders")
    if api.revoke_port and api.revoke_port in (api.port, api.remote_port, api.demo_port):
        raise ConfigError("[api] revoke_port must be 0 or a port of its own")
    revoke_pull = _revoke_pull(cfg)
    signin_rules, signin_key = _signin(cfg)
    web = _web(cfg, signin_rules)
    return ApiSettings(
        host=api.host,
        port=api.port,
        allowed_hosts=api.allowed_hosts,
        remote_hosts=remote_hosts,
        remote_hosts_path=remote_hosts_path,
        remote_port=api.remote_port,
        token_hash_path=data / api.remote_token_hash_file,
        devices_path=data / api.remote_devices_file,
        simulator_token_hash_path=data / api.remote_simulator_token_hash_file,
        simulator_token_path=data / api.remote_simulator_token_file,
        token_bytes=api.remote_token_bytes,
        step_up=StepUpSettings(api.step_up_challenge_seconds, api.step_up_challenge_bytes,
                               api.step_up_max_open_challenges, attest.AttestRules(
                                   frozenset(api.step_up_ios_app_ids),
                                   frozenset(api.step_up_mac_app_ids),
                                   frozenset(api.step_up_attest_environments)),
                               api.step_up_attested_only, api.signin_max_request_bytes),
        pairing_path=data / api.remote_pairing_file,
        pairing_code_path=data / api.remote_pairing_code_file,
        pairing_code_ttl_seconds=api.remote_pairing_code_ttl_seconds,
        auth_trusted_proxy=api.remote_auth_trusted_proxy,
        auth_window_seconds=api.remote_auth_window_seconds,
        auth_failures=api.remote_auth_failures,
        pair_window_seconds=api.remote_pair_window_seconds,
        pair_failures=api.remote_pair_failures,
        signin_rules=signin_rules,
        signin_key=signin_key,
        signin_used_path=data / api.remote_signin_used_file,
        revocation_path=data / api.remote_revocation_file,
        revoke_port=api.revoke_port,
        revoke_token_hash_path=data / api.revoke_token_hash_file,
        revoke_pull=revoke_pull,
        auth_sync=_auth_sync(cfg),
        web=web,
        session_lifetimes=_session_lifetimes(cfg),
        bound_sessions=BoundSessions(api.bound_sessions_enabled, api.bound_session_origin,
                                     api.bound_session_nonce_seconds,
                                     api.bound_session_alert_seconds),
        auth_max_addresses=api.remote_auth_max_addresses,
        auth_ipv6_prefix_length=api.remote_auth_ipv6_prefix_length,
        app_min_builds={contract.PushPlatform.IOS: api.app_min_build_ios,
                        contract.PushPlatform.MACOS: api.app_min_build_macos},
        status_path=data / api.status_file,
        run_facts_path=data / cfg.runtime.run_facts_file,
        inbox=data / api.commands_dir / contract.INBOX,
        idempotency=data / api.commands_dir / IDEMPOTENCY,
        idempotency_ttl_seconds=api.idempotency_key_ttl_seconds,
        status_stale_seconds=api.status_stale_seconds,
        poll_seconds=api.poll_seconds,
        max_request_body_bytes=api.max_request_body_bytes,
        request_timeout_seconds=api.request_timeout_seconds,
        live=live.LiveSettings(
            max_sockets=api.live_max_sockets,
            max_sockets_per_device=api.live_max_sockets_per_device,
            beat_seconds=api.live_beat_seconds, silent_seconds=api.live_silent_seconds,
            auth_recheck_seconds=api.live_auth_recheck_seconds,
            read_workers=api.live_read_workers, fast_read_workers=api.live_fast_read_workers,
            max_frame_bytes=api.live_max_frame_bytes,
            max_watches=api.live_max_watches, frames_per_minute=api.live_frames_per_minute,
            send_timeout_seconds=api.live_send_timeout_seconds,
            fast_watch_paths=api.live_fast_watch_paths,
            fast_watch_seconds=api.live_fast_watch_seconds,
            watch_seconds=api.live_watch_seconds),
        max_pending_commands=api.max_pending_commands,
        history=HistoryPaths.from_config(cfg),
        decisions=DecisionLog.from_config(cfg).directory,
        shown=shown_settings(cfg),
        strategies_root=cfg.root,
        account_path=data / api.account_file,
        broker_accounts_path=data / api.broker_accounts_file,
        broker_path=data / api.broker_file,
        key_states={name: Path(env.credential_state_file)
                    for name, env in cfg.environments.items() if env.credential_state_file},
        real_money=frozenset(name for name, env in cfg.environments.items()
                             if env.requires_owner_authorization),
        account_stale_seconds=api.account_stale_seconds,
        quotes_path=data / api.quotes_file,
        live_activity_path=data / cfg.live_activity.state_file,
        live_activity_on=cfg.live_activity.enabled,
        simulation=SimulationPaths.from_config(cfg),
        observer_trades_max_rows=api.observer_trades_max_rows,
        universe=DiscoverySettings.from_config(cfg),
        journal_rows=api.journal_rows,
        devices_enabled=api.devices_enabled,
        onboarding_path=data / api.onboarding_file,
        recovery_path=data / api.account_recovery_file,
        sign_out_limit=api.device_sign_out_limit,
        sign_out_window_seconds=api.device_sign_out_window_seconds,
        device_addresses=api.device_addresses_enabled,
        places_file=cfg.root / api.device_places_file if api.device_places_file else None,
        places_attribution=api.device_places_attribution,
        advisor_dir=data / cfg.advisor.proposals_dir,
        advisor_runs=api.advisor_runs,
        closeness_places=api.watching_closeness_decimal_places,
        check_places=api.check_decimal_places,
        change_pct_places=api.flow_change_pct_decimal_places,
        performance_max_range_days=api.performance_max_range_days,
        performance_decimal_places=api.performance_decimal_places,
        chart=ChartSettings.from_config(cfg),
        chart_live=LiveChartSettings.from_config(cfg),
        after=AfterSettings(minutes, api.after_r_decimal_places,
                            (cfg.root / cfg.session.calendar_file).parent),
        jobs=JobsSettings.from_config(cfg),
        schedule=ScheduleSettings.from_config(cfg),
        system=SystemSettings.from_config(cfg),
        readiness=ReadinessSettings.from_config(cfg),
        alerts=AlertsSettings.from_config(cfg),
        history_simulation=_history_simulation(cfg, config_path),
        lab=LabReplaySettings.from_config(cfg, config_path),
        start=StartSettings.from_config(cfg),
        trade_whatif=trade_whatif.TradeWhatIfSettings.from_config(cfg),
        live_trading=_live_trading(cfg, config_path),
        config_file=config_path,
        config_root=cfg.root,
        config_digest=cfg.digest,
        settings_schema_file=cfg.root / api.settings_schema_file,
        settings_history=data / api.settings_history_file,
        settled_dir=data / api.settled_cache_dir / cfg.environment_name,
        settled_memory_days=api.settled_memory_days,
        settled_disk_days=api.settled_disk_days,
        past_day_build_timeout_seconds=api.past_day_build_timeout_seconds,
        warm_min_free_disk_mb=cfg.runtime.disk_clear_free_mb,
    )


def shown_settings(cfg: Config) -> SettingsV1:
    """The config numbers clients show, exactly as loaded, and who decides: the model, or the
    active strategy as its strategy.toml declares it (null with a cause code when that file is
    unreadable)."""
    risk, session = cfg.risk, cfg.session
    try:
        identity = ((MODEL_STRATEGY, cfg.model.version) if cfg.model.enabled
                    else read_identity(cfg.root, cfg.strategy.active))
        decider, decider_cause = contract.strategy_decider(*identity), None
    except ObserverError:
        decider, decider_cause = None, contract.DECIDER_UNREADABLE
    return SettingsV1(
        environment=cfg.environment_name,
        active_strategy=cfg.strategy.active,
        observers=tuple(cfg.strategy.observers),
        risk=RiskSettings(
            planned_loss_usd=Decimal(risk.planned_loss_usd),
            position_notional_cap_usd=Decimal(risk.position_notional_cap_usd),
            max_daily_loss_usd=Decimal(risk.max_daily_loss_usd),
            max_open_positions=risk.max_open_positions,
            max_quote_age_seconds=Decimal(risk.max_quote_age_seconds),
            min_daily_room_usd=Decimal(risk.min_daily_room_usd),
            max_weekly_loss_usd=Decimal(risk.max_weekly_loss_usd),
            stop_out_streak_limit=risk.stop_out_streak_limit),
        session=SessionSettings(
            timezone=session.timezone,
            last_entry_minutes_before_close=session.last_entry_minutes_before_close,
            flatten_minutes_before_close=session.flatten_minutes_before_close,
            half_days_enabled=session.half_days_enabled),
        status_stale_seconds=cfg.api.status_stale_seconds,
        poll_seconds=cfg.api.poll_seconds,
        broker_read_max_age_seconds=cfg.orders.broker_read_max_age_seconds,
        broker_read_warn_seconds=cfg.api.broker_read_warn_seconds,
        live_quote_max_age_seconds=cfg.api.live_quote_max_age_seconds,
        quotes_poll_seconds=cfg.api.quotes_poll_seconds,
        command_max_age_seconds=cfg.api.command_max_age_seconds,
        decider=decider,
        decider_cause=decider_cause,
    )


def _now() -> datetime:
    return datetime.now(UTC)


class ApiServer(ThreadingHTTPServer):
    daemon_threads = True
    # The readers and their caches; the phone's listener shares the local one's.
    captured_bars: CapturedBarsDays
    history: History
    decisions: DecisionCache
    observer_results: ObserverResults
    screener_chips: flow.ScreenerChips
    discovery_day: symbols.DiscoveryDay
    skipped: SkippedAfter
    warmer: PastDayWarmer
    settled: settled.SettledAnswers
    code_key: str  # api/settled.py code_key: the running code, part of every settled key

    def __init__(self, settings: ApiSettings, clock: Callable[[], datetime] = _now, *,
                 remote: bool = False, inbox_lock: threading.Lock | None = None,
                 start_lock: threading.Lock | None = None,
                 lab: LabReplay | None = None, shared: ApiServer | None = None,
                 listen: bool = True) -> None:
        """`listen` False: no socket is bound (`python -m tickr.api build-day` uses the readers
        only)."""
        self.settings = settings
        self.clock = clock
        # GET /status api_started_at: clients read /settings again when it changes.
        self.started_at = clock()
        self.remote = remote
        # Shared with the other listener so both count the inbox under one lock.
        self.inbox_lock = inbox_lock or threading.Lock()
        # One start at a time across both listeners; its own lock, so a hanging start command
        # never holds back a queued command (emergency, flatten).
        self.start_lock = start_lock or threading.Lock()
        # One redemption at a time, so a pairing code can never yield two tokens.
        self.pair_lock = threading.Lock()
        # Open live-on challenges, one book for both listeners (in memory: a restart voids them).
        step_up = settings.step_up
        # The apps' open live sockets (api/live.py), one registry for both listeners: a sign-out
        # or a refresh on either closes them. Its epoch tells the apps every rev restarted.
        self.live = shared.live if shared is not None else live.Registry(settings.live)
        self.live_epoch = shared.live_epoch if shared is not None else live.new_epoch()
        # The live trading switch (api/livetrading.py), one for both listeners; None: no
        # environment can be turned on, and its routes answer 404.
        self.live_trading: LiveTrading | None = shared.live_trading if shared is not None \
            else None if settings.live_trading is None else settings.live_trading()
        self.challenges = shared.challenges if shared is not None else stepup.ChallengeBook(
            lifetime_seconds=step_up.challenge_seconds, challenge_bytes=step_up.challenge_bytes,
            max_open=step_up.max_open)
        # Open device-places challenges (api/stepup.py), apart from live-on's so neither replaces
        # the other's; one book for both listeners, in memory.
        self.place_challenges = shared.place_challenges if shared is not None \
            else stepup.ChallengeBook(lifetime_seconds=step_up.challenge_seconds,
                                      challenge_bytes=step_up.challenge_bytes,
                                      max_open=step_up.max_open)
        # Open challenges for cancelling an account's recovery, apart from the other two books.
        self.recovery_challenges = shared.recovery_challenges if shared is not None \
            else stepup.ChallengeBook(lifetime_seconds=step_up.challenge_seconds,
                                      challenge_bytes=step_up.challenge_bytes,
                                      max_open=step_up.max_open)
        # The IP-to-city file the places are named from (api/places.py), opened once.
        self.places = shared.places if shared is not None else places.PlaceBook(
            settings.places_file)
        # DPoP nonces and the proofs taken (in memory: a restart voids every nonce).
        self.proofs = dpop.ProofBook(origin=settings.bound_sessions.origin,
                                     nonce_seconds=settings.bound_sessions.nonce_seconds)
        # When each sign-in (its family) last raised the alert that its bound token came without
        # its key; under pair_lock.
        self.unproven_alerts: dict[str, datetime] = {}
        # The alert for a command that raises risk (see _risk_used); one Alerter for both
        # listeners (set by python -m tickr.api; None = no alert, as in most tests).
        self.alerter: Alerter | None = shared.alerter if shared is not None else None
        # Guards that one Alerter, so it is shared with it: both listeners alert under one lock.
        self.alert_lock = shared.alert_lock if shared is not None else threading.Lock()
        # The one holder of tickr-auth's authority checkpoint (api/authsync.py), shared by both
        # listeners and the revoke listener; None while [api] auth_sync_enabled is false.
        sync = settings.auth_sync
        self.reconciler: authsync.Reconciler | None = shared.reconciler if shared is not None \
            else None if sync is None else authsync.Reconciler(sync.checkpoint, sync.freshness)
        # The last revoke alert per account (api/revoke.py): a retry that changes nothing is
        # not alerted again.
        self.revoke_alerted: dict[str, str] = {}
        # One onboarding write at a time across both listeners (api/onboarding.py).
        self.onboarding_lock = shared.onboarding_lock if shared is not None else threading.Lock()
        # One reader or writer of the open recoveries at a time (api/accountrecovery.py).
        self.recovery_lock = shared.recovery_lock if shared is not None else threading.Lock()
        # Each account's recovery already alerted, for a notice that is refused and sent again
        # (api/revoke.py, tell_recovery, under the lock above).
        self.recovery_alerted: dict[str, accountrecovery.Recovery] = {}
        # DELETE /devices calls per calling sign-in (api/devicelist.py), shared by both listeners.
        self.sign_outs = shared.sign_outs if shared is not None else devicelist.SignOutBudget(
            settings.sign_out_limit, settings.sign_out_window_seconds)
        # The remote port's failed-authentication budgets per client address (api/authlimit.py).
        self.auth_limits = {
            TOKEN_ROUTE_KIND: authlimit.AuthLimiter(
                settings.auth_failures, settings.auth_window_seconds,
                settings.auth_max_addresses),
            PAIR_ROUTE_KIND: authlimit.AuthLimiter(
                settings.pair_failures, settings.pair_window_seconds,
                settings.auth_max_addresses),
        }
        # Called with the alert text when an address is blocked; set by `python -m tickr.api`
        # (the `remote-auth-blocked` alert), None in tests and the demo.
        self.auth_alert: Callable[[str], None] | None = None
        self._table_full_logged = {kind: False for kind in self.auth_limits}
        # Shared too, so one replay at a time whichever listener started it.
        self.lab = lab or LabReplay(settings.lab, clock)
        self.history_simulation: Simulation | None = None
        if shared is not None:
            self.history_simulation = shared.history_simulation
        elif not isinstance(settings.history_simulation, str):
            self.history_simulation = Simulation(settings.history_simulation, clock)
        self.page = (STATIC_DIR / "status.html").read_bytes()
        # True in the serving API (make_server(warm=True)): past days are built by a child
        # process only; the phone's listener follows the local one.
        self.past_days_elsewhere = shared.past_days_elsewhere if shared is not None else False
        if shared is not None:
            # The phone's listener reads through the local one's caches: one parse per file.
            self.captured_bars = shared.captured_bars
            self.history = shared.history
            self.decisions = shared.decisions
            self.observer_results = shared.observer_results
            self.screener_chips = shared.screener_chips
            self.discovery_day = shared.discovery_day
            self.skipped = shared.skipped
            self.warmer = shared.warmer
            self.settled = shared.settled
            self.code_key = shared.code_key
            # One chart source for both listeners: the source is
            # attached to the local listener (python -m tickr.api), and the phone reads it too.
            self.chart = shared.chart
            self.chart_live = shared.chart_live  # one set of charted symbols for both
        else:
            # Captured bars by symbol, read on as the bot appends; shared by every reader below.
            self.captured_bars = CapturedBarsDays()
            self.code_key = settled.code_key()
            # One past day built at a time, whichever day, by answers and bars index alike.
            build_lock = threading.RLock()
            # A past day's bars by symbol (GET /days/<date>, /bars) indexed on disk once.
            self.history = History(settings.history, settings.after, self.captured_bars,
                                   settled.DayBarsIndex(settings.settled_dir, self.code_key,
                                                        build_lock))
            # Decision records: today's read on as the bot appends, the last past day's kept.
            self.decisions = DecisionCache(DecisionLog(settings.decisions))
            self.observer_results = ObserverResults(
                settings.simulation, settings.observer_trades_max_rows, self.captured_bars)
            self.screener_chips = flow.ScreenerChips(settings.universe,
                                                     settings.change_pct_places)
            self.discovery_day = symbols.DiscoveryDay()  # GET /symbols and /movers
            self.skipped = SkippedAfter(settings.simulation, settings.after.minutes,
                                        settings.check_places, self.captured_bars)
            # Past days built ahead of the first pick (api/warm.py).
            self.warmer = PastDayWarmer(self.past_days_to_keep, self.past_day_done,
                                        self.build_past_day_ahead, self.quiet, WARM_ERRORS)
            # Past days' answers built once and kept (api/settled.py).
            self.settled = settled.SettledAnswers(
                settings.settled_dir, settings.settled_memory_days, settings.settled_disk_days,
                build_lock)
            # No source until one is attached (python -m tickr.api, or the demo's world).
            self.chart = Chart(settings.chart)
            self.chart_live = LiveCharts(settings.chart_live)
        self.start_runner = run_command  # runs [api] start_bot_command; replaced in tests
        port = settings.remote_port if remote else settings.port
        super().__init__((settings.host, port), Handler, bind_and_activate=listen)

    def void_challenges(self, name: str) -> None:
        """Void every open challenge of `name`, of every purpose: no challenge outlives its
        device's sign-in."""
        self.challenges.void(name)
        self.place_challenges.void(name)
        self.recovery_challenges.void(name)

    def auth_blocked(self, kind: str, key: str) -> None:
        """One log line and the `remote-auth-blocked` alert when `key` used up its `kind`
        budget. The address is the caller's (never a token or code); `kind` names the budget."""
        limiter = self.auth_limits[kind]
        self._report_block(f"address {key} refused on the remote port for up to "
                           f"{limiter.window} s after {limiter.failures} "
                           f"{authlimit.failed_checks(kind)}")

    def auth_table_full(self, kind: str, refused: bool) -> None:
        """Once per spell: the `kind` table is full of addresses that still count, so new
        addresses are refused (fail closed) until one ages out."""
        limiter = self.auth_limits[kind]
        if not refused:
            if self._table_full_logged[kind] and len(limiter) < limiter.max_addresses:
                self._table_full_logged[kind] = False
            return
        if self._table_full_logged[kind]:
            return
        self._table_full_logged[kind] = True
        self._report_block(f"{authlimit.TABLE_FULL}: the {kind} table "
                           f"holds {limiter.max_addresses} addresses with failed checks inside "
                           f"{limiter.window} s")

    def _report_block(self, text: str) -> None:
        sys.stderr.write(f"api: auth limit: {text}\n")
        if self.auth_alert is not None:
            self.auth_alert(text)

    def past_days_to_keep(self, today: date) -> list[date]:
        """The past days built ahead (api/warm.py): the newest days, as many as the disk keeps,
        among those with captured bars and those the disk holds answers of (a day without bars
        that was picked: after a release its kept answers too are built again). The days with
        bars come first. A day beyond that number is not listed: its build would be deleted by
        the next day's."""
        bars = set(self.history.past_days_with_bars(today))
        found = sorted(bars.union(d for d in self.settled.days() if d < today), reverse=True)
        newest = found[:self.settings.settled_disk_days]
        return sorted(newest, key=lambda day: day not in bars)  # stable: newest first in each

    def past_day_kept(self, day: date, today: date) -> bool:
        """Whether a pick of past day `day` parses nothing: every answer of `settled.ROUTES`
        and the day's bars index are on disk, built by the present release."""
        key = self.settled_key(day, today)
        return (key is not None and self.settled.kept(day, key)
                and self.history.bars_indexed(day, today))

    def quiet(self) -> bool:
        """Whether past days other than the newest may be built ahead now: outside the bot's
        trading day (pre-market open to extended close), so the CPU stays the bot's, and with
        `[runtime] disk_clear_free_mb` free on the data volume, so this list never brings the
        bot's disk-low fence. The newest past day is built whatever this says.
        False when the calendar or the disk cannot say."""
        now = self.clock()
        try:
            if self.history.in_trading_day(now):
                return False
            free = shutil.disk_usage(self.settings.history.database.parent).free
        except (HistoryUnavailable, OSError):
            return False
        return free // BYTES_PER_MB >= self.settings.warm_min_free_disk_mb

    def past_day_done(self, day: date, today: date) -> bool:
        """Whether building past day `day` ahead would add nothing: it is kept, or a build from
        the same inputs already failed to keep it whole (a damaged file, a date the calendar does
        not cover) and would again. Its own requests still build what is missing."""
        key = self.settled_key(day, today)
        return self.past_day_kept(day, today) or (
            key is not None and self.settled.tried(day, key))

    def build_past_day_ahead(self, day: date, today: date) -> None:
        """The warmer's build of `day` (api/warm.py): in a child process in the serving API. A
        day it could not keep whole is marked, so it is not built again until an input changes
        (`past_day_done`)."""
        key = self.settled_key(day, today)  # before the build: a later input change is a new key
        try:
            if self.past_days_elsewhere:
                self.build_past_day_in_child(day, today)
            else:
                self.warm_past_day(day, today)
        finally:
            if key is not None and not self.past_day_kept(day, today):
                self.settled.mark_tried(day, key)

    def warm_past_day(self, day: date, today: date) -> None:
        """Builds what a pick of past day `day` reads: every answer of `settled.ROUTES`, from one
        parse, and its captured bars by symbol (GET /days/<date>, /bars), kept
        on disk (api/settled.py). What is already kept is not built again. A route that fails or
        may not be kept is logged and left to its own request, which answers the cause. The whole
        warm holds the past-day build lock, so requests for any past day wait for it instead of
        parsing beside it."""
        with self.settled.build_lock:
            try:
                key = self.settled_key(day, today)
                if key is not None and not self.settled.kept(day, key):
                    self._build_routes(day, today, key)
                self.history.index_bars(day, today)
            finally:
                self.release_past_day()

    def build_past_day_in_child(self, day: date, today: date) -> None:
        """The warm of `day` (`warm_past_day`) run by a child process, `python -m tickr.api
        build-day`, which writes the day's answers and bars index to disk (api/settled.py) and
        ends. Parsing a past day takes hundreds of MB; in this process that memory stayed with
        it after the parse was dropped (CPython keeps freed memory), so every start held a past
        day's worth on top of today's. The child's memory goes back to the system when it ends.
        Holds the past-day build lock meanwhile, so a request for a past day waits for the
        child instead of parsing beside it. Raises PastDayBuildFailed."""
        config = self.settings.config_file
        if config is None:
            raise PastDayBuildFailed("no config file to give the child process")
        command = [sys.executable, "-m", "tickr.api", "--config", str(config), BUILD_DAY,
                   "--day", day.isoformat(), "--today", today.isoformat()]
        timeout = self.settings.past_day_build_timeout_seconds
        with self.settled.build_lock:
            try:
                done = subprocess.run(command, stdin=subprocess.DEVNULL, timeout=timeout,
                                      check=False)
            except subprocess.TimeoutExpired:
                raise PastDayBuildFailed(f"build-day did not end within {timeout} s "
                                         "([api] past_day_build_timeout_seconds)") from None
        if done.returncode < 0:  # killed: by the kernel for memory, or by its own alarm
            raise PastDayBuildFailed(f"build-day was killed by signal {-done.returncode}")
        if done.returncode != 0:
            raise PastDayBuildFailed(f"build-day ended with exit code {done.returncode}")

    def build_past_day_elsewhere(self, day: date) -> None:
        """`build_past_day_in_child` for `day` as of this API's New York date now (the bars
        index asks with the day only)."""
        self.build_past_day_in_child(day, ny_date_of(self.clock()))

    def release_past_day(self) -> None:
        """Drop every reader's parse of a past day once its answers and bars index are built
        (they are on disk): the API keeps no past day's files in memory between picks. Today's
        reads are kept; a later request for that past day reads its kept answers, and the few
        routes built per request (a trade's what-if) parse it again."""
        self.captured_bars.release_past()
        self.decisions.release_past()
        self.screener_chips.release_past()
        self.discovery_day.release_past()

    @property
    def allowed_host_headers(self) -> frozenset[str]:
        return frozenset(f"{h}:{self.server_port}" for h in self.settings.allowed_hosts)

    @property
    def allowed_origins(self) -> frozenset[str]:
        return frozenset(f"http://{h}:{self.server_port}" for h in self.settings.allowed_hosts)

    def status_response(self) -> StatusResponseV1:
        now = self.clock()
        status = None
        age = None
        cause = None
        try:
            status = contract.read_status(self.settings.status_path)
        except FileNotFoundError:
            cause = "the bot has not written a status file"
        except (ContractError, OSError) as exc:
            cause = f"status file is invalid ({safe_cause(exc)})"
        if status is not None:
            age = contract.seconds_between(status.written_at, now)
            if age < 0:
                status, age, cause = None, None, "status file is dated in the future"
        stale = age is not None and age > self.settings.status_stale_seconds
        plan, plan_cause = bot_schedule(self.settings.schedule, now)
        return StatusResponseV1(
            served_at=now,
            status=None if status is None else contract.served_status(
                status, self._run_facts(), self._position_closes(), self._mismatches()),
            age_seconds=age,
            stale=stale,
            unavailable_cause=cause,
            summary=contract.summarize(status, age, stale, cause),
            poll_seconds=self.settings.poll_seconds,
            api_started_at=self.started_at,
            schedule=plan,
            schedule_cause=plan_cause,
        )

    def readiness(self) -> contract.ReadinessV1 | ErrorV1:
        """GET /readiness: the readiness view now (api/readiness.py)."""

        def clean_days(today: date) -> int:
            return sum(1 for day in self.history.days(today).days
                       if day.clean.verdict is contract.CleanVerdict.CLEAN)

        try:
            return readiness_document(self.settings.readiness, self.clock(), clean_days)
        except SchemaUnreadable as exc:
            return ErrorV1("unavailable", exc.cause)

    def _position_closes(self) -> tuple[contract.PositionCloseV1, ...]:
        """The closes under way from the bot's database; none when it cannot be read (display
        only: the positions then show no close)."""
        try:
            return self.history.position_closes()
        except (HistoryUnavailable, sqlite3.Error):
            return ()

    def _mismatches(self) -> tuple[contract.PositionMismatchV1, ...]:
        """The positions the broker disagrees on, from the bot's database; none when it cannot
        be read (display only: the positions then ask nothing)."""
        try:
            return self.history.position_mismatches()
        except (HistoryUnavailable, sqlite3.Error):
            return ()

    def _run_facts(self) -> contract.RunFactsV1 | None:
        """The bot's run facts; None when the file is missing or unreadable (display only: the
        status then shows none of them)."""
        try:
            return contract.read_run_facts(self.settings.run_facts_path)
        except (ContractError, OSError):
            return None

    def account_response(self) -> AccountResponseV1 | ErrorV1:
        """The bot's account-v1 document with its age; an `unavailable` error when the file
        is missing, invalid or dated in the future."""
        now = self.clock()
        try:
            account = contract.read_account(self.settings.account_path)
        except FileNotFoundError:
            return ErrorV1("unavailable", "the bot has not written an account file")
        except (ContractError, OSError) as exc:
            return ErrorV1("unavailable", f"account file is invalid ({safe_cause(exc)})")
        age = contract.seconds_between(account.read_at, now)
        if age < 0:
            return ErrorV1("unavailable", "account file is dated in the future")
        return AccountResponseV1(served_at=now, account=account, age_seconds=age,
                                 stale=age > self.settings.account_stale_seconds)

    def broker_accounts(self) -> contract.BrokerAccountsV1 | ErrorV1:
        """The bot's broker-accounts-v1 file; an `unavailable` error when it is missing or
        invalid."""
        try:
            return contract.read_broker_accounts(self.settings.broker_accounts_path)
        except FileNotFoundError:
            return ErrorV1("unavailable", "the bot has not written a broker accounts file")
        except (ContractError, OSError) as exc:
            return ErrorV1("unavailable", f"broker accounts file is invalid ({safe_cause(exc)})")

    def broker(self) -> contract.BrokerV1 | ErrorV1:
        """The bot's broker-v1 file with the keys entered on the site (api/brokerview.py); an
        `unavailable` error when the file or a key state is invalid, or the file is missing and
        no environment has keys from the site."""
        states = self.settings.key_states
        try:
            try:
                shown = brokerview.with_entered_keys(
                    contract.read_broker(self.settings.broker_path), states)
            except FileNotFoundError:
                if not states:
                    raise
                shown = brokerview.without_bot(states, self.settings.real_money)
            return brokerview.with_live(shown, self.live_trading)
        except (ConfigError, sqlite3.Error, StoreUnusable):
            return ErrorV1("unavailable", LIVE_UNREADABLE)
        except KeyStateRefused as refused:
            return ErrorV1("unavailable", refused.cause)
        except FileNotFoundError:
            return ErrorV1("unavailable", "the bot has not written a broker file")
        except (ContractError, OSError) as exc:
            return ErrorV1("unavailable", f"broker file is invalid ({safe_cause(exc)})")

    def end_live_below(self, account: str, version: int) -> str:
        """End what a sign-in below the account's new security version turned on or was about to
        confirm; "" or why it must be tried again."""
        try:
            if self.live_trading is not None:
                self.live_trading.raise_floor(account, version)
        except (sqlite3.Error, OSError, StoreUnusable) as exc:
            return f"; live trading not ended ({type(exc).__name__})"
        return ""

    def quotes_response(self) -> QuotesResponseV1 | ErrorV1:
        """The bot's quotes-v1 file; an `unavailable` error when it is missing or invalid."""
        try:
            quotes = contract.read_quotes(self.settings.quotes_path)
        except FileNotFoundError:
            return ErrorV1("unavailable", "the bot has not written a quotes file")
        except (ContractError, OSError) as exc:
            return ErrorV1("unavailable", f"quotes file is invalid ({safe_cause(exc)})")
        return QuotesResponseV1(served_at=self.clock(), quotes=quotes)

    def live_activity_response(self) -> LiveActivityV1 | ErrorV1:
        """The Live Activity the watchdog last pushed; an `unavailable` error when its state
        file is invalid or unreadable. None while `[live_activity] enabled` is off: no publisher
        runs then, so a file left live would never be updated or ended (as runtime.offsite)."""
        if not self.settings.live_activity_on:
            return LiveActivityV1(False, None)
        try:
            return contract.read_live_activity(self.settings.live_activity_path)
        except (ContractError, OSError) as exc:
            return ErrorV1("unavailable",
                           f"live activity state file is invalid ({safe_cause(exc)})")

    def start_bot(self) -> BotStartV1 | ErrorV1:
        """POST /commands/start-bot (api/botstart.py), one at a time across both listeners."""
        with self.start_lock:
            try:
                return start_bot(self.settings.start, self.status_response(), self.clock(),
                                 self.start_runner)
            except StartRefused as exc:
                return ErrorV1(exc.error, exc.cause)

    # ------------------------------------------------------------ one day's recorded decisions

    def day_document(self, path: str, day: date, today: date,
                     records: Callable[[Role], tuple[DecisionRecord, ...]]) -> tuple[Any, bool]:
        """(the answer of `path`, one of `settled.ROUTES`, for `day`, built from `records` (the
        day's records of one role), whether it may be kept: False when a transient failure
        decided it). Raises what its reads raise: ObserverError, CaptureError,
        HistoryUnavailable, RecordFileError, OSError."""
        settings = self.settings
        decision_file = self.decisions.log.path(day)
        if path == "/observers":
            identities = tuple(read_identity(settings.strategies_root, folder)
                               for folder in settings.shown.observers)
            observed = records(Role.OBSERVER)
            configured = {name for name, _ in identities}
            results, kept = self.observer_results.results(
                day, today, [r for r in observed if r.decision.strategy in configured],
                decision_file)
            return contract.observers_document(day, identities, observed, results,
                                               self._observer_differences()), kept
        if path == "/skipped":
            return self.skipped.document(day, today, records(Role.ACTIVE), decision_file)
        active = records(Role.ACTIVE)
        if path == "/watching":
            return contract.watching_document(day, active, settings.closeness_places,
                                              settings.check_places), True
        if path == "/flow":
            return self._flow(day, today, active), True
        if path == "/symbols":
            return self._symbols(day, today, active), True
        if path == "/movers":
            return self._movers(day, today, active), True
        raise ValueError(f"{path} is not a route of one day's recorded decisions")

    def settled_key(self, day: date, today: date) -> settled.DayKey | None:
        """The key of a past day's answers (api/settled.py): None for today or a later day, and
        when the inputs cannot be stamped (the answer is then built as for today, not kept)."""
        if day >= today:
            return None
        settings = self.settings
        named = day.isoformat()
        try:
            folders = tuple(settled.folder_contents(settings.strategies_root / STRATEGIES_DIR / f)
                            for f in (settings.shown.active_strategy, *settings.shown.observers))
            inputs = settled.day_key((
                named,
                settled.folder_stamps(settings.decisions / named),
                settled.folder_stamps(settings.history.capture / named),
                settled.file_content(settings.simulation.replay_settings),
                settled.folder_contents(settings.simulation.calendar), folders,
                self.history.entries(day, today)))
        except (HistoryUnavailable, OSError):
            return None
        return settled.DayKey(inputs, settled.day_key((self.code_key, settings.config_digest)))

    def settled_body(self, path: str, day: date, today: date) -> bytes | None:
        """The encoded answer of `path` (one of `settled.ROUTES`) for a past `day`: kept (one
        that another release built from the same records too, without waiting for a build), or
        built now together with the day's other routes and kept. None when `day` is not past
        or its inputs cannot be stamped: the caller then builds it as for today. Raises what
        `day_document` raises for `path`."""
        key = self.settled_key(day, today)
        if key is None:
            return None
        found = self.settled.get(day, key, path) or self.settled.older(day, key, path)
        if found is not None:
            return found
        with self.settled.build_lock:
            found = self.settled.get(day, key, path)  # built while this request waited
            if found is not None:
                return found
            if self.past_days_elsewhere:
                # Never parsed in the serving process (`build_past_day_in_child`): the child
                # builds the whole day, and an answer it could not keep is refused here.
                self.build_past_day_in_child(day, today)
                found = self.settled.get(day, key, path)
                if found is None:
                    route = path  # a route of settled.ROUTES, never a file path
                    raise PastDayBuildFailed(f"the past-day build kept no answer for {route} on "
                                             f"{day.isoformat()} (its cause is in the API log)")
                return found
            try:
                return self._settle(path, day, today, key)
            finally:
                self.release_past_day()

    def _settle(self, path: str, day: date, today: date, key: settled.DayKey) -> bytes:
        """Build every route of `day`, keep the answers that may be kept and return `path`'s."""
        if path not in settled.ROUTES:
            raise ValueError(f"{path} is not a route of one day's recorded decisions")
        answer = self._build_routes(day, today, key)[path]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def _build_routes(self, day: date, today: date,
                      key: settled.DayKey) -> dict[str, bytes | Exception]:
        """Every route's answer or failure for `day`, from one read of its records per role; the
        answers that may be kept are kept, and what is not is logged. A failed route's own
        request builds it again and answers its cause."""
        read: dict[Role, tuple[DecisionRecord, ...] | Exception] = {}

        def records(role: Role) -> tuple[DecisionRecord, ...]:
            if role not in read:
                try:
                    read[role] = self.decisions.day_records(day, today, role)
                except (RecordFileError, OSError) as exc:
                    read[role] = exc
            found = read[role]
            if isinstance(found, Exception):
                raise found
            return found

        def not_kept(route: str, cause: str) -> None:
            sys.stderr.write(f"api past day {day.isoformat()} {route} not kept: {cause}\n")

        answers: dict[str, bytes | Exception] = {}
        kept: dict[str, bytes] = {}
        for route in settled.ROUTES:
            try:
                document, keep = self.day_document(route, day, today, records)
            except (ObserverError, CaptureError, HistoryUnavailable, RecordFileError,
                    OSError) as exc:
                answers[route] = exc
                not_kept(route, safe_cause(exc))
                continue
            body = contract.dumps(document).encode("utf-8")
            answers[route] = body
            if keep:
                kept[route] = body
            else:
                not_kept(route, "a failed read decided part of it")
        try:
            self.settled.put(day, key, kept)
        except OSError as exc:  # memory holds them; the disk copy is only for the next start
            sys.stderr.write(f"settled answers of {day.isoformat()} not written "
                             f"({type(exc).__name__})\n")
        return answers

    def _flow(self, day: date, today: date,
              records: tuple[DecisionRecord, ...]) -> contract.FlowV1:
        settings = self.settings
        path = flow.screener_path(settings.history.capture, day)
        listed, listed_at = self.screener_chips.listed(path, open_tail=day == today)
        chips = flow.recorded_outcomes(listed, listed_at, self.discovery_day.universe(
            symbols.discovery_path(settings.history.capture, day), day == today))
        return flow.flow_document(
            settings.history.environment, day, chips, records,
            self.history.entries(day, today),
            flow.reconcile(day, today, settings.status_path, settings.account_path))

    def _discovery(self, day: date, today: date) -> symbols.DiscoveryFolded:
        return self.discovery_day.read(
            symbols.discovery_path(self.settings.history.capture, day), day == today)

    def _symbols(self, day: date, today: date,
                 records: tuple[DecisionRecord, ...]) -> contract.SymbolsV1:
        settings = self.settings
        chips = self.screener_chips.chips(
            flow.screener_path(settings.history.capture, day), open_tail=day == today)
        return symbols.symbols_document(day, self._discovery(day, today), chips, records,
                                        self.history.entries(day, today),
                                        settings.check_places)

    def _observer_differences(self) -> dict[tuple[str, str], tuple[contract.SettingDifferenceV1,
                                                                    ...]]:
        """Display only: each configured observer folder of the active strategy's name, by the
        (name, version) its file declares now, with the settings where its file differs from
        the active strategy's file. Nothing is imported or built; ObserverError when a file is
        unreadable."""
        settings = self.settings
        root, active_folder = settings.strategies_root, settings.shown.active_strategy
        active_name, _ = read_identity(root, active_folder)
        active = read_values(root, active_folder)
        found: dict[tuple[str, str], tuple[contract.SettingDifferenceV1, ...]] = {}
        for folder in settings.shown.observers:
            identity = read_identity(root, folder)
            if identity[0] == active_name:
                found[identity] = contract.settings_differences(read_values(root, folder), active)
        return found

    def _movers(self, day: date, today: date,
                records: tuple[DecisionRecord, ...]) -> contract.MoversV1:
        settings = self.settings
        found = self._discovery(day, today)
        if day == today:
            toml = read_values(settings.strategies_root, settings.shown.active_strategy)
            return symbols.movers_document(day, found, symbols.mover_rules(toml), records)
        # A past day keeps the thresholds its last decision was made under, never today's.
        version = max(records, key=lambda r: r.time).settings_version if records else None
        recorded = None if version is None else self.history.settings_of(version)
        if recorded is None:
            return symbols.movers_document(day, found, None, records, symbols.RULES_NOT_RECORDED)
        return symbols.movers_document(
            day, found, symbols.mover_rules(recorded["model"].get("strategy", {})), records)

    def enqueue(self, kind: CommandKind, symbol: str | None = None, key: str | None = None,
                mode: contract.StopMode | None = None, account: str | None = None,
                ) -> CommandAcceptedV1 | ErrorV1 | bytes:
        """Queue one command. With an Idempotency-Key already seen within its lifetime the
        first answer comes back as stored bytes and nothing is queued; the same key for a
        different command is a conflict. The command file is written before the key, so a
        crash between the two can at worst queue a repeat, never answer for a command that
        was not queued (every command is idempotent in its effect on the bot)."""
        with self.inbox_lock:
            now = self.clock()
            request: dict[str, Any] = {"kind": kind.value, "symbol": symbol}
            if mode is not None:  # absent without one, so a key stored before modes still matches
                request["mode"] = mode.value
            if account is not None:  # likewise
                request["account"] = account
            if key is not None:
                stored = self._remembered(key, now)
                if stored is not None:
                    if stored["request"] != request:
                        return ErrorV1("conflict", f"{IDEMPOTENCY_HEADER} was already used for "
                                       f"another command ({stored['request']['kind']})")
                    return stored["answer"].encode("utf-8")
            if contract.count_inbox(self.settings.inbox) >= self.settings.max_pending_commands:
                return ErrorV1("too_many_pending",
                               f"{self.settings.max_pending_commands} commands are already "
                               "waiting for the bot")
            command = contract.new_command(kind, now, COMMAND_SOURCE, symbol, mode, account)
            contract.write_command(self.settings.inbox, command)
            state = self.status_response()
            warning = None
            if state.status is None or state.stale:
                then = ("takes effect when the bot runs again" if kind in contract.HELD_KINDS
                        else "runs only if the bot reads it before it expires")
                warning = f"the bot does not look alive ({state.summary}); the command {then}"
            accepted = CommandAcceptedV1(command=command, warning=warning)
            if key is not None:
                self._remember(key, now, request, contract.dumps(accepted))
        return accepted

    def receipt(self, key: str) -> contract.CommandReceiptV1:
        """What a POST /commands/* with `key` was answered, read under the inbox lock so a send
        of the same key in progress is either wholly before or after it; nothing is written.
        A record that cannot be read raises (`internal`), never "not queued"."""
        with self.inbox_lock:
            stored = self._remembered(key, self.clock())
        if stored is None:
            return contract.CommandReceiptV1(queued=False, accepted=None)
        accepted = contract.loads(CommandAcceptedV1, stored["answer"].encode("utf-8"))
        return contract.CommandReceiptV1(queued=True, accepted=accepted)

    def _key_path(self, key: str) -> Path:
        # Hashed: file names stay safe and distinct on a case-insensitive file system.
        return self.settings.idempotency / (hashlib.sha256(key.encode()).hexdigest() + ".json")

    def _remembered(self, key: str, now: datetime) -> dict[str, Any] | None:
        """The stored record of `key` while it is within its lifetime, else None. A record
        that cannot be read raises: the answer is then `internal`, never a second command."""
        try:
            record = json.loads(self._key_path(key).read_text("utf-8"))
        except FileNotFoundError:
            return None
        if record["key"] != key:
            raise ContractError("idempotency record does not match its key")
        return None if self._expired(record, now) else record

    def _expired(self, record: dict[str, Any], now: datetime) -> bool:
        stored_at = contract.parse_time(record["stored_at"])
        return contract.seconds_between(stored_at, now) > self.settings.idempotency_ttl_seconds

    def _remember(self, key: str, now: datetime, request: dict[str, Any], answer: str) -> None:
        contract.write_atomic(self._key_path(key), json.dumps({
            "key": key, "stored_at": contract.format_time(now), "request": request,
            "answer": answer}))
        self._forget_expired(now)

    def _forget_expired(self, now: datetime) -> None:
        """Bound the folder by the configured lifetime, judged by the API's own clock. A file
        that cannot be judged is left alone (a later repeat of its key answers `internal`)."""
        for path in self.settings.idempotency.glob("*.json"):
            try:
                if self._expired(json.loads(path.read_text("utf-8")), now):
                    path.unlink()
            except (OSError, ValueError, KeyError, TypeError):
                continue


# HTTP statuses of a refused caller (bad token, foreign Host or Origin): their access lines
# also carry the Host the caller sent (`Handler.log_request`).
REFUSAL_CODES = frozenset({401, 403})

PUSH_TOKEN = "/push-token"  # POST registers this device's APNs token, DELETE removes it
# GET: the oldest app build per platform this bot serves (app-support-v1). Answered on the
# remote port without a token, so an app can check before it signs in.
APP_SUPPORT = "/app-support"
# GET: the Live Activity the watchdog last pushed (live-activity-v1), for the iPhone app to show
# the same card at once when it has none.
LIVE_ACTIVITY = "/live-activity"
# Every request of the apps names the app: "<platform> <marketing version> (<build>)", for
# example "ios 1.2 (45)". Self-reported: it decides only whether the app is too old, never access.
APP_HEADER = "Tickr-App"
APP_HEADER_VALUE = re.compile(r"^(?P<platform>[a-z]+) [0-9]+(\.[0-9]+)* \((?P<build>[0-9]+)\)$")
# What a too-old app may still do: read the minimum, sign out, and keep or drop its push token.
APP_FLOOR_EXEMPT = frozenset({("GET", APP_SUPPORT), ("DELETE", SESSION_ROUTE),
                              ("POST", PUSH_TOKEN), ("DELETE", PUSH_TOKEN)})
# What a signed-in device may always do whatever the authority checkpoint says: give access up
# (sign out, drop its push token). Nothing here grants anything.
AUTHORITY_EXEMPT = frozenset({("DELETE", SESSION_ROUTE), ("DELETE", PUSH_TOKEN),
                              ("POST", websession.END_ROUTE)})
_ERROR_CODES = {
    "forbidden_host": 403, "forbidden_origin": 403, "not_found": 404,
    "method_not_allowed": 405, "length_required": 411, "payload_too_large": 413,
    "unsupported_media_type": 415, "bad_request": 400, "too_many_pending": 429,
    "internal": 500, "unavailable": 503, "unauthorized": 401, "conflict": 409,
    "auth_rate_limited": 429, "sign_out_rate_limited": 429, "biometric_required": 403,
    "app_update_required": 409,
    # RFC 9449, sections 5 and 8: a DPoP proof that is none, and one that needs a new nonce.
    "invalid_dpop_proof": 400, "use_dpop_nonce": 400,
}
LIVE_UNREADABLE = "the live trading switch cannot be read"
# The body of each live trading route: these texts, no more and no less.
LIVE_FIELDS = {livetrading.INTENT_ROUTE: {"environment"},
               livetrading.CONFIRM_ROUTE: {"environment", "intent_id", "signature"},
               livetrading.OFF_ROUTE: {"environment"}}
CHART_LIVE = "/chart/live"  # the newest minutes of a charted symbol (api/chart_live.py)
LAB_REPLAY = "/lab/replay"  # GET reads, POST starts: outside the command inbox
GET_ROUTES = ("/", "/status", "/commands/pending", RECEIPT_ROUTE, "/schema", "/days", "/bars",
              "/settings", APP_SUPPORT,
              "/explain", "/observers", "/decisions", "/skipped", "/account", BROKER,
              BROKER_ACCOUNTS, "/flow",
              "/watching", "/performance", "/chart", CHART_LIVE, "/jobs", "/system", "/journal",
              "/config", "/readiness",
              "/trades/whatif", "/advisor", "/symbols", "/movers", "/quotes", "/events",
              LIVE_ACTIVITY, LAB_REPLAY, DEVICES_ROUTE, ONBOARDING_ROUTE, RECOVERY_ROUTE,
              "/settings/schema", "/settings/values", "/settings/history", "/alerts")
# The history simulation (api/simulation.py): GET reads, POST starts a run or saves a set, DELETE
# removes a saved set. Outside the command inbox: nothing here reaches the bot.
SIMULATION = "/simulation"
SIMULATION_RUN = "/simulation/run"
SIMULATION_SETS = "/simulation/sets"
SIMULATION_READS = (SIMULATION, SIMULATION_RUN, "/simulation/trades", "/simulation/day",
                    "/simulation/stock")
MAX_NICENESS = 19  # POSIX nice: 19 is the lowest priority (protocol constant)
MAX_PORT = 65535  # TCP ports are 16-bit (protocol constant)
HTML_TYPE = "text/html; charset=utf-8"
# Every HTML page this API serves carries these headers.
PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'unsafe-inline'; "
        "style-src 'unsafe-inline'; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"),
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}
START_BOT = "/commands/start-bot"  # POST only; runs the start command, outside the command inbox
TRADE_WHATIF = "/trades/whatif"  # GET: another version on one trade's day, simulated
# A strategy folder name: one path segment, never "." or "..".
FOLDER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
COUNT_PATTERN = re.compile(r"[1-9][0-9]{0,5}")  # a count in a query
ADVISOR_DECISION = "/advisor/decision"  # POST only: the owner's note on a run, never a command
SETTINGS_VALIDATE = "/settings/validate"  # POST only: checks a draft, writes nothing
SETTINGS_APPLY = "/settings/apply"  # POST only: applies a draft (api/settingsapply.py)
SETTINGS_ROLLBACK = "/settings/rollback"  # POST only: applies an earlier version's values
SETTINGS_HISTORY = "/settings/history"  # GET: every journaled settings version
ALERT_ROUTING = "/alerts/routing"  # PUT only: one cell of the owner's alert routing
DAY_PREFIX = "/days/"
# The GET routes the apps' live socket serves and may watch (api/live.py): every JSON read but the
# page and the minimum app build, which an app reads before it has a token.
LIVE_READS = frozenset(GET_ROUTES + SIMULATION_READS) - {"/", APP_SUPPORT}
# The writes the live socket serves: every command and change the apps send. Sign-in, refresh,
# sign-out, pairing and push tokens stay HTTP (they make or give up the credential, or run while
# the app is in the background).
LIVE_WRITES = frozenset({("POST", path) for path in COMMAND_ROUTES}
                        | {("POST", START_BOT), ("POST", LAB_REPLAY),
                           ("POST", SIMULATION_RUN), ("POST", SIMULATION_SETS),
                           ("DELETE", SIMULATION_SETS), ("DELETE", SIMULATION_RUN),
                           ("POST", ADVISOR_DECISION),
                           ("POST", SETTINGS_VALIDATE), ("POST", SETTINGS_APPLY),
                           ("POST", SETTINGS_ROLLBACK), ("POST", CHALLENGE_ROUTE),
                           *(("POST", path) for path in livetrading.ROUTES),
                           ("PUT", ALERT_ROUTING), ("POST", TOUR_SEEN_ROUTE)})
# Upgrade headers a request run on the socket does not inherit: the upgrade's own, and the body's.
LIVE_DROPPED_HEADERS = frozenset({"connection", "upgrade", "content-length", "content-type",
                                  IDEMPOTENCY_HEADER.lower(), "origin", "cookie"})
# The close code of a check that refused the socket's device, by the error it answered.
LIVE_CLOSES = {"unauthorized": live.REVOKED, "app_update_required": live.APP_TOO_OLD,
               "unavailable": live.UNAVAILABLE}
# The close code the site's page gets for a refusal at its upgrade, by the error it answered
# (`_live_page_guard`).
LIVE_PAGE_CLOSES = {"unauthorized": live.ACCESS_EXPIRED, "unavailable": live.UNAVAILABLE,
                    "auth_rate_limited": live.TOO_MANY}
# Headers a proxy adds to a request it forwards: Caddy adds X-Forwarded-For, -Host and -Proto; the
# rest are other proxies', Tailscale's identity headers among them, so a proxy put in front of the
# port later is recognised too. The remote port's loopback Host is for a client on the same machine
# only: a request carrying any of these came through a proxy, whose Host the remote caller chose,
# so the Simulator's Host is refused for it (protocol constants).
FORWARDING_HEADERS = ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto",
                      "X-Real-IP", "Tailscale-User-Login", "Tailscale-User-Name",
                      "Tailscale-User-Profile-Pic", "Tailscale-Headers-Info")


class BadQuery(ValueError):
    """The query string is not exactly what the route takes; the message is the cause."""


def _query(raw: str, names: frozenset[str],
           optional: frozenset[str] = frozenset()) -> dict[str, str]:
    """Exactly the parameters `names` (those in `optional` may be left out), each once and
    non-empty; anything else is refused."""
    try:
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=bool(raw))
    except ValueError as exc:
        raise BadQuery(f"malformed query string: {type(exc).__name__}") from exc
    found: dict[str, str] = {}
    for name, value in pairs:
        if name not in names:
            raise BadQuery(f"unknown query parameter {name!r}")
        if name in found:
            raise BadQuery(f"query parameter {name!r} given twice")
        if not value:
            raise BadQuery(f"query parameter {name!r} is empty")
        found[name] = value
    missing = sorted(names - optional - set(found))
    if missing:
        raise BadQuery(f"missing query parameters: {', '.join(missing)}")
    return found


def _day(text: str) -> date:
    try:
        return contract.parse_date(text)
    except ContractError as exc:
        raise BadQuery(safe_cause(exc)) from exc


def _time(text: str) -> datetime:
    try:
        return contract.parse_time(text)
    except ContractError as exc:
        raise BadQuery(safe_cause(exc)) from exc


def _days_between(first: str, last: str) -> tuple[date, date]:
    days = _day(first), _day(last)
    if days[0] > days[1]:
        raise BadQuery(f"from {first} is after to {last}")
    return days


class Handler(BaseHTTPRequestHandler):
    server: ApiServer
    server_version = "tickr-api"
    sys_version = ""

    # ------------------------------------------------------------ plumbing

    _client = ""  # the remote port's client address key (api/authlimit.py), set by _guard
    _last_error: str | None = None  # the error code last answered, read by _simulator_authorized
    # CORS headers on every answer to a request from the site's origin (api/websession.py).
    _web_extra: dict[str, str] = {}  # noqa: RUF012 - replaced, never mutated
    # A request run on the live socket (`_live_call`): its answers, kept instead of written, and
    # whether its device was already authorized by the socket (then `_guard` passes it).
    _live_out: list[tuple[int, bytes, str, dict[str, str]]] | None = None
    _live_inner = False
    device_access_expires_at: datetime | None = None  # the bearer's access token's end, if any

    def setup(self) -> None:
        # Before the stdlib applies it to the socket: a client that stops sending (no request
        # line, headers or body) is dropped after this long instead of holding a thread forever.
        self.timeout = float(self.server.settings.request_timeout_seconds)
        super().setup()

    def _send(self, code: int, body: bytes, content_type: str, extra: dict[str, str]) -> None:
        if self._live_out is not None:  # a request run on the live socket: the answer is kept
            self._live_out.append((code, body, content_type, extra))
            return
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in {**self._web_extra, **extra}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, document: Any) -> None:
        self._send(code, contract.dumps(document).encode("utf-8"),
                   f"{JSON_TYPE}; charset=utf-8", {})

    def _error(self, error: str, cause: str, extra: dict[str, str] | None = None) -> None:
        self._last_error = error
        body = contract.dumps(ErrorV1(error, cause)).encode("utf-8")
        self._send(_ERROR_CODES[error], body, f"{JSON_TYPE}; charset=utf-8", extra or {})

    def _guard(self) -> bool:
        if self._live_inner:
            return True  # authorized by the live socket it runs on (`_live_check`)
        self.device_name = ""  # who the token belongs to; set once the request is authorized
        # The SHA-256 of the authorizing token, for a device in the device list (None: the
        # local app or the Simulator); set with the name.
        self.device_sha: str | None = None
        # When that device is signed out unless it refreshes (None: its access does not expire);
        # set with the name.
        self.device_expires_at: datetime | None = None
        self.device_family: str | None = None  # the caller's sign-in (Session.family), if any
        self._web_extra = {}
        host = self.headers.get("Host")
        origin = self.headers.get("Origin")
        web = self.server.settings.web if self.server.remote else None
        # The caller's whole address, kept with its sign-in while [api] device_addresses_enabled
        # (api/devices.py About); None otherwise, or when the proxy names none.
        self._address: str | None = None
        if self.server.remote:
            settings = self.server.settings
            if settings.device_addresses:
                try:
                    self._address = authlimit.client_address(
                        self.client_address[0],
                        self.headers.get_all(authlimit.FORWARDED_FOR) or [],
                        settings.auth_trusted_proxy)
                except (authlimit.BadForwardedFor, ValueError):
                    self._address = None
            try:
                self._client = authlimit.client_key(
                    self.client_address[0], self.headers.get_all(authlimit.FORWARDED_FOR) or [],
                    settings.auth_trusted_proxy, settings.auth_ipv6_prefix_length)
            except authlimit.BadForwardedFor:
                # A proxy that names no client: counted under the proxy itself, never guessed.
                self._client = authlimit.address_key(self.client_address[0],
                                                     settings.auth_ipv6_prefix_length)
                with self.server.pair_lock:
                    refused = self._admit(TOKEN_ROUTE_KIND)
                    if refused is None:
                        self._settle(TOKEN_ROUTE_KIND, failed=True)
                if refused is not None:
                    self._refuse(TOKEN_ROUTE_KIND, refused)
                else:
                    self._error("bad_request", authlimit.BAD_FORWARDED_FOR)
                return False
            # The remote listener: the token is always required; Host guards against rebinding.
            if host is None or not (host in self.server.settings.remote_hosts
                                    or self._simulator_host(host)):
                self._error("forbidden_host", f"Host {host!r} is not allowed")
                return False
            if web is not None and origin == web.origin and host in settings.remote_hosts:
                self._web_extra = websession.cors_headers(web)
                return self._web_guard(web)
            if origin is not None and origin != f"https://{host}":
                self._error("forbidden_origin", f"Origin {origin!r} is not allowed")
                return False
            if self.command == "POST" and self._path() in BODY_CREDENTIAL_ROUTES:
                return True  # the code, grant or refresh token in the body is the credential
            if self.command == "GET" and self._path() == APP_SUPPORT:
                return True  # the same minimum for everyone, needed before sign-in
            return self._authorized(host) and self._app_supported() and self._over_http()
        if host in self.server.allowed_host_headers:
            if origin is not None and origin not in self.server.allowed_origins:
                self._error("forbidden_origin", f"Origin {origin!r} is not allowed")
                return False
            self.device_name = LOCAL_DEVICE
            return True
        self._error("forbidden_host", f"Host {host!r} is not allowed")
        return False

    def _over_http(self) -> bool:
        """On the remote port the apps read and command only over the live socket (GET /live):
        a read or write the socket serves (`LIVE_READS`, `LIVE_WRITES`) sent as plain HTTP is a
        404, answered after its token was checked. HTTP keeps what makes or gives up the
        credential, the push tokens, and `LIVE_ACTIVITY`, which the iPhone reads while it leaves
        the front. The Simulator's paired token on this Mac's loopback keeps HTTP."""
        if self.device_name == SIMULATOR_DEVICE:
            return True
        path = self._path()
        if self.command == "GET" and path != LIVE_ACTIVITY and _live_readable(self.path) \
                or _live_writable(self.command, path):
            self._error("not_found", f"{self.command} {path} is served on the live socket "
                        f"(GET {live.ROUTE}), not as plain HTTP")
            return False
        return True

    def _app_supported(self) -> bool:
        """After authentication on the remote port, before anything is read or recorded: a
        request from an app build below its platform's [api] app_min_build_<platform> gets 409
        `app_update_required`, and so does one without the Tickr-App header while any minimum is
        above 0 (every build that knows a minimum sends it). A malformed header or an unknown
        platform is a 400. `APP_FLOOR_EXEMPT` routes always pass."""
        floors = self.server.settings.app_min_builds
        if not any(floors.values()) or (self.command, self._path()) in APP_FLOOR_EXEMPT:
            return True
        value = self.headers.get(APP_HEADER)
        if value is None:
            self._error("app_update_required", f"this app sends no {APP_HEADER} header: it is "
                        "older than the oldest build this bot serves; update it")
            return False
        match = APP_HEADER_VALUE.match(value)
        if match is None:
            self._error("bad_request", f"{APP_HEADER} must read '<platform> <version> (<build>)'")
            return False
        platform = match["platform"]
        if platform not in floors:
            self._error("bad_request", f"{APP_HEADER} names an unknown platform {platform!r}")
            return False
        build, floor = int(match["build"]), floors[contract.PushPlatform(platform)]
        if build < floor:
            self._error("app_update_required", f"{platform} build {build} is older than build "
                        f"{floor}, the oldest this bot serves; update the app")
            return False
        return True

    def _admit(self, kind: str) -> authlimit.Refused | None:
        """Reserve one `kind` check for this request's client address (None), or the refusal to
        answer with `_refuse`. A pairing code or grant is then never looked at; a device's own
        token is, and only one that matches a device is served all the same. The caller holds
        `pair_lock` (checks are one at a time) and settles every admission with `_settle`."""
        refused = self.server.auth_limits[kind].acquire(self._client)
        self.server.auth_table_full(kind, refused is not None and refused.table_full)
        return refused

    def _refuse(self, kind: str, refused: authlimit.Refused) -> None:
        """429 `auth_rate_limited` with Retry-After: names no credential."""
        cause = ("too many addresses failed authentication recently" if refused.table_full
                 else f"too many failed {kind} checks from this address")
        self._error("auth_rate_limited", f"{cause}; retry after {refused.retry_after} s",
                    {"Retry-After": str(refused.retry_after)})

    def _settle(self, kind: str, failed: bool) -> None:
        if self.server.auth_limits[kind].release(self._client, failed):
            self.server.auth_blocked(kind, self._client)

    def _simulator_host(self, host: str) -> bool:
        """The remote port's own loopback address (host:port it listens on), which the iOS
        Simulator on this Mac reads: answered only while a Simulator token is paired, only for a
        request no proxy forwarded (`FORWARDING_HEADERS`: through a proxy the caller chooses
        the Host), and a paired token is still required."""
        settings = self.server.settings
        return (host == f"{settings.host}:{self.server.server_port}"
                and settings.simulator_token_hash_path.exists()
                and not any(self.headers.get(name) is not None for name in FORWARDING_HEADERS))

    def _authorized(self, host: str) -> bool:
        """A remote request must present a token paired for its Host: a paired device's on the
        proxy's names, the Simulator's on this port's loopback address only, so a copy of the
        Simulator's token (kept in a file on the same machine) opens nothing from outside. The
        token is never logged or echoed."""
        if host not in self.server.settings.remote_hosts:
            return self._simulator_authorized()
        challenge = {"WWW-Authenticate": "Bearer"}
        settings = self.server.settings
        header = self.headers.get("Authorization") or ""
        with self.server.pair_lock, _pairing_lock(settings):
            refused = self._admit(TOKEN_ROUTE_KIND)
            paired: tuple[devices.Device, ...] | Exception = ()
            device = None
            ended: str | None = None
            try:
                paired, device = self._match_device(header)
                if device is not None and device.session is not None:
                    ended = revocation.refused(
                        device.session, revocation.load(settings.revocation_path),
                        revocation.is_web(device))
            except revocation.FloorFileError as exc:
                paired = exc
            finally:  # every answer below for a readable list without a match is a 401
                if refused is None:
                    self._settle(TOKEN_ROUTE_KIND, isinstance(paired, tuple) and device is None)
        # A paired device is served from a blocked address too: many phones share one carrier
        # address, and a stranger's failures behind it must not lock the owner's device out.
        if refused is not None and device is None:
            self._refuse(TOKEN_ROUTE_KIND, refused)
            return False
        if not isinstance(paired, tuple):
            self._device_list_unreadable(paired)
            return False
        if not paired:
            self._error("unauthorized", "nothing is paired here; run `python -m tickr.api "
                        "pair`", challenge)
            return False
        if not header.startswith(BEARER):
            self._error("unauthorized", "a bearer token is required", challenge)
            return False
        if device is None:
            self._error("unauthorized", "the bearer token is not the paired one", challenge)
            return False
        if websession.is_web(device):
            self._error("unauthorized", "a browser session is not a bearer token", challenge)
            return False
        if ended is not None:
            self._error("unauthorized", ended, challenge)
            return False
        if sessions.access_expired(device, self.server.clock()):
            self._error("unauthorized", "the access token has expired; renew it at POST "
                        "/session/refresh", challenge)
            return False
        if device.session is not None and self._authority_refused(
                device.session, device.session.account, device.session.security_version,
                challenge):
            return False
        self.device_name = device.name
        self.device_sha = device.sha256
        # `sessions.refresh` refuses from the earlier of the refresh token's end and the sign-in's
        # end; the refresh token's never passes the sign-in's, so it is the one.
        self.device_expires_at = (None if device.session is None
                                  else device.session.refresh_expires_at)
        self.device_family = None if device.session is None else device.session.family
        self.device_access_expires_at = (None if device.session is None
                                         else device.session.access_expires_at)
        return True

    def _authority_refused(self, session: devices.Session | None, account: str | None,
                           version: int | None, challenge: dict[str, str] | None = None) -> bool:
        """The reconciliation gate (api/authsync.py) for a sign-in, refresh or request of a
        tickr-auth account: True, and the request answered, when the checkpoint refuses
        `account` now. `session` None with an account is a sign-in being redeemed; a session
        with no account is a sign-in made before sessions were bound, which reconciliation
        cannot vouch for. A paired device (no session, no account) is not a tickr-auth sign-in
        and is never gated. Off (no reconciler) gates nothing. A cause that only time or an
        operator clears is 503 (the app keeps its tokens and tries again); an account tickr-auth
        does not let sign in, a security version below the one it holds for the account
        (`version`: the session's or grant's), or an unbound sign-in, is 401, with `challenge`
        (the bearer routes' header; None for a cookie or a credential in the body). A signed-in
        device may always give access up (`AUTHORITY_EXEMPT`)."""
        reconciler = self.server.reconciler
        if reconciler is None or (session is None and account is None):
            return False
        if session is not None and (self.command, self._path()) in AUTHORITY_EXEMPT:
            return False
        cause = UNBOUND_SESSION if account is None else reconciler.refused(account,
                                                                           version=version)
        if cause is None:
            return False
        unauthorized = cause in AUTHORITY_SIGNS_OUT
        self._error("unauthorized" if unauthorized else "unavailable",
                    f"sign-in authority refuses this account now ({cause})",
                    challenge if unauthorized else None)
        return True

    def _web_guard(self, web: websession.WebRules) -> bool:
        """A request from the site's origin: the CSRF header (but for the live socket's upgrade,
        where the browser takes none), an allowed route, no bearer token, and (but for POST
        /web/session, whose grant is the credential) a live web session's cookie."""
        path = self._path()
        if self._live_page(web):
            return self._no_bearer() and self._web_authorized(web)
        if self.headers.get(websession.CSRF_HEADER) != websession.CSRF_VALUE:
            self._error("forbidden_origin", f"a request from the site must carry "
                        f"{websession.CSRF_HEADER}: {websession.CSRF_VALUE}")
            return False
        if not websession.allowed(self.command, path):
            self._error("forbidden_origin", f"{self.command} {path} is not open to the site")
            return False
        if not self._no_bearer():
            return False
        if path == websession.SESSION_ROUTE:
            return True
        return self._web_authorized(web)

    def _no_bearer(self) -> bool:
        if self.headers.get("Authorization") is None:
            return True
        self._error("bad_request", "a request from the site carries no bearer token")
        return False

    def _live_page(self, web: websession.WebRules | None) -> bool:
        """Whether this is the site's page opening its live socket: GET /live with the site's
        exact Origin."""
        return (web is not None and self.command == "GET" and self._path() == live.ROUTE
                and self.headers.get("Origin") == web.origin)

    def _web_authorized(self, web: websession.WebRules) -> bool:
        """The cookie of a live, bound web session. The cookie is never logged or echoed."""
        settings = self.server.settings
        secret = websession.cookie_secret(self.headers.get("Cookie"), web)
        now = self.server.clock()
        with self.server.pair_lock, _pairing_lock(settings):
            refused = self._admit(TOKEN_ROUTE_KIND)
            paired: tuple[devices.Device, ...] | Exception = ()
            device = None
            ended: str | None = None
            try:
                paired, device = self._match_device(f"{BEARER}{secret}" if secret else "")
                if device is not None and not websession.is_web(device):
                    device = None  # an app's token is never a cookie
                if device is not None and device.session is not None:
                    ended = revocation.refused(
                        device.session, revocation.load(settings.revocation_path),
                        revocation.is_web(device))
            except revocation.FloorFileError as exc:
                paired = exc
            finally:
                # Only a cookie that matches nothing is a failed credential: a signed-out tab
                # (no cookie) never spends the address budget the apps' tokens share.
                if refused is None:
                    self._settle(TOKEN_ROUTE_KIND, isinstance(paired, tuple) and device is None
                                 and secret is not None)
        if refused is not None and device is None:  # a known browser is served, as in _authorized
            self._refuse(TOKEN_ROUTE_KIND, refused)
            return False
        if not isinstance(paired, tuple):
            self._device_list_unreadable(paired)
            return False
        if device is None:
            self._error("unauthorized", "no browser session; sign in on the site")
            return False
        if ended is not None:
            self._error("unauthorized", ended)
            return False
        if sessions.access_expired(device, now):
            self._error("unauthorized", "the browser session has ended; sign in on the site")
            return False
        if device.session is not None and self._authority_refused(
                device.session, device.session.account, device.session.security_version):
            return False
        self.device_name = device.name
        self.device_sha = device.sha256
        self.device_expires_at = device.session.access_expires_at if device.session else None
        self.device_family = device.session.family if device.session else None
        # The idle end moves while the page's live socket is open, so the socket's own check
        # (`_live_check`) ends it, not a time fixed at the upgrade.
        self.device_access_expires_at = None
        return True

    def _match_device(self, header: str) -> tuple[tuple[devices.Device, ...] | Exception,
                                                  devices.Device | None]:
        """The paired devices (or why they cannot be read) and the one whose token `header`
        carries, its last-used time recorded; the caller holds the pairing locks."""
        settings = self.server.settings
        try:
            paired = load_devices(settings)
        except (OSError, devices.DeviceFileError) as exc:
            return exc, None
        if not header.startswith(BEARER):
            return paired, None
        device = devices.match(paired, header[len(BEARER):])
        if device is not None:
            now = self.server.clock()
            marked = devices.used(paired, device.name, now, self._address)
            # Any device's use also drops the addresses of sign-ins that ended meanwhile, and of
            # every sign-in once addresses are no longer kept.
            marked = devices.without_ended_addresses(
                marked or paired, now, kept=settings.device_addresses) or marked
            try:
                if marked is not None:
                    _write_private(settings.devices_path, devices.render(marked))
            except OSError as exc:  # the request is still the device's: only the time is lost
                sys.stderr.write(f"api: last-used time of device {device.name!r} not "
                                 f"recorded ({type(exc).__name__})\n")
        return paired, device

    def _device_list_unreadable(self, exc: Exception) -> None:
        """503 for a device list that cannot be read. The cause and the log name the exception's
        type only: its text carries the local path of the file, which never leaves this Mac."""
        kind = type(exc).__name__
        sys.stderr.write(f"api: the paired devices are unreadable ({kind})\n")
        self._error("unavailable", f"device_list_unreadable:{kind}")

    def _simulator_authorized(self) -> bool:
        with self.server.pair_lock:
            refused = self._admit(TOKEN_ROUTE_KIND)
            if refused is None:
                self._last_error = None
                try:
                    return self._simulator_token_matches()
                finally:
                    self._settle(TOKEN_ROUTE_KIND, self._last_error == "unauthorized")
        self._refuse(TOKEN_ROUTE_KIND, refused)
        return False

    def _simulator_token_matches(self) -> bool:
        challenge = {"WWW-Authenticate": "Bearer"}
        path = self.server.settings.simulator_token_hash_path
        try:
            expected = path.read_text("ascii").strip()
        except FileNotFoundError:
            self._error("unauthorized", "nothing is paired here; run `python -m tickr.api "
                        "pair-simulator`", challenge)
            return False
        except (OSError, UnicodeDecodeError) as exc:
            self._error("unavailable",
                        f"the paired token's hash file is unreadable ({type(exc).__name__})")
            return False
        header = self.headers.get("Authorization") or ""
        if not header.startswith(BEARER):
            self._error("unauthorized", "a bearer token is required", challenge)
            return False
        presented = devices.digest(header[len(BEARER):])
        if not hmac.compare_digest(presented, expected):
            self._error("unauthorized", "the bearer token is not the paired one", challenge)
            return False
        self.device_name = SIMULATOR_DEVICE
        return True

    def _path(self) -> str:
        return self.path.split("?", 1)[0]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        sys.stderr.write(f"{self.log_date_time_string()} api {format % args}\n")

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        """The access line names the listener's port, and on a refusal (401, 403) the Host the
        caller sent: which client was refused, and why, is then readable from the log alone.
        The Host is untrusted text, so it is written with repr; no token or header value
        other than the Host is ever written."""
        if isinstance(code, HTTPStatus):
            code = code.value
        line = f'"{self.requestline}" {code} {size} port={self.server.server_port}'
        if code in REFUSAL_CODES:
            line += f" host={self.headers.get('Host')!r}"
        self.log_message("%s", line)

    # ------------------------------------------------------------ methods

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        if self._path() == live.ROUTE and not self._live_inner:
            self._live_upgrade()
            return
        if not self._guard():
            return
        self.server.warmer.on_request(ny_date_of(self.server.clock()))
        try:
            path = self._path()
            if path == "/":
                self._send(200, self.server.page, HTML_TYPE, dict(PAGE_HEADERS))
            elif path == "/status":
                self._json(200, self.server.status_response())
            elif path == APP_SUPPORT:
                floors = self.server.settings.app_min_builds
                self._json(200, contract.AppSupportV1(
                    min_build_ios=floors[contract.PushPlatform.IOS],
                    min_build_macos=floors[contract.PushPlatform.MACOS]))
            elif path == RECEIPT_ROUTE:
                key = self.headers.get(IDEMPOTENCY_HEADER)
                if key is None or not IDEMPOTENCY_KEY.match(key):
                    self._error("bad_request", f"{IDEMPOTENCY_HEADER} must be 1-128 characters "
                                "from A-Z a-z 0-9 . _ : -")
                else:
                    self._json(200, self.server.receipt(key))
            elif path == "/commands/pending":
                pending = contract.pending_commands(self.server.settings.inbox)
                self._json(200, PendingCommandsV1(commands=tuple(pending)))
            elif path == "/schema":
                self._json(200, {name: contract.json_schema(cls)
                                 for name, cls in contract.SCHEMA_TYPES.items()})
            elif path == "/settings":
                self._json(200, self.server.settings.shown)
            elif path == "/config":
                self._config()
            elif path in ("/settings/schema", "/settings/values", SETTINGS_HISTORY):
                self._owner_settings(path)
            elif path in (SETTINGS_VALIDATE, SETTINGS_APPLY, SETTINGS_ROLLBACK):
                self._error("method_not_allowed", "use POST", {"Allow": "POST"})
            elif path == "/jobs":
                self._json(200, jobs_document(self.server.settings.jobs,
                                              self.server.status_response()))
            elif path == "/system":
                self._json(200, system_document(self.server.settings.system,
                                                self.server.status_response()))
            elif path == "/readiness":
                found = self.server.readiness()
                if isinstance(found, ErrorV1):
                    self._error(found.error, found.cause)
                else:
                    self._json(200, found)
            elif path == "/alerts":
                self._json(200, alerts_document(self.server.settings.alerts))
            elif path == ALERT_ROUTING:
                self._error("method_not_allowed", "use PUT", {"Allow": "PUT"})
            elif path == PUSH_TOKEN:
                self._error("method_not_allowed", "use POST or DELETE",
                            {"Allow": "POST, DELETE"})
            elif path == DEVICES_ROUTE:
                self._devices()
            elif path == ONBOARDING_ROUTE:
                self._onboarding(None)
            elif path == RECOVERY_ROUTE:
                self._recovery()
            elif path in (RECOVERY_CHALLENGE_ROUTE, RECOVERY_CANCEL_ROUTE):
                self._error("method_not_allowed", "use POST", {"Allow": "POST"})
            elif path == TOUR_SEEN_ROUTE:
                self._error("method_not_allowed", "use POST", {"Allow": "POST"})
            elif path == "/journal":
                self._json(200, journal_document(self.server.settings.jobs.database,
                                                 self.server.settings.journal_rows))
            elif path == "/events":
                self._events()
            elif path == "/advisor":
                self._json(200, advisor_document(self.server.settings.advisor_dir,
                                                 self.server.settings.advisor_runs))
            elif path == ADVISOR_DECISION:
                self._error("method_not_allowed", "use POST", {"Allow": "POST"})
            elif path == LAB_REPLAY:
                self._json(200, self.server.lab.state())
            elif path == TRADE_WHATIF:
                self._trade_whatif()
            elif path in SIMULATION_READS:
                self._simulation(path)
            elif path == "/explain":
                self._explain()
            elif path in ("/observers", "/decisions", "/skipped", "/flow", "/watching",
                          "/symbols", "/movers"):
                self._recorded_decisions(path)
            elif path == "/account":
                self._account()
            elif path == BROKER:
                self._bot_file(self._broker)
            elif path == BROKER_ACCOUNTS:
                self._bot_file(self.server.broker_accounts)
            elif path == "/quotes":
                self._quotes()
            elif path == LIVE_ACTIVITY:
                self._live_activity()
            elif path == "/chart":
                self._chart()
            elif path == CHART_LIVE:
                self._chart_live()
            elif path in COMMAND_ROUTES or path == START_BOT:
                self._error("method_not_allowed", "use POST", {"Allow": "POST"})
            elif path in ("/days", "/bars", "/performance") or path.startswith(DAY_PREFIX):
                self._history(path)
            else:
                self._error("not_found", f"no resource {path!r}")
        except Exception as exc:  # noqa: BLE001 - one typed answer instead of a dropped socket
            self._error("internal", type(exc).__name__)

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        if not self._guard():
            return
        try:
            path = self._path()
            if path == LAB_REPLAY:
                self._start_lab_replay()
                return
            if path in (SIMULATION_RUN, SIMULATION_SETS):
                self._simulation_change(path)
                return
            if path == START_BOT:
                self._start_bot()
                return
            if path == ADVISOR_DECISION:
                self._advisor_decision()
                return
            if path == SETTINGS_VALIDATE:
                self._validate_settings()
                return
            if path in (SETTINGS_APPLY, SETTINGS_ROLLBACK):
                self._apply_settings(path)
                return
            if path == ALERT_ROUTING:
                self._error("method_not_allowed", "use PUT", {"Allow": "PUT"})
                return
            if path == PUSH_TOKEN:
                self._register_push_token()
                return
            if path == TOUR_SEEN_ROUTE:
                self._onboarding(onboarding.TOUR_SEEN)
                return
            if path == PAIR_ROUTE and self.server.remote:
                self._redeem()
                return
            web = self.server.settings.web if self._web_extra else None
            if web is not None and path == websession.SESSION_ROUTE:
                self._web_sign_in(web)
                return
            if web is not None and path == websession.END_ROUTE:
                self._web_sign_out(web)
                return
            if path == websession.ACTIVE_ROUTE and self._live_inner:
                self._web_active()
                return
            if path == keyrelay.ROUTE and self._live_inner:
                self._broker_key()
                return
            if path == SESSION_ROUTE and self.server.remote:
                self._sign_in()
                return
            if path == REFRESH_ROUTE and self.server.remote:
                self._refresh()
                return
            if path in livetrading.ROUTES and self.server.live_trading is not None:
                self._live_trading(path, self.server.live_trading)
                return
            if path == CHALLENGE_ROUTE and self.server.remote:
                self._challenge()
                return
            if path in (RECOVERY_CHALLENGE_ROUTE, RECOVERY_CANCEL_ROUTE) and self.server.remote \
                    and not self._live_inner:
                self._recovery_cancel(path)
                return
            if path in (PLACES_CHALLENGE_ROUTE, PLACES_ROUTE) and self.server.remote:
                # An app over HTTP; the site's page only on its live socket, which lets the
                # page send these only while `_web_places` allows (an app's socket never may).
                if self._live_inner and self.server.settings.web is not None \
                        and self.device_name.startswith(devices.WEB_PREFIX):
                    self._web_device_places(path, self.server.settings.web)
                elif not self._live_inner and not self.device_name.startswith(
                        devices.WEB_PREFIX):
                    self._device_places(path)
                else:
                    self._error("not_found", f"no resource {path!r}")
                return
            if path not in COMMAND_ROUTES:
                if path in GET_ROUTES + SIMULATION_READS or path.startswith(DAY_PREFIX):
                    self._error("method_not_allowed", "use GET", {"Allow": "GET"})
                else:
                    self._error("not_found", f"no resource {path!r}")
                return
            key = self.headers.get(IDEMPOTENCY_HEADER)
            if key is not None and not IDEMPOTENCY_KEY.match(key):
                self._error("bad_request", f"{IDEMPOTENCY_HEADER} must be 1-128 characters "
                            "from A-Z a-z 0-9 . _ : -")
                return
            body = self._read_json_body()
            if body is None:
                return
            kind = COMMAND_ROUTES[path]
            symbol, mode, account = None, None, None
            if kind is None:
                if set(body) != {"state"} or body["state"] not in ENTRY_STOP_STATES:
                    self._error("bad_request", 'body must be exactly {"state": "on"} or '
                                '{"state": "off"}')
                    return
                kind = ENTRY_STOP_STATES[body["state"]]
            elif kind in (CommandKind.FLATTEN, CommandKind.CANCEL_OWN_ORDERS) and body:
                # null is refused, never read as "everything": a client bug must not widen it.
                if (set(body) != {"symbol"} or not isinstance(body["symbol"], str)
                        or not SYMBOL_PATTERN.match(body["symbol"])):
                    self._error("bad_request", 'body must be {} or {"symbol": "<TICKER>"} '
                                "with the ticker in upper case")
                    return
                symbol = body["symbol"]
            elif kind is CommandKind.SOLD_BY_HAND:
                # The symbol is required: a sale by hand is always of one named position.
                if (set(body) != {"symbol"} or not isinstance(body["symbol"], str)
                        or not SYMBOL_PATTERN.match(body["symbol"])):
                    self._error("bad_request", 'body must be {"symbol": "<TICKER>"} with the '
                                "ticker in upper case")
                    return
                symbol = body["symbol"]
            elif kind is CommandKind.CHOOSE_ACCOUNT:
                # The handle is required and checked for form; the bot checks it is listed.
                if (set(body) != {"account"} or not isinstance(body["account"], str)
                        or not ACCOUNT_HANDLE.match(body["account"])):
                    self._error("bad_request", 'body must be {"account": "<handle>"} with a '
                                "handle from GET /broker-accounts")
                    return
                account = body["account"]
            elif kind is CommandKind.STOP_BOT and body:
                # Only the two modes: anything else is a client bug, never a guess.
                if set(body) != {"mode"} or body["mode"] not in STOP_MODES:
                    self._error("bad_request", 'body must be {}, {"mode": "close_and_stop"} '
                                'or {"mode": "leave_open"}')
                    return
                mode = STOP_MODES[body["mode"]]
            elif body:
                self._error("bad_request", "body must be an empty JSON object {}")
                return
            result = self.server.enqueue(kind, symbol, key, mode, account)
            if isinstance(result, ErrorV1):
                self._error(result.error, result.cause)
                return
            if kind is CommandKind.ENTRY_STOP_OFF:
                self._risk_used("entry-stop off (entries allowed again)")
            elif kind is CommandKind.CHOOSE_ACCOUNT:
                self._risk_used("choose-account (another broker account)")
            if isinstance(result, bytes):
                self._send(202, result, f"{JSON_TYPE}; charset=utf-8", {})
            else:
                self._json(202, result)
        except Exception as exc:  # noqa: BLE001 - one typed answer instead of a dropped socket
            self._error("internal", type(exc).__name__)

    def _start_bot(self) -> None:
        """POST /commands/start-bot with {}: 202 bot-start-v1, or the error with one cause. An
        Idempotency-Key is checked for form only: a repeat is harmless (a running job is never
        restarted, and a running bot is refused)."""
        key = self.headers.get(IDEMPOTENCY_HEADER)
        if key is not None and not IDEMPOTENCY_KEY.match(key):
            self._error("bad_request", f"{IDEMPOTENCY_HEADER} must be 1-128 characters "
                        "from A-Z a-z 0-9 . _ : -")
            return
        body = self._read_json_body()
        if body is None:
            return
        if body:
            self._error("bad_request", "body must be an empty JSON object {}")
            return
        result = self.server.start_bot()
        if isinstance(result, ErrorV1):
            self._error(result.error, result.cause)
        else:
            self._risk_used("start-bot")
            self._json(202, result)

    def _risk_used(self, command: str) -> None:
        """One `risk-command-used` alert for an accepted command that raises risk: the device
        (its name from the device list, never its token or hash), the port and the time. A
        stolen token shows up at once. Never raises: the command is already accepted."""
        alerter = self.server.alerter
        if alerter is None:
            return
        port = REMOTE_PORT if self.server.remote else LOCAL_PORT
        text = (f"{command} by device {self.device_name!r} on the {port} port at "
                f"{contract.format_time(self.server.clock())}; if this was not you, revoke the "
                "device (docs/operations.md, risk-command-used)")
        self._send_alert(AlertKind.RISK_COMMAND_USED, text)

    def _device_session_alert(self, what: str, origin: str | None = None) -> None:
        """One `device-session` alert: a device signed in or out (never a token or grant).
        `origin` is the sign-in (`Session.family`, a public id) the alert is about: the push
        tokens that sign-in registers get no push of it, while the owner's other devices,
        including a later sign-in under the same name, and Telegram do."""
        if self.server.alerter is None:
            return
        self._send_alert(AlertKind.DEVICE_SESSION, (
            f"{what} on the remote port at {contract.format_time(self.server.clock())}; if this "
            "was not you, revoke the device (docs/operations.md, device-session)"), origin)

    def _send_alert(self, kind: AlertKind, text: str, origin: str | None = None) -> None:
        """Raise `kind`, journal-only failures to the log; never raises. `origin`: the sign-in
        the alert is about, left out of the push (`Alerter.alert`)."""
        alerter = self.server.alerter
        if alerter is None:
            return
        try:
            with self.server.alert_lock:
                outcomes = [alerter.alert(kind, text, origin), *alerter.completed()]
            for outcome in outcomes:
                body = outcome.journal_body()
                if body["error"]:
                    sys.stderr.write(f"api: alert {body['kind']} {body['delivery']} "
                                     f"({body['error']})\n")
        except Exception as exc:  # noqa: BLE001 - a failing alert never undoes the command
            sys.stderr.write(f"api: alert {kind.value} failed ({type(exc).__name__})\n")

    def _advisor_decision(self) -> None:
        """POST /advisor/decision with {"run": "<id>", "verdict": "accepted"|"rejected"}:
        record the owner's verdict (a note, nothing is deployed), 200 with advisor-runs-v1;
        404 without such a run, 409 when the run takes no decision."""
        body = self._read_json_body()
        if body is None:
            return
        verdicts = {v.value: v for v in contract.OwnerVerdict}
        if (set(body) != {"run", "verdict"} or not isinstance(body["run"], str)
                or not isinstance(body["verdict"], str) or body["verdict"] not in verdicts):
            self._error("bad_request", 'body must be {"run": "<run id>", "verdict": '
                        '"accepted"} or "rejected"')
            return
        settings = self.server.settings
        try:
            record_decision(settings.advisor_dir, body["run"], verdicts[body["verdict"]],
                            self.server.clock())
        except DecisionRefused as exc:
            self._error("not_found" if exc.missing else "conflict", safe_cause(exc))
            return
        self._json(200, advisor_document(settings.advisor_dir, settings.advisor_runs))

    def do_OPTIONS(self) -> None:  # noqa: N802 - stdlib naming
        """A CORS preflight from the site's origin to a route open to it: 204 with the allowed
        methods and headers; no credential is read and nothing changes. Anything else is guarded
        and refused as before (405)."""
        self._web_extra = {}
        web = self.server.settings.web if self.server.remote else None
        method = self.headers.get("Access-Control-Request-Method") or ""
        if (web is not None and self.headers.get("Origin") == web.origin
                and self.headers.get("Host") in self.server.settings.remote_hosts
                and websession.allowed(method, self._path())):
            self._web_extra = websession.preflight_headers(web)
            self._send(204, b"", "application/json", {})
            return
        self._not_allowed()

    def do_DELETE(self) -> None:  # noqa: N802 - stdlib naming
        if not self._guard():
            return
        try:
            path = self._path()
            if path == PUSH_TOKEN:
                self._remove_push_token()
                return
            if path == DEVICES_ROUTE:
                self._sign_out_devices()
                return
            if path in (SIMULATION_SETS, SIMULATION_RUN):
                self._simulation_answer(200, self._delete_simulation_set
                                        if path == SIMULATION_SETS else self._cancel_simulation)
                return
            if path != SESSION_ROUTE or not self.server.remote:
                self._error("method_not_allowed", "only GET and POST are supported",
                            {"Allow": "GET, POST"})
                return
            self._sign_out()
        except Exception as exc:  # noqa: BLE001 - one typed answer instead of a dropped socket
            self._error("internal", type(exc).__name__)

    def do_PUT(self) -> None:  # noqa: N802 - stdlib naming
        if not self._guard():
            return
        try:
            if self._path() != ALERT_ROUTING:
                self._error("method_not_allowed", "only GET and POST are supported",
                            {"Allow": "GET, POST"})
                return
            self._alert_routing()
        except Exception as exc:  # noqa: BLE001 - one typed answer instead of a dropped socket
            self._error("internal", type(exc).__name__)

    def _alert_routing(self) -> None:
        """PUT /alerts/routing with {"kind": "<alert kind>", "channel": "telegram"|"push",
        "on": true|false}, or a non-empty array of such objects: change those cells of the
        owner's alert routing, all or nothing, 200 alerts-v1; 400 for a body out of shape, an
        unknown kind or channel or the same cell twice, 409 for a critical kind turned off or a
        routing file that cannot be used (nothing is written then). A preference about where
        to be told, never a bot command."""
        body = self._read_json_body(allow_list=True)
        if body is None:
            return
        if isinstance(body, list):
            if not body:
                self._error("bad_request", "body must be a non-empty array of changes")
                return
        elif (set(body) != {"kind", "channel", "on"} or not isinstance(body["kind"], str)
                or not isinstance(body["channel"], str) or not isinstance(body["on"], bool)):
            self._error("bad_request", 'body must be {"kind": "<alert kind>", '
                        '"channel": "telegram" | "push", "on": true | false} or a non-empty '
                        'array of them')
            return
        settings = self.server.settings.alerts
        try:
            routing = (settings.routing.set_many(body) if isinstance(body, list) else
                       settings.routing.set(body["kind"], body["channel"], body["on"]))
        except RoutingRefused as exc:
            bad = exc.cause in (RefusalCause.UNKNOWN_KIND, RefusalCause.UNKNOWN_CHANNEL,
                                RefusalCause.REPEATED_CELL, RefusalCause.BAD_CHANGE)
            self._error("bad_request" if bad else "conflict", safe_cause(exc))
            return
        self._json(200, alerts_document(settings, routing))

    def _push_device(self) -> str:
        """Which device is calling: the name `_guard` authorized (a paired or signed-in device,
        the same across its token refreshes, or the Simulator's), or `LOCAL` for the Mac's own
        app on the local port. Never empty: `_guard` sets it before any route runs."""
        if not self.server.remote:
            return LOCAL
        if not self.device_name:
            raise RuntimeError("no authorized device name")  # answered as a typed 500
        return self.device_name

    @contextlib.contextmanager
    def _holding_name(self) -> Iterator[bool]:
        """Under the pairing locks (the push store's lock is only ever taken inside them):
        whether the caller still holds its device name, so a registration or removal `_guard`
        let in never lands on a holder a revoke, a sign-in or a pairing put there meanwhile.
        A listed device holds it while the list still has its token (the same token digest)
        and, for a sign-in, while the floors still allow it (a raised floor ends it before the
        list drops it). The local app and the Simulator hold their names by their own routes.
        Raises DeviceFileError, FloorFileError or OSError when a file cannot be read."""
        settings = self.server.settings
        with self.server.pair_lock, _pairing_lock(settings):
            name = self._push_device()
            if self.device_sha is None:
                yield True
                return
            holder = next((d for d in load_devices(settings) if d.name == name), None)
            if holder is None or not hmac.compare_digest(holder.sha256, self.device_sha):
                yield False
                return
            yield holder.session is None or revocation.refused(
                holder.session, revocation.load(settings.revocation_path),
                revocation.is_web(holder)) is None

    def _register_push_token(self) -> None:
        """POST /push-token with {"token", "environment", "bundle_id", "platform"} and an
        optional "kind" ("alert" when left out): store this device's APNs token of that kind,
        replacing only that kind's earlier one; 200 push-token-v1. 400 for a token that is not
        hex, an environment that is not a key of [alerts] apns_hosts, a bundle id outside
        [alerts] apns_topics, an unknown kind or another body. The token is never echoed or
        logged."""
        body = self._read_json_body()
        if body is None:
            return
        settings = self.server.settings.alerts
        try:
            token = parse_registration(body, settings.apns_topics, settings.apns_environments,
                                       self.server.clock(), expires_at=self.device_expires_at,
                                       family=self.device_family)
        except BadRegistration as exc:
            self._error("bad_request", safe_cause(exc))
            return
        try:
            with self._holding_name() as holds:
                if not holds:
                    self._error("unauthorized", "this sign-in has ended")
                    return
                settings.push_tokens.register(self._push_device(), token)
        except (OSError, devices.DeviceFileError, revocation.FloorFileError) as exc:
            self._error("unavailable", safe_cause(exc))
            return
        except StoreError as exc:
            self._error("unavailable", f"{safe_cause(exc)}; delete the file to start over")
            return
        self._json(200, push_token_document(token, token.kind))

    def _remove_push_token(self) -> None:
        """DELETE /push-token?kind=<kind>: remove this device's APNs token of that kind ("alert"
        when left out; none stored is fine), 200 push-token-v1 with registered false. 400 for
        an unknown kind, 503 when the token file is unreadable."""
        try:
            query = _query(urlsplit(self.path).query, frozenset({"kind"}), frozenset({"kind"}))
            kind = parse_kind(query.get("kind", contract.PushTokenKind.ALERT.value))
        except (BadQuery, BadRegistration) as exc:
            self._error("bad_request", safe_cause(exc))
            return
        try:
            with self._holding_name() as holds:
                if not holds:
                    self._error("unauthorized", "this sign-in has ended")
                    return
                self.server.settings.alerts.push_tokens.remove(self._push_device(), kind)
        except (OSError, devices.DeviceFileError, revocation.FloorFileError) as exc:
            self._error("unavailable", safe_cause(exc))
            return
        except StoreError as exc:
            self._error("unavailable", f"{safe_cause(exc)}; delete the file to start over")
            return
        self._json(200, push_token_document(None, kind))

    def _redeem(self) -> None:
        """POST /pair with {"code": "<code>"} on the remote port: the one-time pairing code `pair`
        left in the pairing link buys one new bearer token, 200 paired-v1, for the device named
        at `pair` (added, or its earlier token replaced). The code is burnt on success and when
        found expired; a wrong code changes nothing. Push tokens stored under the name are dropped
        before the answer: they were a previous holder's, and the app registers again. A waiting
        code for a reserved name (`devices.RESERVED`, written before `pair` refused one) is
        burnt and refused, 400. Neither the code nor the token is ever logged or echoed in an
        error."""
        body = self._read_json_body()
        if body is None:
            return
        if set(body) != {"code"} or not isinstance(body["code"], str) or not body["code"]:
            self._error("bad_request", 'body must be exactly {"code": "<pairing code>"}')
            return
        settings = self.server.settings
        with self.server.pair_lock, _pairing_lock(settings):
            refused = self._admit(PAIR_ROUTE_KIND)
            if refused is None:
                self._last_error = None
                token, name, left = None, "", ""
                try:
                    redeemed = self._redeem_locked(body["code"])
                    if redeemed is not None:
                        token, name, left = redeemed
                finally:  # every 401 here is a code that failed; a 503 tested none
                    self._settle(PAIR_ROUTE_KIND, self._last_error == "unauthorized")
        if refused is not None:
            self._refuse(PAIR_ROUTE_KIND, refused)
        elif token is not None:
            if left:  # tokens dropped (or not), then the alert, then the answer
                self._device_session_alert(f"device {name!r} paired{left}")
            self._json(200, PairedV1(token=token))

    def _redeem_locked(self, code: str) -> tuple[str, str, str] | None:
        """`_redeem` under the pairing locks, once admitted by the /pair budget: the new token,
        the device name and `drop_push_tokens`' clause, or None once the refusal is answered."""
        settings = self.server.settings
        try:
            waiting = json.loads(settings.pairing_code_path.read_text("ascii"))
            digest = waiting["sha256"]
            name = waiting["name"]
            expires_at = contract.parse_time(waiting["expires_at"])
            if not isinstance(digest, str):
                raise TypeError("sha256")
            if not isinstance(name, str) or not devices.valid_name(name):
                raise ValueError("name")
        except FileNotFoundError:
            self._error("unauthorized", "no pairing is waiting; run `python -m tickr.api "
                        "pair` on the Mac")
            return None
        except (OSError, ValueError, KeyError, TypeError, ContractError) as exc:
            self._error("unavailable",
                        f"the pairing code file is unreadable ({type(exc).__name__})")
            return None
        if self.server.clock() >= expires_at:
            settings.pairing_code_path.unlink(missing_ok=True)
            settings.pairing_path.unlink(missing_ok=True)
            self._error("unauthorized", "the pairing code has expired; run `python -m "
                        "tickr.api pair` on the Mac again")
            return None
        presented = hashlib.sha256(code.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(presented, digest):
            self._error("unauthorized", "the pairing code is not the waiting one")
            return None
        try:
            devices.refuse_reserved(name)
        except devices.ReservedName as exc:
            settings.pairing_code_path.unlink(missing_ok=True)
            settings.pairing_path.unlink(missing_ok=True)
            self._error("bad_request", f"{safe_cause(exc)}: run `python -m tickr.api pair` on the "
                        "Mac again")
            return None
        try:
            paired = load_devices(settings)
        except (OSError, devices.DeviceFileError) as exc:
            self._device_list_unreadable(exc)
            return None
        token = secrets.token_urlsafe(settings.token_bytes)
        device = devices.Device(name, devices.digest(token), self.server.clock(), None)
        _write_private(settings.devices_path,
                       devices.render(devices.with_device(paired, device)))
        settings.pairing_code_path.unlink(missing_ok=True)
        settings.pairing_path.unlink(missing_ok=True)
        return token, name, drop_push_tokens(settings, name)

    def _sign_in(self) -> None:
        """POST /session with {"grant": "<account grant>", "name": "<device name>"} and an
        optional "step_up_key" (api/stepup.py), alone or with Apple's proof of it,
        "step_up_attestation" (api/attest.py), on the remote port: a grant tickr-auth signed for
        one of `[api] remote_signin_accounts` buys one token pair for the device `name` (added,
        or its earlier tokens and step-up key replaced, its push tokens dropped: the app
        registers again), 200 session-v1, and a `device-session` alert. With a DPoP header
        (api/dpop.py), while `[api] bound_sessions_enabled`, the refresh token is bound to the
        key it proves. A
        reserved name (`devices.RESERVED`) is refused, 400. Each grant is redeemed once; a
        refused grant changes nothing and counts against the POST /pair budget. Neither the
        grant nor a token is ever logged or echoed. A proof that does not hold leaves the
        key registered without one: the answer says so, and the log says why."""
        body = self._read_json_body(max_bytes=self.server.settings.step_up.sign_in_bytes)
        if body is None:
            return
        proof = body.get("step_up_attestation")
        if (set(body) not in ({"grant", "name"}, {"grant", "name", "step_up_key"},
                              {"grant", "name", "step_up_key", "step_up_attestation"})
                or ("step_up_attestation" in body and not _is_proof(proof))
                or not isinstance(body["grant"], str)
                or not body["grant"] or not isinstance(body["name"], str)
                or not devices.valid_name(body["name"])
                or not isinstance(body.get("step_up_key", ""), str)):
            self._error("bad_request", 'body must be exactly {"grant": "<grant>", "name": '
                        '"<device name: letters, digits, space, dot, dash, underscore>"} and '
                        'optionally "step_up_key": "<base64 P-256 public key>" and with it '
                        '"step_up_attestation": {"key_id": "<base64>", "object": "<base64>"}')
            return
        sent_key = None
        if "step_up_key" in body:
            try:
                stepup.parse_key(body["step_up_key"])
            except stepup.BadStepUpKey as exc:
                self._error("bad_request", safe_cause(exc))
                return
            sent_key = (body["step_up_key"],
                        None if proof is None else (proof["key_id"], proof["object"]))
        try:
            devices.refuse_reserved(body["name"])
        except devices.ReservedName as exc:
            self._error("bad_request", safe_cause(exc))
            return
        settings = self.server.settings
        with self.server.pair_lock, _pairing_lock(settings):
            refused = self._admit(PAIR_ROUTE_KIND)
            if refused is None:
                self._last_error = None
                issued = account = client = left = key = dpop_proof = None
                try:
                    # The proof is checked before the grant, which is taken once: an app told
                    # to sign a nonce sends the same grant again.
                    bound = settings.bound_sessions.enabled
                    known, dpop_proof = self._proof(SESSION_ROUTE) if bound else (True, None)
                    result = self._sign_in_locked(body["grant"], body["name"], sent_key,
                                                  proof=dpop_proof) if known else None
                    if result is not None:
                        issued, account, client, left, _, family, key = result
                finally:  # every 401 here is a grant that failed; a 503 tested none
                    self._settle(PAIR_ROUTE_KIND, self._last_error == "unauthorized")
        if refused is not None:
            self._refuse(PAIR_ROUTE_KIND, refused)
        elif issued is not None:
            # Tokens were dropped, then the alert is recorded, then the answer: a client never
            # gets ahead of the alert, nor finds a previous holder's push tokens under its name.
            about = "" if key is None else (", step-up key registered" + (
                " and confirmed by Apple" if key.attested else ""))
            if dpop_proof is not None:
                about += ", bound to its device"
            self._device_session_alert(f"device {body['name']!r} signed in with an account grant "
                                       f"(account {account!r}, app {client!r}{about}){left}",
                                       family)
            self._json(200, self._session_answer(issued, key, dpop_proof is not None))

    def _proof(self, route: str) -> tuple[bool, dpop.Proof | None]:
        """The request's DPoP proof, None without one; (False, None) once answered 400. A
        refusal tests no credential, so it counts against no budget."""
        now = self.server.clock()
        try:
            return True, self.server.proofs.check(self.headers.get_all(dpop.HEADER) or [],
                                                  "POST", route, now)
        except dpop.NonceNeeded as exc:
            self._error("use_dpop_nonce", "sign the nonce in the DPoP-Nonce header",
                        {dpop.NONCE_HEADER: exc.nonce})
        except dpop.BadProof as exc:
            self._error("invalid_dpop_proof", exc.cause)
        return False, None

    def _take(self, proof: dpop.Proof) -> bool:
        """Use `proof` up; False once answered 400 because it was used before."""
        if self.server.proofs.take(proof, self.server.clock()):
            return True
        self._error("invalid_dpop_proof", "this proof was used already")
        return False

    def _unproven_alert(self, device: devices.Device) -> None:
        """A bound refresh token came without its device's key: one alert per sign-in in
        `[api] bound_session_alert_seconds`, so repeats cannot flood the owner. The caller holds
        `pair_lock`."""
        if device.session is None:
            return
        now, sent = self.server.clock(), self.server.unproven_alerts
        pause = timedelta(seconds=self.server.settings.bound_sessions.alert_seconds)
        for family in [f for f, at in sent.items() if now - at >= pause]:
            del sent[family]
        if device.session.family in sent:
            return
        sent[device.session.family] = now
        self._device_session_alert(
            f"a copy of the refresh token of device {device.name!r}, without the key of the "
            "device, was refused (the device stays signed in)")

    def _session_answer(self, issued: sessions.Issued, key: stepup.DeviceKey | None,
                        refresh_bound: bool) -> SessionV1:
        now = self.server.clock()
        return SessionV1(
            access_token=issued.access_token,
            access_expires_in=int((issued.access_expires_at - now).total_seconds()),
            refresh_token=issued.refresh_token,
            refresh_expires_in=int((issued.refresh_expires_at - now).total_seconds()),
            step_up_key=key is not None, step_up_attested=key is not None and key.attested,
            refresh_bound=refresh_bound)

    def _device_key(self, sent: SentKey | None, grant: str,
                    now: datetime) -> stepup.DeviceKey | None:
        """The step-up key of a sign-in whose grant holds."""
        if sent is None:
            return None
        step_up_key, proof = sent
        attested = False
        if proof is not None:
            key_id, attestation = proof
            data = attest.client_data(step_up_key, grant)
            try:
                attest.check(key_id, attestation, hashlib.sha256(data).digest(),
                             self.server.settings.step_up.attest, now)
                attested = True
            except attest.AttestRefused as refused:
                sys.stderr.write(f"api: Apple's proof of a step-up key refused: {refused.cause}\n")
        point = stepup.parse_key(step_up_key)
        return stepup.DeviceKey(base64.b64encode(point).decode("ascii"), attested)

    def _sign_in_locked(self, grant: str, name: str, sent_key: SentKey | None,
                        web: websession.WebRules | None = None,
                        proof: dpop.Proof | None = None
                        ) -> tuple[Any, str, str, str, str, str | None,
                                   stepup.DeviceKey | None] | None:
        """`_sign_in` (or, with `web`, `_web_sign_in`) under the pairing locks: the new token
        pair (for the site: the cookie secret), the grant's account and app,
        `drop_push_tokens`' clause for the name, the device name and the new sign-in's family
        (`Session.family`); or None once refused. `proof` names the key to bind the sign-in to."""
        settings = self.server.settings
        rules = settings.signin_rules if web is None else web.signin
        key = settings.signin_key if web is None else web.key
        if rules is None or key is None:
            self._error("unauthorized", "sign-in is off: [api] remote_signin_accounts is empty")
            return None
        now = self.server.clock()
        try:
            checked = signin.check(grant, key, rules, now)
        except signin.SignInRefused as exc:
            self._error("unauthorized", exc.cause)
            return None
        # Before the grant is spent: a refusal here leaves it unused.
        if self._authority_refused(None, checked.account, checked.security_version or 0):
            return None
        try:
            used = _used_grants(settings.signin_used_path, now)
            paired = load_devices(settings)
            floors = revocation.load(settings.revocation_path)
        except (OSError, ValueError, TypeError, ContractError) as exc:
            self._error("unavailable", f"the used-grant file is unreadable ({type(exc).__name__})")
            return None
        except (devices.DeviceFileError, revocation.FloorFileError) as exc:
            self._device_list_unreadable(exc)
            return None
        digest = signin.jti_digest(checked.jti)
        if digest in used:
            self._error("unauthorized", "this grant was used already; sign in again")
            return None
        version = checked.security_version or 0
        # Both keys while the site and the apps sign in through one issuer (`sign_in_keys`).
        keys = sign_in_keys(settings, checked.account, web is not None)
        if version < revocation.highest(floors, keys):
            self._error("unauthorized", "the grant was signed before a security change on the "
                        "account; sign in again")
            return None
        if proof is not None and not self._take(proof):  # leaves the grant unused too
            return None
        key = self._device_key(sent_key, grant, now)
        used[digest] = checked.expires_at
        # The grant is spent before the token exists: a crash between the two loses a grant
        # (the app signs in again), never lets one buy two tokens.
        _write_private(settings.signin_used_path, json.dumps(
            {d: contract.format_time(t) for d, t in sorted(used.items())}) + "\n")
        # The account's floor is written before the device that relies on it: a bound sign-in
        # never exists without its floor (api/revocation.py refuses one that does).
        for floor in keys:
            floors = revocation.raised(floors, floor, version)
        _write_private(settings.revocation_path, revocation.render(floors))
        issued: Any
        if web is None:
            device, issued = sessions.sign_in(name, now, settings.session_lifetimes,
                                              settings.token_bytes,
                                              None if proof is None else proof.key)
        else:
            device, issued = websession.new_device(now, web, settings.token_bytes)
            name = device.name
        about = (devicelist.web_about(self.headers.get("User-Agent"), now, self._address)
                 if web is not None
                 else devicelist.app_about(self.headers.get(devicelist.MODEL_HEADER),
                                           self.headers.get(devicelist.OS_HEADER),
                                           self.headers.get(APP_HEADER), APP_HEADER_VALUE, now,
                                           self._address))
        if device.session is not None:  # a sign-in always has one; the key belongs to it
            device = replace(device, session=replace(
                device.session, step_up_key=None if key is None else key.key,
                step_up_attested=key is not None and key.attested, account=checked.account,
                client=checked.client, security_version=version, about=about))
        # A challenge issued under the earlier sign-in (and key) of this name never serves this one.
        self.server.void_challenges(name)
        kept, ended = revocation.swept(paired, floors)
        # Browser sessions past their idle or absolute end are removed with this write.
        lapsed = tuple(d.name for d in kept
                       if websession.is_web(d) and sessions.access_expired(d, now))
        kept = tuple(d for d in kept if d.name not in lapsed)
        _write_private(settings.devices_path,
                       devices.render(devices.with_device(kept, device)))
        left = drop_push_tokens(settings, name)
        swept = tuple(other for other in ended + lapsed if other != name)
        for other in swept:  # sign-ins a raised floor or a lapse ended, swept here
            self.server.void_challenges(other)
            left += drop_push_tokens(settings, other)
        if swept:  # the owner learns of every sign-in this one removed, not only its own
            left += f"; ended the sign-in of {', '.join(repr(o) for o in swept)}"
        family = None if device.session is None else device.session.family
        return issued, checked.account, checked.client, left, name, family, key

    def _web_sign_in(self, web: websession.WebRules) -> None:
        """POST /web/session with {"grant": "<grant for a web client>"} from the site's origin:
        a grant tickr-auth signed with the web audience opens a browser session, 200 with its
        limits and the session cookie, and a `device-session` alert. Checked and spent exactly
        like POST /session (once, floors first); an app's grant is refused here and a web grant
        at POST /session (their audiences differ). The grant and the cookie are never logged."""
        body = self._read_json_body()
        if body is None:
            return
        if set(body) != {"grant"} or not isinstance(body["grant"], str) or not body["grant"]:
            self._error("bad_request", 'body must be exactly {"grant": "<grant>"}')
            return
        settings = self.server.settings
        with self.server.pair_lock, _pairing_lock(settings):
            refused = self._admit(PAIR_ROUTE_KIND)
            if refused is None:
                self._last_error = None
                result = None
                try:
                    result = self._sign_in_locked(body["grant"], "", None, web)
                finally:
                    self._settle(PAIR_ROUTE_KIND, self._last_error == "unauthorized")
        if refused is not None:
            self._refuse(PAIR_ROUTE_KIND, refused)
            return
        if result is None:
            return
        secret, account, client, left, name, *_ = result
        self._device_session_alert(f"browser {name!r} signed in on the site (account "
                                   f"{account!r}, app {client!r}){left}")
        self._send(200, contract.dumps({"device": name, "idle_seconds": web.idle_seconds,
                                        "expires_in": web.absolute_seconds}).encode("utf-8"),
                   f"{JSON_TYPE}; charset=utf-8",
                   {"Set-Cookie": websession.set_cookie(web, secret)})

    def _web_sign_out(self, web: websession.WebRules) -> None:
        """POST /web/session/end with the session cookie: the browser session ends, 204, the
        cookie is cleared."""
        name = self.device_name
        settings = self.server.settings
        with self.server.pair_lock, _pairing_lock(settings):
            try:
                kept = devices.without(load_devices(settings), name)
            except (OSError, devices.DeviceFileError) as exc:
                self._device_list_unreadable(exc)
                return
            if kept is not None:
                _write_private(settings.devices_path, devices.render(kept))
        self.server.void_challenges(name)
        self._end_live(name, live.Closing(live.REVOKED, "this browser signed out"))
        left = drop_push_tokens(settings, name)
        self._device_session_alert(f"browser {name!r} signed out on the site{left}")
        self._send(204, b"", "application/json", {"Set-Cookie": websession.clear_cookie(web)})

    def _broker_key(self) -> None:
        """POST /broker/key on the page's live socket: the credentials worker's answer. The body
        holds a grant and a sealed key, so nothing of it is logged or put into an error."""
        web = self.server.settings.web
        relay = None if web is None else web.keys
        if relay is None:
            self._error("not_found", f"{keyrelay.ROUTE} is off")
            return
        body = self._read_json_body(max_bytes=relay.max_request_bytes)
        if body is None:
            return
        try:
            answer = keyrelay.relay(relay, body)
        except keyrelay.BadKeyRequest as bad:
            self._error("bad_request", bad.cause)
            return
        except keyrelay.RelayFailed as failed:
            if failed.sent and body["action"] != Action.READ:
                self._risk_used(f"broker key {body['action']} ({body['environment']}), which got "
                                "no answer and may have been carried out,")
            self._error("unavailable", failed.cause)
            return
        if answer.refused is None and body["action"] != Action.READ:
            self._risk_used(f"broker key {body['action']} ({body['environment']})")
        self._json(200, answer)

    def _web_active(self) -> None:
        """POST /web/session/active on the page's live socket, which checked the session just
        before (`_live_check`): the owner did something, so the session's idle end moves; 204."""
        settings = self.server.settings
        web = settings.web
        with self.server.pair_lock, _pairing_lock(settings):
            try:
                paired = load_devices(settings)
            except (OSError, devices.DeviceFileError) as exc:
                self._device_list_unreadable(exc)
                return
            device = next((d for d in paired if d.sha256 == self.device_sha), None)
            if web is None or device is None:
                self._error("unauthorized", "no browser session; sign in on the site")
                return
            moved = websession.touched(device, self.server.clock(), web)
            if moved is not None:
                _write_private(settings.devices_path,
                               devices.render(devices.with_device(paired, moved)))
        self._send(204, b"", "application/json", {})

    def _refresh(self) -> None:
        """POST /session/refresh with {"refresh_token": "<token>"} on the remote port, no bearer
        token: a signed-in device's live refresh token buys a new pair, 200 session-v1; the
        presented token is retired in the same write. A retired token presented again signs the
        device out (a copy may exist) and raises `device-session`. A token bound to a key
        (api/dpop.py) needs a proof by it in the DPoP header and is not retired; without one it
        gets 400 and an alert and ends nothing. Every other refused token is a 401 counted against
        the POST /pair budget; an address over it is refused 429 unless the token names an unbound
        sign-in here or is a bound one's current token (`_no_guess`). Neither token is ever
        logged or echoed."""
        body = self._read_json_body()
        if body is None:
            return
        if set(body) != {"refresh_token"} or not isinstance(body["refresh_token"], str) \
                or not body["refresh_token"]:
            self._error("bad_request", 'body must be exactly {"refresh_token": "<token>"}')
            return
        settings = self.server.settings
        answer: SessionV1 | None = None
        with self.server.pair_lock, _pairing_lock(settings):
            refused = self._admit(PAIR_ROUTE_KIND)
            if refused is None:
                self._last_error = None
                try:
                    known, proof = self._proof(REFRESH_ROUTE)
                    if known:
                        answer = self._refresh_locked(body["refresh_token"], proof)
                finally:  # every 401 here is a refresh token that failed; a 503 tested none
                    self._settle(PAIR_ROUTE_KIND, self._last_error == "unauthorized")
            elif self._no_guess(body["refresh_token"]):
                # The same answer from a blocked address as from any other, so a used token signs
                # the device out there too.
                refused = None
                known, proof = self._proof(REFRESH_ROUTE)
                if known:
                    answer = self._refresh_locked(body["refresh_token"], proof)
        if refused is not None:
            self._refuse(PAIR_ROUTE_KIND, refused)
            return
        if answer is not None:
            self._json(200, answer)

    def _no_guess(self, presented: str) -> bool:
        """Whether a blocked address may present this refresh token: one that names an unbound
        sign-in (its family is random, and a wrong secret ends the sign-in, so there is no second
        try), or a bound sign-in's current one (there a wrong secret ends nothing, so it is a
        guess). False when the device list cannot be read. The caller holds the pairing locks."""
        try:
            _, session = sessions.signed_in(load_devices(self.server.settings), presented)
        except (OSError, devices.DeviceFileError, sessions.RefreshRefused):
            return False
        return session.refresh_key is None or sessions.is_current(session, presented)

    def _refresh_locked(self, presented: str, proof: dpop.Proof | None) -> SessionV1 | None:
        """`_refresh` under the pairing locks: the answer with the new pair, or None once
        refused. A used token or an ended sign-in signs its device out with an alert; a bound token
        without its key is refused with an alert and ends nothing; a token of no device, or never
        issued, does neither."""
        settings = self.server.settings
        try:
            paired = load_devices(settings)
            floors = revocation.load(settings.revocation_path)
        except (OSError, devices.DeviceFileError, revocation.FloorFileError) as exc:
            self._device_list_unreadable(exc)
            return None
        paired, ended = revocation.swept(paired, floors)
        if ended:
            # A sign-in a floor ended never refreshes: it is removed here (its token then belongs
            # to no device), the cleanup a crash after the floor write may have left undone.
            _write_private(settings.devices_path, devices.render(paired))
            for name in ended:
                self.server.void_challenges(name)
                self._end_live(name, live.Closing(live.REVOKED, "this sign-in was ended"))
                left = drop_push_tokens(settings, name)
                self._device_session_alert(f"device {name!r} signed out: a security change on "
                                           f"its account ended its sign-in{left}")
        try:
            renewed, issued = sessions.refresh(paired, presented, self.server.clock(),
                                               settings.session_lifetimes, settings.token_bytes,
                                               None if proof is None else proof.key)
        except sessions.RefreshRefused as exc:
            if exc.revoked is not None:
                self.server.void_challenges(exc.revoked)
                self._end_live(exc.revoked, live.Closing(live.REVOKED, "this sign-in was ended"))
                kept = devices.without(paired, exc.revoked)
                if kept is not None:
                    _write_private(settings.devices_path, devices.render(kept))
                # Tokens are dropped, then the alert is recorded, then the 401: the app never sees
                # its tokens outlive the sign-out, and a client never gets ahead of the alert.
                left = drop_push_tokens(settings, exc.revoked)
                why = ("a refresh token that was already used came back, so a copy of it may "
                       "exist (or the app lost the answer to its own refresh)" if exc.reused
                       else "its sign-in expired")
                self._device_session_alert(f"device {exc.revoked!r} signed out: {why}{left}")
            if exc.unproven is not None:
                self._unproven_alert(exc.unproven)
                self._error("invalid_dpop_proof", exc.cause)
                return None
            self._error("unauthorized", exc.cause)
            return None
        device = next(d for d in renewed if d.sha256 == devices.digest(issued.access_token))
        if device.session is not None:  # an updated app says so at its next refresh
            device = replace(device, session=replace(device.session, about=devicelist.refreshed(
                device.session.about, self.headers.get(devicelist.MODEL_HEADER),
                self.headers.get(devicelist.OS_HEADER), self.headers.get(APP_HEADER),
                APP_HEADER_VALUE)))
            renewed = devices.with_device(renewed, device)
        # Before anything is written: a refusal here leaves the presented refresh token live.
        session = device.session
        bound = session is not None and session.refresh_key is not None
        if bound and proof is not None and not self._take(proof):
            return None
        if self._authority_refused(session, None if session is None else session.account,
                                   None if session is None else session.security_version):
            return None
        # One write, before the answer: it records the new pair and so retires the presented token
        # (a bound one stays, with a later end).
        _write_private(settings.devices_path, devices.render(renewed))
        name = device.name
        # The old access token is gone: its sockets close now, never at a failing re-check.
        self._end_live(name, live.Closing(live.ACCESS_EXPIRED, "this device renewed its token; "
                                          "open a new socket with the new one"))
        try:
            # Under the pairing locks (the store lock is only ever taken inside them).
            settings.alerts.push_tokens.renew(
                name, issued.refresh_expires_at,
                None if device.session is None else device.session.family)
        except (OSError, StoreError) as exc:
            # The refresh stands: at worst the push tokens expire at the old refresh token's
            # end, are dropped, and the app registers again at its next launch.
            sys.stderr.write(f"api: push tokens of device {name!r} not renewed "
                             f"({type(exc).__name__})\n")
        key = None if session is None or session.step_up_key is None else stepup.DeviceKey(
            session.step_up_key, session.step_up_attested)
        return self._session_answer(issued, key, bound)

    def _challenge(self) -> None:
        """POST /commands/challenge with {"kind": "live-on"} on the remote port: 200
        command-challenge-v1, a one-use challenge for this signed-in device (api/stepup.py),
        replacing any it had open. A device without a step-up key gets 403
        `biometric_required` (sign in again from an app with Face ID or Touch ID). Nothing is
        queued and nothing changes trading; the challenge is not logged."""
        body = self._read_json_body()
        if body is None:
            return
        if body != {"kind": str(CommandKind.LIVE_ON)}:
            self._error("bad_request", f'body must be exactly {{"kind": "{CommandKind.LIVE_ON}"}}')
            return
        name = self.device_name
        settings = self.server.settings
        with self.server.pair_lock, _pairing_lock(settings):
            try:
                paired = load_devices(settings)
            except (OSError, devices.DeviceFileError) as exc:
                self._device_list_unreadable(exc)
                return
            device = next((d for d in paired if d.name == name), None)
            if device is None or device.session is None or device.session.step_up_key is None:
                self._error("biometric_required",
                            stepup.CAUSE_TEXT[stepup.StepUpCause.KEY_MISSING])
                return
            issued = self.server.challenges.issue(name, self.server.clock())
        self._json(200, contract.CommandChallengeV1(issued.text, issued.expires_at))

    def _live_trading(self, path: str, switch: LiveTrading) -> None:
        """POST /live-trading/intent, /confirm and /off (api/livetrading.py): 200 live-intent-v1,
        or broker-v1 as it is after the change; `409` with one cause when it is refused. Turning
        off is for every device and needs no confirmation; the others are for a device signed in
        with a step-up key."""
        body = self._read_json_body()
        if body is None:
            return
        fields = LIVE_FIELDS[path]
        if set(body) != fields or not all(isinstance(value, str) for value in body.values()):
            self._error("bad_request", f"body must be exactly {', '.join(sorted(fields))}, texts")
            return
        environment = body["environment"]
        if environment not in switch.environments:
            self._error("bad_request", "live trading cannot be turned on for this environment")
            return
        now = self.server.clock()
        try:
            if path == livetrading.OFF_ROUTE:
                switch.off(environment)
            else:
                # Held to the end: a sign-out or a security change is wholly before or after.
                with self.server.pair_lock, _pairing_lock(self.server.settings):
                    sign_in = self._step_up_session()
                    if sign_in is None:
                        return
                    if path == livetrading.INTENT_ROUTE:
                        self._json(200, switch.intent(environment, sign_in, now))
                        return
                    switch.confirm(environment, body["intent_id"], body["signature"], sign_in,
                                   now)
                self._risk_used(f"live trading on ({environment})")
        except LiveRefused as refused:
            self._error("conflict", livetrading.TEXTS[refused.cause])
            return
        except (ConfigError, sqlite3.Error, StoreUnusable):
            self._error("unavailable", LIVE_UNREADABLE)
            return
        self._bot_file(self._broker)

    def _step_up_session(self) -> devices.Session | None:
        """The asking device's sign-in, with its step-up key; None once an error was answered.
        The caller holds the device list's locks."""
        try:
            paired = load_devices(self.server.settings)
        except (OSError, devices.DeviceFileError) as exc:
            self._device_list_unreadable(exc)
            return None
        session = next((d.session for d in paired if d.sha256 == self.device_sha), None) \
            if self.device_sha is not None else None
        if session is None or session.step_up_key is None:
            self._error("biometric_required", livetrading.NO_KEY)
            return None
        if self.server.settings.step_up.attested_only and not session.step_up_attested:
            self._error("biometric_required",
                        stepup.CAUSE_TEXT[stepup.StepUpCause.UNATTESTED])
            return None
        return session

    # ------------------------------------------------------------ the live socket

    def _live_upgrade(self) -> None:
        """GET /live: open a live socket (api/live.py). Only on the remote port, and only after
        `_guard` authorized the bearer token and the app build exactly as for any request. An
        app sends no Origin header and a browser always does, so one is refused but for the
        site's own, whose page opens it with its session cookie (`_web_guard`) and reads only
        `[api] web_read_routes`. The upgrade is then checked by the WebSocket protocol and the
        socket counted against the caps before `101` is sent."""
        if not self.server.remote:
            self._error("not_found", f"no resource {live.ROUTE!r}")
            return
        web = self.server.settings.web
        page = self._live_page(web)
        if self.headers.get("Origin") is not None and not page:
            self._error("forbidden_origin", "the live socket takes no Origin but the site's")
            return
        if not (self._live_page_guard() if page else self._guard()):
            return
        if self.device_name in ("", LOCAL_DEVICE):
            self._error("unauthorized", "the live socket needs a device's bearer token",
                        {"WWW-Authenticate": "Bearer"})
            return
        settings = self.server.settings.live
        accepted = live.handshake(self.path, self.headers.items(), settings.max_frame_bytes)
        if accepted is None:
            self._error("bad_request", "GET /live needs a WebSocket upgrade (RFC 6455)")
            return
        switching, protocol = accepted
        peer = live.Peer(device=self.device_name,
                         access_expires_at=self.device_access_expires_at,
                         call=self._live_call, authorize=self._live_check,
                         readable=_web_readable(web) if page and web else _live_readable,
                         writable=_web_writable(web) if page and web else _live_writable,
                         yields=page, slow=lambda path: path == keyrelay.ROUTE)
        connection = live.Connection(self.connection, protocol, peer, settings,
                                     self.server.clock, self.server.live_epoch)
        refused = self.server.live.admit(connection)
        if refused is not None:
            self._error("unavailable", refused)
            return
        try:
            self.connection.sendall(switching)
            self.log_request(HTTPStatus.SWITCHING_PROTOCOLS)
            self.close_connection = True
            connection.run()
        finally:
            self.server.live.remove(connection)

    def _live_page_guard(self) -> bool:
        """`_guard` for the site's page. A browser hides a refused upgrade's status from its
        page, so a refusal the page must act on (sign in, or try later) accepts the upgrade and
        closes it at once with a code; any other is answered as plain HTTP. The refused socket
        is never registered and reads nothing. The access line holds the refusal's own status,
        not the 101 the browser was sent."""
        self._live_out = []
        try:
            allowed = self._guard()
            refused = self._live_out
        finally:
            self._live_out = None
        if allowed:
            return True
        code, body, content_type, extra = refused[0]
        closing = LIVE_PAGE_CLOSES.get(self._last_error or "")
        accepted = (None if closing is None else live.handshake(
            self.path, self.headers.items(), self.server.settings.live.max_frame_bytes))
        if closing is None or accepted is None:
            self._send(code, body, content_type, extra)
            return False
        switching, protocol = accepted
        protocol.send_close(closing, self._last_error or "")
        self.log_request(code)
        self.connection.sendall(b"".join([switching, *protocol.data_to_send()]))
        self.close_connection = True
        return False

    def _live_inner_handler(self, method: str, target: str, key: str | None,
                            body: bytes | None) -> Handler:
        """A handler for one request run on this socket: the upgrade's headers (its token and
        app build, never its body's or upgrade's), its device as authorized, and the answer
        kept instead of written. A fresh object per request, so reads run side by side."""
        inner = type(self).__new__(type(self))
        inner.server = self.server
        inner.client_address = self.client_address
        inner.command = method
        inner.path = target
        inner.request_version = self.request_version
        inner.requestline = f"{method} {target} (live)"
        headers = Message()
        for name, value in self.headers.items():
            if name.lower() not in LIVE_DROPPED_HEADERS:
                headers[name] = value
        if key is not None:
            headers[IDEMPOTENCY_HEADER] = key
        if body is not None:
            headers["Content-Type"] = JSON_TYPE
            headers["Content-Length"] = str(len(body))
        inner.headers = headers
        inner.rfile = io.BytesIO(body or b"")
        inner._live_out = []
        inner._live_inner = True
        inner._client = self._client
        inner._web_extra = {}
        inner.device_name = self.device_name
        inner.device_sha = self.device_sha
        inner.device_expires_at = self.device_expires_at
        inner.device_family = self.device_family
        inner.device_access_expires_at = self.device_access_expires_at
        return inner

    def _live_call(self, method: str, target: str, key: str | None,
                   body: bytes | None) -> live.Answer:
        """Run one route for the live socket as the handler runs it over HTTP; its answer."""
        inner = self._live_inner_handler(method, target, key, body)
        getattr(inner, f"do_{method}")()
        return _live_answer(inner._live_out or [])

    def _live_check(self) -> live.Closing | None:
        """The socket's device checked again with the upgrade's token, before every command and
        every `[api] live_auth_recheck_seconds`: still the same device entry and sign-in, not
        revoked, its access token not expired (for the site's page: its session not past its
        idle or absolute end), the sign-in authority and the app floor still allowing it.
        None: allowed. Nothing here counts against the failed-token budget: the
        socket presents no new credential, it only learns whether the one it was opened with
        still holds."""
        inner = self._live_inner_handler("GET", live.ROUTE, None, None)
        if self.device_sha is None:  # the Simulator's token, checked against its hash file
            if not inner._simulator_token_matches():
                return _live_closing(inner._live_out or [])
            return None if inner._app_supported() else _live_closing(inner._live_out or [])
        settings = self.server.settings
        with self.server.pair_lock, _pairing_lock(settings):
            try:
                paired = load_devices(settings)
                floors = revocation.load(settings.revocation_path)
            except (OSError, devices.DeviceFileError, revocation.FloorFileError) as exc:
                return live.Closing(live.UNAVAILABLE,
                                    f"device_list_unreadable:{type(exc).__name__}")
        device = next((d for d in paired if d.sha256 == self.device_sha), None)
        if device is None or device.name != self.device_name or (
                None if device.session is None else device.session.family) != self.device_family:
            return live.Closing(live.REVOKED, "this socket's token is no longer the device's "
                                "(signed out, revoked or renewed)")
        session = device.session
        if session is not None:
            ended = revocation.refused(session, floors, revocation.is_web(device))
            if ended is not None:
                return live.Closing(live.REVOKED, ended)
            if sessions.access_expired(device, self.server.clock()):
                return live.Closing(live.ACCESS_EXPIRED, (
                    "the browser session has ended; sign in on the site"
                    if websession.is_web(device) else
                    "the access token has expired; renew it and open a new socket"))
            if inner._authority_refused(session, session.account, session.security_version):
                return _live_closing(inner._live_out or [])
        if websession.is_web(device):
            return None  # a page has no app build
        return None if inner._app_supported() else _live_closing(inner._live_out or [])

    def _end_live(self, name: str, closing: live.Closing) -> None:
        """Close every live socket of device `name` at once (its sign-out, a refresh, a revoke)."""
        self.server.live.close_device(name, closing)

    def _sign_out(self) -> None:
        """DELETE /session with a device's bearer token: that device's token is revoked, 204.
        The Simulator's token is not a signed-in device and is refused."""
        name = self.device_name
        if name in (LOCAL_DEVICE, SIMULATOR_DEVICE, ""):
            self._error("conflict", "this token is not a signed-in device's")
            return
        settings = self.server.settings
        with self.server.pair_lock, _pairing_lock(settings):
            try:
                kept = devices.without(load_devices(settings), name)
            except (OSError, devices.DeviceFileError) as exc:
                self._device_list_unreadable(exc)
                return
            if kept is not None:
                _write_private(settings.devices_path, devices.render(kept))
        self._signed_out(name, f"device {name!r} signed out")
        self._send(204, b"", "application/json", {})

    def _signed_out(self, name: str, said: str) -> None:
        """After `name` left the registry: its challenge, sockets and push tokens go, then the
        alert is recorded (the caller answers after it, so a client never gets ahead of it)."""
        self.server.void_challenges(name)  # no challenge outlives its device's sign-in
        self._end_live(name, live.Closing(live.REVOKED, "this device signed out"))
        left = drop_push_tokens(self.server.settings, name)
        self._device_session_alert(f"{said}{left}")

    def _my_devices(self) -> tuple[tuple[devices.Device, ...], devicelist.Mine] | None:
        """For GET and DELETE /devices: the registry and the caller's account's sign-ins, or
        None once answered (off, not a bound sign-in, unreadable registry). Call under the
        pairing locks for a change."""
        if self._devices_off():
            return None
        found = self._my_account("has a device list")
        if found is None:
            return None
        paired, account = found
        return paired, devicelist.of_account(paired, account)

    def _my_account(self, what: str) -> tuple[tuple[devices.Device, ...], str] | None:
        """The registry and the caller's tickr.bot account id, or None once answered (409 for a
        caller that is not a bound sign-in, `what` it lacks; 503 for an unreadable registry)."""
        try:
            paired = load_devices(self.server.settings)
        except (OSError, devices.DeviceFileError) as exc:
            self._device_list_unreadable(exc)
            return None
        # The caller is its own registry entry: the token's hash and sign-in family, as at
        # every live re-check. A name alone could by now be another sign-in's.
        me = None if self.device_sha is None else next(
            (d for d in paired if d.name == self.device_name
             and hmac.compare_digest(d.sha256, self.device_sha)), None)
        if me is None or me.session is None or me.session.account is None or (
                me.session.family != self.device_family):
            self._error("conflict", f"only a device signed in with a tickr.bot account {what}")
            return None
        return paired, me.session.account

    def _onboarding(self, mark: str | None) -> None:
        """GET /account/onboarding (`mark` None): 200 onboarding-v1 of the caller's account.
        POST /account/onboarding/tour-seen (`mark` the tour's): set its time once, then the same
        answer; a repeat keeps the first time. 409 for a caller without a tickr.bot account, 503
        for an unreadable mark file (never rewritten)."""
        try:
            _query(urlsplit(self.path).query, frozenset())
        except BadQuery as exc:
            self._error("bad_request", safe_cause(exc))
            return
        if mark is not None:
            body = self._read_json_body()
            if body is None:
                return
            if body:
                self._error("bad_request", "body must be {}")
                return
        found = self._my_account("has onboarding marks")
        if found is None:
            return
        account = found[1]
        path = self.server.settings.onboarding_path
        with self.server.onboarding_lock:
            try:
                marks = onboarding.load(path)
            except (OSError, onboarding.OnboardingFileError) as exc:
                kind = type(exc).__name__
                sys.stderr.write(f"api: the onboarding marks are unreadable ({kind})\n")
                self._error("unavailable", f"onboarding_unreadable:{kind}")
                return
            changed = None if mark is None else onboarding.marked(marks, account,
                                                                 self.server.clock())
            if changed is not None:
                _write_private(path, onboarding.render(changed))
                marks = changed
        self._json(200, onboarding.document(marks, account, self._bot_setup()))

    def _bot_setup(self) -> contract.BotSetupV1 | None:
        """A new user's setup as the bot knows it, until its first status file exists; None on a
        server that does not need a phone to start."""
        settings = self.server.settings
        if not settings.alerts.push_is_main or settings.status_path.exists():
            return None
        try:
            phone = settings.alerts.push_tokens.phone_registered(self.server.clock())
        except StoreError as exc:
            sys.stderr.write(f"api: the push registrations are unreadable ({type(exc).__name__})\n")
            phone = None
        return contract.BotSetupV1(alert_phone=phone)

    def _recovery(self) -> None:
        """GET /signin/recovery: 200 signin-recovery-v1 of the caller's account; 409 for a caller
        without a tickr.bot account."""
        try:
            _query(urlsplit(self.path).query, frozenset())
        except BadQuery as exc:
            self._error("bad_request", safe_cause(exc))
            return
        found = self._my_account("has an account recovery")
        if found is None:
            return
        opened = self._open_recoveries()
        if opened is not None:
            self._json(200, accountrecovery.document(opened.get(found[1])))

    def _open_recoveries(self) -> dict[str, accountrecovery.Recovery] | None:
        """Every account's open recovery, or None once 503 was answered."""
        try:
            with self.server.recovery_lock:
                return accountrecovery.load(self.server.settings.recovery_path)
        except (OSError, accountrecovery.RecoveryFileError) as exc:
            kind = type(exc).__name__
            sys.stderr.write(f"api: the account recoveries are unreadable ({kind})\n")
            self._error("unavailable", f"account_recovery_unreadable:{kind}")
            return None

    def _recovery_cancel(self, path: str) -> None:
        """POST /signin/recovery/challenge {}: 200 command-challenge-v1, a one-use challenge for
        this app sign-in, replacing any it had open. POST /signin/recovery/cancel {"challenge",
        "signature"}, the challenge signed with the sign-in's step-up key over
        `stepup.recovery_cancel_text`: 200 signin-recovery-cancel-v1. The challenge is spent
        whatever the outcome. 409 when no recovery of the account is open (asked first, so the
        app asks for no Face ID in vain), 409 step_up_expired / step_up_invalid, 403
        biometric_required without a usable step-up key (a browser's session never has one)."""
        body = self._read_json_body()
        if body is None:
            return
        fields = frozenset() if path == RECOVERY_CHALLENGE_ROUTE \
            else frozenset({"challenge", "signature"})
        if set(body) != fields or not all(isinstance(v, str) for v in body.values()):
            self._error("bad_request", "body must be exactly {}" if not fields else
                        "body must be exactly challenge, signature, texts")
            return
        now = self.server.clock()
        with self.server.pair_lock, _pairing_lock(self.server.settings):
            found = self._my_account("has an account recovery")
            if found is None:
                return
            session = self._step_up_session()
            if session is None:
                return
            opened = self._open_recoveries()
            if opened is None:
                return
            mine = opened.get(found[1])
            if mine is None:
                self._error("conflict", "no recovery of this account is open")
                return
            if path == RECOVERY_CHALLENGE_ROUTE:
                issued = self.server.recovery_challenges.issue(self.device_name, now)
                self._json(200, contract.CommandChallengeV1(issued.text, issued.expires_at))
                return
            try:
                self.server.recovery_challenges.redeem(body["challenge"], self.device_name, now)
                stepup.verify(stepup.parse_key(session.step_up_key or ""), body["signature"],
                              stepup.recovery_cancel_text(body["challenge"]))
            except stepup.StepUpRefused as refused:
                self._error("conflict", stepup.CAUSE_TEXT[refused.cause])
                return
        self._json(200, contract.SigninRecoveryCancelV1(mine.cancel))

    def _devices_off(self) -> bool:
        """True once answered 404 because `[api] devices_enabled` is false (checked first, so
        an off route answers 404 whatever its query)."""
        if self.server.settings.devices_enabled:
            return False
        self._error("not_found", f"{DEVICES_ROUTE} is off: [api] devices_enabled is false")
        return True

    def _devices(self) -> None:
        """GET /devices: 200 devices-v1, the caller's account's signed-in devices."""
        if self._devices_off():
            return
        try:
            _query(urlsplit(self.path).query, frozenset())
        except BadQuery as exc:
            self._error("bad_request", safe_cause(exc))
            return
        found = self._my_devices()
        if found is not None:
            self._json(200, devicelist.document(found[0], found[1], self.device_name))

    def _device_places(self, path: str) -> None:
        """POST /devices/places/challenge {}: 200 command-challenge-v1, a one-use challenge for
        this app sign-in, replacing any it had open. POST /devices/places {"challenge",
        "signature"}, the challenge signed with the sign-in's step-up key over
        `stepup.places_text` (Face ID or Touch ID): 200 devices-places-v1, the account's sign-ins'
        addresses and their places, for one showing. The challenge is spent whatever the outcome.
        404 while off; 403 biometric_required without a usable step-up key (a browser's session
        never has one); 409 step_up_expired / step_up_invalid. Neither the addresses nor the
        answer is logged or kept; the answer carries Cache-Control: no-store as every answer."""
        settings = self.server.settings
        if not (settings.devices_enabled and settings.device_addresses):
            self._error("not_found", f"{PLACES_ROUTE} is off: [api] devices_enabled and "
                        "device_addresses_enabled must both be true")
            return
        body = self._read_json_body()
        if body is None:
            return
        fields = frozenset() if path == PLACES_CHALLENGE_ROUTE \
            else frozenset({"challenge", "signature"})
        if set(body) != fields or not all(isinstance(v, str) for v in body.values()):
            self._error("bad_request", "body must be exactly {}" if not fields else
                        "body must be exactly challenge, signature, texts")
            return
        now = self.server.clock()
        with self.server.pair_lock, _pairing_lock(settings):
            # A bound sign-in of a tickr.bot account first, then its step-up key.
            found = self._my_devices()
            if found is None:
                return
            mine = found[1]
            session = self._step_up_session()
            if session is None:
                return
            if path == PLACES_CHALLENGE_ROUTE:
                issued = self.server.place_challenges.issue(self.device_name, now)
                self._json(200, contract.CommandChallengeV1(issued.text, issued.expires_at))
                return
            try:
                self.server.place_challenges.redeem(body["challenge"], self.device_name, now)
                stepup.verify(stepup.parse_key(session.step_up_key or ""), body["signature"],
                              stepup.places_text(body["challenge"]))
            except stepup.StepUpRefused as refused:
                self._error("conflict", stepup.CAUSE_TEXT[refused.cause])
                return
        self._json(200, devicelist.places_document(mine, self.server.places,
                                                   settings.places_attribution))

    def _web_device_places(self, path: str, web: websession.WebRules) -> None:
        """The site's page on its live socket: POST /devices/places/challenge {} answers
        command-challenge-v1 whose `challenge` is the binding the page has the owner confirm at
        tickr-auth with a fresh passkey (purpose device-places); POST /devices/places {"proof"}
        brings the places proof tickr-auth signed for it and answers devices-places-v1, once:
        the binding is spent by the first proof that names it. 404 while the page may not ask
        (`_web_places`); 409 for a proof that does not hold, another account's or client's, one
        older than the session's security version, or a binding unknown, used, expired or another
        session's. Neither the proof nor the addresses are logged."""
        rules = web.places
        settings = self.server.settings
        if rules is None or not settings.devices_enabled:
            self._error("not_found", f"no resource {path!r}")
            return
        body = self._read_json_body()
        if body is None:
            return
        fields = frozenset() if path == PLACES_CHALLENGE_ROUTE else frozenset({"proof"})
        if set(body) != fields or not all(isinstance(v, str) for v in body.values()):
            self._error("bad_request", "body must be exactly {}" if not fields else
                        "body must be exactly proof, a text")
            return
        now = self.server.clock()
        with self.server.pair_lock, _pairing_lock(settings):
            found = self._my_devices()
            if found is None:
                return
            paired, mine = found
            me = next(d.session for d in paired if d.name == self.device_name)
            if path == PLACES_CHALLENGE_ROUTE:
                issued = self.server.place_challenges.issue(self.device_name, now)
                self._json(200, contract.CommandChallengeV1(issued.text.rstrip("="),
                                                            issued.expires_at))
                return
            try:
                proof = signin.check_places_proof(body["proof"], web.key, rules, now)
            except signin.SignInRefused as refused:
                self._error("conflict", refused.cause)
                return
            if me is None or (proof.account, proof.client) != (me.account, me.client) \
                    or proof.security_version < (me.security_version or 0):
                self._error("conflict", "the proof is not this browser session's account")
                return
            try:
                binding = proof.binding + "=" * (-len(proof.binding) % 4)
                self.server.place_challenges.redeem(binding, self.device_name, now)
            except stepup.StepUpRefused as refused:
                self._error("conflict", stepup.CAUSE_TEXT[refused.cause])
                return
        self._json(200, devicelist.places_document(mine, self.server.places,
                                                   settings.places_attribution))

    def _sign_out_devices(self) -> None:
        """DELETE /devices?id=<row id>: sign that device of the caller's account out; DELETE
        /devices?others=1: every one of them but the caller. 204, or 404 for an id the account
        does not have; the caller's own row is refused (DELETE /session signs it out); 429
        sign_out_rate_limited once this sign-in spent its budget (devicelist.SignOutBudget, every
        well-formed call counts). Each ended device goes exactly as at DELETE /session, in one
        registry write."""
        if self._devices_off():
            return
        either = frozenset({"id", "others"})
        try:
            params = _query(urlsplit(self.path).query, either, optional=either)
        except BadQuery as exc:
            self._error("bad_request", safe_cause(exc))
            return
        wanted = params.get("id")
        if len(params) != 1 or (wanted is None and params["others"] != "1") or (
                wanted is not None and not devicelist.ID.match(wanted)):
            self._error("bad_request", "use ?id=<device id from GET /devices> or ?others=1")
            return
        settings = self.server.settings
        with self.server.pair_lock, _pairing_lock(settings):
            found = self._my_devices()
            if found is None:
                return
            paired, mine = found
            # Per calling sign-in, so one sign-in (a stolen one too) spends only its own calls
            # and the account's other devices can still sign it out.
            wait = self.server.sign_outs.take(self.device_family)
            if wait is not None:
                self._error("sign_out_rate_limited", "too many device sign-outs from this "
                            f"sign-in recently; retry after {wait} s", {"Retry-After": str(wait)})
                return
            ended = devicelist.names(mine, wanted, self.device_name)
            if ended is None:
                self._error("not_found", "no signed-in device of this account has that id")
                return
            if self.device_name in ended:
                self._error("conflict", "this is the calling device; DELETE /session signs it "
                            "out")
                return
            kept = tuple(d for d in paired if d.name not in ended)
            if ended:
                _write_private(settings.devices_path, devices.render(kept))
        for name in ended:
            self._signed_out(name, f"device {name!r} signed out from another device "
                             f"({self.device_name!r})")
        self._send(204, b"", "application/json", {})

    def _start_lab_replay(self) -> None:
        """POST /lab/replay with {} or {"version", "compare", "day"}: start the simulated
        replay, 202 with its state, or 409 with the single cause it cannot start now."""
        body = self._read_json_body()
        if body is None:
            return
        shape = ('body must be {} or hold only "version" and "compare" (folders under '
                 'strategies/) and "day" (YYYY-MM-DD), each a non-empty string')
        if not set(body) <= {"version", "compare", "day"} or not all(
                isinstance(v, str) and v for v in body.values()):
            self._error("bad_request", shape)
            return
        try:
            day = None if "day" not in body else _day(body["day"])
        except BadQuery as exc:
            self._error("bad_request", safe_cause(exc))
            return
        try:
            self._json(202, self.server.lab.start(body.get("version"), body.get("compare"), day))
        except LabReplayRefused as exc:
            self._error("conflict", safe_cause(exc))

    def _simulation_answer(self, code: int, answer: Callable[[Simulation], Any]) -> None:
        simulation = self.server.history_simulation
        if simulation is None:
            self._error("conflict", str(self.server.settings.history_simulation))
            return
        try:
            self._json(code, answer(simulation))
        except BadQuery as exc:
            self._error("bad_request", safe_cause(exc))
        except SimulationUnavailable as exc:
            self._error("conflict", safe_cause(exc))
        except SimulationRefused as exc:
            self._error("bad_request" if exc.cause in ("rules_invalid", "set_invalid") else
                        "not_found" if exc.cause.endswith("_missing") else "conflict",
                        safe_cause(exc))

    def _simulation(self, path: str) -> None:
        """The GET /simulation routes: what can be simulated, a run, its trades, one past day and
        one stock of it."""
        raw = urlsplit(self.path).query

        def read(simulation: Simulation) -> Any:
            if path == SIMULATION:
                _query(raw, frozenset())
                return simulation.state()
            if path == "/simulation/day":
                q = _query(raw, frozenset({"day", "key"}), frozenset({"key"}))
                return simulation.day(_day(q["day"]), q.get("key"))
            if path == "/simulation/stock":
                q = _query(raw, frozenset({"day", "symbol", "key"}), frozenset({"key"}))
                if not TICKER_PATTERN.match(q["symbol"]):
                    raise BadQuery(f"symbol {q['symbol']!r} is not a ticker")
                return simulation.stock(_day(q["day"]), q["symbol"], q.get("key"))
            if path == SIMULATION_RUN:
                q = _query(raw, frozenset({"key", "from", "to"}))
                return simulation.run(q["key"], *_days_between(q["from"], q["to"]))
            q = _query(raw, frozenset({"key", "from", "to", "order", "limit"}),
                       frozenset({"order", "limit"}))
            order, limit = q.get("order", contract.SimulationOrder.TIME), q.get("limit")
            if order not in set(contract.SimulationOrder):
                raise BadQuery(f"order {order!r} is not one of "
                               f"{', '.join(contract.SimulationOrder)}")
            if limit is not None and not COUNT_PATTERN.fullmatch(limit):
                raise BadQuery(f"limit {limit!r} is not a whole number above 0")
            return simulation.trades(q["key"], *_days_between(q["from"], q["to"]),
                                     contract.SimulationOrder(order), limit and int(limit))

        self._simulation_answer(200, read)

    def _simulation_change(self, path: str) -> None:
        """POST /simulation/run {"rules", "from", "to"}: calculate what is missing, 202
        simulation-run-v1. POST /simulation/sets {"title", "about", "from_ai", "rules"}: save a
        set, or with "id" and "saved_at" replace the one last saved then, 200 simulation-v1."""
        settings = self.server.settings.history_simulation
        body = self._read_json_body(
            max_bytes=None if isinstance(settings, str) else settings.runs.simulation_request_bytes)
        if body is None:
            return
        rules = body.get("rules")
        named = isinstance(rules, list) and all(
            isinstance(r, dict) and set(r) == {"group", "rule", "value"}
            and all(isinstance(v, str) for v in r.values()) for r in rules)
        if path == SIMULATION_RUN:
            fits = set(body) == {"rules", "from", "to"} \
                and isinstance(body["from"], str) and isinstance(body["to"], str)
        else:
            fits = set(body) - {"title", "about", "from_ai", "rules"} in (
                set(), {"id", "saved_at"}) and {"title", "about", "from_ai", "rules"} <= set(body) \
                and all(isinstance(body[k], str) for k in set(body) - {"from_ai", "rules"}) \
                and isinstance(body["from_ai"], bool)
        if not named or not fits:
            self._error("bad_request", "the body has a missing, unknown or wrong field")
            return
        words = [(r["group"], r["rule"], r["value"]) for r in rules]
        if path == SIMULATION_RUN:
            self._simulation_answer(202, lambda simulation: simulation.start(
                words, *_days_between(body["from"], body["to"])))
        else:
            self._simulation_answer(200, lambda simulation: simulation.save(
                body["title"], body["about"], body["from_ai"], body.get("id"),
                _time(body["saved_at"]) if "saved_at" in body else None, words))

    def _cancel_simulation(self, simulation: Simulation) -> Any:
        """DELETE /simulation/run?key=&from=&to=: 200 simulation-run-v1, no longer running."""
        q = _query(urlsplit(self.path).query, frozenset({"key", "from", "to"}))
        return simulation.cancel(q["key"], *_days_between(q["from"], q["to"]))

    def _delete_simulation_set(self, simulation: Simulation) -> Any:
        """DELETE /simulation/sets?id=: 200 simulation-v1 without it."""
        return simulation.delete(_query(urlsplit(self.path).query, frozenset({"id"}))["id"])

    def _history(self, path: str) -> None:
        """GET /days, /days/<YYYY-MM-DD>, /bars?symbol=&date=, /performance?from=&to=:
        read-only history."""
        history = self.server.history
        today = ny_date_of(self.server.clock())
        query = urlsplit(self.path).query
        try:
            if path == "/days":
                _query(query, frozenset())
                document: Any = history.days(today)
            elif path == "/bars":
                params = _query(query, frozenset({"symbol", "date"}))
                if not SYMBOL_PATTERN.match(params["symbol"]):
                    raise BadQuery(f"symbol {params['symbol']!r} is not a ticker")
                document = history.bars(params["symbol"], _day(params["date"]), today)
            elif path == "/performance":
                params = _query(query, frozenset({"from", "to"}))
                first, last = _day(params["from"]), _day(params["to"])
                if first > last:
                    raise BadQuery(f"from {first.isoformat()} is after to {last.isoformat()}")
                limit = self.server.settings.performance_max_range_days
                if (last - first).days + 1 > limit:
                    raise BadQuery(f"range of {(last - first).days + 1} days is longer than "
                                   f"[api] performance_max_range_days ({limit})")
                document = history.performance(
                    first, last, self.server.settings.performance_decimal_places)
            else:
                _query(query, frozenset())
                document = history.day(_day(path[len(DAY_PREFIX):]), today)
        except BadQuery as exc:
            self._error("bad_request", safe_cause(exc))
            return
        except HistoryUnavailable as exc:
            self._error("unavailable", safe_cause(exc))
            return
        self._json(200, document)

    def _config(self) -> None:
        """GET /config: the configuration file now, or 503 with why it cannot be shown."""
        settings = self.server.settings
        if settings.config_file is None:
            self._error("unavailable", "this API was started without a config file path")
            return
        try:
            document = config_document(settings.config_file, settings.config_root,
                                       settings.config_digest)
        except OSError as exc:
            self._error("unavailable", f"config file unreadable ({type(exc).__name__})")
            return
        self._json(200, document)

    def _owner_settings(self, path: str) -> None:
        """GET /settings/schema and GET /settings/values (api/settingsview.py), read-only."""
        settings = self.server.settings
        try:
            _query(urlsplit(self.path).query, frozenset())
        except BadQuery as exc:
            self._error("bad_request", safe_cause(exc))
            return
        try:
            if path == SETTINGS_HISTORY:
                self._json(200, SettingsHistoryV1(read_history(settings.settings_history)))
                return
            specs = load_schema(settings.settings_schema_file)
            if path == "/settings/schema":
                self._json(200, schema_document(specs))
                return
            if settings.config_file is None:
                self._error("unavailable", "this API was started without a config file path")
                return
            session = next_day_session(SettingsPaths(
                settings.settings_schema_file, settings.config_file, settings.config_root,
                settings.settings_history))
            self._json(200, values_document(
                specs, settings.config_file, settings.config_root,
                None if session is None else next_day_opens(settings.jobs, session,
                                                            self.server.clock())))
        except SettingsUnavailable as exc:
            self._error("unavailable", safe_cause(exc))

    def _validate_settings(self) -> None:
        """POST /settings/validate with {"changes": [...]}: 200 settings-draft-v1, the verdict
        on the draft. Nothing is written, journaled or applied."""
        body = self._read_json_body()
        if body is None:
            return
        settings = self.server.settings
        try:
            changes = parse_draft(body)
        except BadDraft as exc:
            self._error("bad_request", safe_cause(exc))
            return
        if settings.config_file is None:
            self._error("unavailable", "this API was started without a config file path")
            return
        try:
            self._json(200, draft_document(load_schema(settings.settings_schema_file), changes,
                                           settings.config_file, settings.config_root,
                                           load_classes(settings.settings_schema_file)))
        except SettingsUnavailable as exc:
            self._error("unavailable", safe_cause(exc))

    def _device(self) -> SettingsDevice:
        """The device a settings change came from, by the listener and the token's Host."""
        if not self.server.remote:
            return SettingsDevice.LOCAL
        host = self.headers.get("Host")
        return (SettingsDevice.PHONE if host in self.server.settings.remote_hosts
                else SettingsDevice.SIMULATOR)

    def _apply_settings(self, path: str) -> None:
        """POST /settings/apply or /settings/rollback (api/settingsapply.py): 200
        settings-applied-v1 with the journaled version, or the error with one cause and
        nothing changed."""
        body = self._read_json_body()
        if body is None:
            return
        settings = self.server.settings
        try:
            request = (parse_apply(body) if path == SETTINGS_APPLY else parse_rollback(body))
        except BadDraft as exc:
            self._error("bad_request", safe_cause(exc))
            return
        if settings.config_file is None:
            self._error("unavailable", "this API was started without a config file path")
            return
        paths = SettingsPaths(settings.settings_schema_file, settings.config_file,
                              settings.config_root, settings.settings_history)
        lock = settings.start.lock_file
        device = self._device()
        try:
            version = apply_settings(paths, request, device, self.server.clock(),
                                     lambda: not_flat(self.server.status_response(), lock),
                                     self.device_name if device is SettingsDevice.PHONE else None)
        except ApplyRefused as exc:
            self._error(exc.error, exc.cause)
            return
        except SettingsUnavailable as exc:
            self._error("unavailable", safe_cause(exc))
            return
        self._json(200, applied_document(version,
                                         bot_may_run(self.server.status_response(), lock)))

    def _account(self) -> None:
        """GET /account: the bot's latest broker read of positions and open orders."""
        try:
            _query(urlsplit(self.path).query, frozenset())
        except BadQuery as exc:
            self._error("bad_request", safe_cause(exc))
            return
        result = self.server.account_response()
        if isinstance(result, ErrorV1):
            self._error(result.error, result.cause)
        else:
            self._json(200, result)

    def _bot_file(self, read: Callable[[], object]) -> None:
        """GET /broker and GET /broker-accounts: the bot's own file as it wrote it, no query."""
        try:
            _query(urlsplit(self.path).query, frozenset())
        except BadQuery as exc:
            self._error("bad_request", safe_cause(exc))
            return
        result = read()
        if isinstance(result, ErrorV1):
            self._error(result.error, result.cause)
        else:
            self._json(200, result)

    def _broker(self) -> contract.BrokerV1 | ErrorV1:
        """The broker keys, with the account the asking device signed in with."""
        found = self.server.broker()
        if isinstance(found, ErrorV1) or self.device_sha is None:
            return found
        with self.server.pair_lock, _pairing_lock(self.server.settings):
            try:
                paired = load_devices(self.server.settings)
            except (OSError, devices.DeviceFileError):
                return ErrorV1("unavailable", "the device list cannot be read")
        session = next((d.session for d in paired if d.sha256 == self.device_sha), None)
        return found if session is None else replace(found, owner=session.account)

    def _events(self) -> None:
        """GET /events?date=: what the bot did on one New York date (today without `date`),
        from its journal opened read-only (display only)."""
        try:
            params = _query(urlsplit(self.path).query, frozenset({"date"}),
                            optional=frozenset({"date"}))
            day = (_day(params["date"]) if "date" in params
                   else ny_date_of(self.server.clock()))
        except BadQuery as exc:
            self._error("bad_request", safe_cause(exc))
            return
        self._json(200, day_events(self.server.settings.jobs.database, day))

    def _live_activity(self) -> None:
        """GET /live-activity: the Live Activity the watchdog last pushed (live-activity-v1)."""
        try:
            _query(urlsplit(self.path).query, frozenset())
        except BadQuery as exc:
            self._error("bad_request", safe_cause(exc))
            return
        result = self.server.live_activity_response()
        if isinstance(result, ErrorV1):
            self._error(result.error, result.cause)
        else:
            self._json(200, result)

    def _quotes(self) -> None:
        """GET /quotes: the newest quote of every symbol on the bot's stream (display only)."""
        try:
            _query(urlsplit(self.path).query, frozenset())
        except BadQuery as exc:
            self._error("bad_request", safe_cause(exc))
            return
        result = self.server.quotes_response()
        if isinstance(result, ErrorV1):
            self._error(result.error, result.cause)
        else:
            self._json(200, result)

    def _chart(self) -> None:
        """GET /chart?symbol=&interval=&range=[&before=]: candles from market data
        (api/chart.py). Every refusal's cause is logged next to its status line: a 503 alone does
        not say why."""
        try:
            params = _query(urlsplit(self.path).query,
                            frozenset({"symbol", "interval", "range", "before"}),
                            optional=frozenset({"before"}))
            symbol, interval, span = parse_query(params)
            now = self.server.clock()
            document = self.server.chart.answer(symbol, interval, span, now,
                                                parse_before(params, now))
        except BadQuery as exc:
            self.log_message("GET /chart refused: bad_request: %s", exc)
            self._error("bad_request", safe_cause(exc))
            return
        except ChartRefused as exc:
            self.log_message("GET /chart refused: %s: %s", exc.error, exc.cause)
            self._error(exc.error, exc.cause)
            return
        self._json(200, document)

    def _chart_live(self) -> None:
        """GET /chart/live?symbol=: the symbol's newest minutes from the bot's stream
        (api/chart_live.py); every refusal's cause is logged next to its status line."""
        try:
            params = _query(urlsplit(self.path).query, frozenset({"symbol"}))
            document = self.server.chart_live.answer(params["symbol"], self.server.clock())
        except BadQuery as exc:
            self._error("bad_request", safe_cause(exc))
            return
        except ChartRefused as exc:
            self.log_message("GET /chart/live refused: %s: %s", exc.error, exc.cause)
            self._error(exc.error, exc.cause)
            return
        self._json(200, document)

    def _trade_whatif(self) -> None:
        """GET /trades/whatif?date=&symbol=&version=: another strategy version on one trade's
        symbol and day, simulated; 409 with the cause during the session."""
        try:
            params = _query(urlsplit(self.path).query,
                            frozenset({"date", "symbol", "version"}))
            if not TICKER_PATTERN.match(params["symbol"]):
                raise BadQuery(f"symbol {params['symbol']!r} is not a ticker")
            if not FOLDER_PATTERN.match(params["version"]):
                raise BadQuery(f"version {params['version']!r} is not a strategy folder name")
            day = _day(params["date"])
        except BadQuery as exc:
            self._error("bad_request", safe_cause(exc))
            return
        try:
            document = trade_whatif.what_if(self.server.settings.trade_whatif,
                                            params["version"], params["symbol"], day,
                                            self.server.clock(), self.server.captured_bars)
        except trade_whatif.TradeWhatIfRefused as exc:
            self._error("conflict", safe_cause(exc))
            return
        self._json(200, document)

    def _explain(self) -> None:
        """GET /explain?symbol=: the latest active-strategy decision recorded today."""
        try:
            symbol = _query(urlsplit(self.path).query, frozenset({"symbol"}))["symbol"]
            if not SYMBOL_PATTERN.match(symbol):
                raise BadQuery(f"symbol {symbol!r} is not a ticker")
        except BadQuery as exc:
            self._error("bad_request", safe_cause(exc))
            return
        day = ny_date_of(self.server.clock())
        try:
            found = [r for r in self.server.decisions.records(day, day, symbol=symbol)
                     if r.role is Role.ACTIVE]  # as DecisionLog.latest_active filters
            record = found[-1] if found else None
        except (RecordFileError, OSError) as exc:
            self._error("unavailable", f"decision file unreadable: {safe_cause(exc)}")
            return
        if record is None:
            self._error("not_found", f"no decision recorded for {symbol} on {day.isoformat()}")
            return
        self._json(200, contract.explain(self.server.settings.history.environment, day, record,
                                            self.server.settings.check_places))

    def _recorded_decisions(self, path: str) -> None:
        """GET /observers?date=, /skipped?date=, /watching?date=, /flow?date= and
        /decisions?symbol=&date=: decisions already recorded in the decision file of one New
        York date (plain or archived). Never reads the broker; /observers adds each observer's
        simulated day result, /flow the captured screeners and the database. A past day's
        answers of `settled.ROUTES` are built once and kept (api/settled.py)."""
        settings = self.server.settings
        query = urlsplit(self.path).query
        today = ny_date_of(self.server.clock())
        try:
            if path != "/decisions":
                params = _query(query, frozenset({"date"}), optional=frozenset({"date"}))
            else:
                params = _query(query, frozenset({"symbol", "date"}))
                if not SYMBOL_PATTERN.match(params["symbol"]):
                    raise BadQuery(f"symbol {params['symbol']!r} is not a ticker")
            day = _day(params["date"]) if "date" in params else today
        except BadQuery as exc:
            self._error("bad_request", safe_cause(exc))
            return
        cache = self.server.decisions
        try:
            if path == "/decisions":
                symbol = params["symbol"]
                document: Any = contract.decisions_document(
                    symbol, day, cache.records(day, today, symbol=symbol), settings.check_places)
            else:
                body = self.server.settled_body(path, day, today)
                if body is not None:
                    self._send(200, body, f"{JSON_TYPE}; charset=utf-8", {})
                    return
                document, _ = self.server.day_document(
                    path, day, today, lambda role: cache.day_records(day, today, role))
        except ObserverError as exc:
            self._error("unavailable", f"observer strategy unreadable: {safe_cause(exc)}")
            return
        except CaptureError as exc:
            self._error("unavailable", f"capture file unreadable: {safe_cause(exc)}")
            return
        except (HistoryUnavailable, PastDayBuildFailed) as exc:
            self._error("unavailable", safe_cause(exc))
            return
        except (RecordFileError, OSError) as exc:
            self._error("unavailable", f"decision file unreadable: {safe_cause(exc)}")
            return
        self._json(200, document)

    @overload
    def _read_json_body(self, *, max_bytes: int | None = None) -> dict[str, Any] | None: ...

    @overload
    def _read_json_body(self, allow_list: bool) -> dict[str, Any] | list[Any] | None: ...

    def _read_json_body(self, allow_list: bool = False, *,
                        max_bytes: int | None = None) -> dict[str, Any] | list[Any] | None:
        """The request's JSON body: an object, or also an array with `allow_list`; None after
        answering the error. `max_bytes`: a route's own bound instead of the shared one."""
        limit = self.server.settings.max_request_body_bytes if max_bytes is None else max_bytes
        media = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if media != JSON_TYPE:
            self._error("unsupported_media_type", f"Content-Type must be {JSON_TYPE}")
            return None
        length_header = self.headers.get("Content-Length")
        if length_header is None or not length_header.isdigit():
            self._error("length_required", "Content-Length is required")
            return None
        length = int(length_header)
        if length > limit:
            self._error("payload_too_large", f"body is limited to {limit} bytes")
            return None
        try:
            body = contract.parse_json(self.rfile.read(length))
        except ContractError as exc:
            self._error("bad_request", safe_cause(exc))
            return None
        if not isinstance(body, dict) and not (allow_list and isinstance(body, list)):
            self._error("bad_request", "body must be a JSON object")
            return None
        return body

    def _not_allowed(self) -> None:
        self._web_extra = {}
        if self._guard():
            self._error("method_not_allowed", "only GET and POST are supported",
                        {"Allow": "GET, POST"})

    do_HEAD = do_PATCH = _not_allowed  # noqa: N815 - stdlib naming


def _live_readable(target: str) -> bool:
    """Whether the live socket serves (and may watch) GET `target` (path with its query)."""
    path = target.split("?", 1)[0]
    return path in LIVE_READS or path.startswith(DAY_PREFIX)


def _live_writable(method: str, path: str) -> bool:
    """Whether the live socket serves `method` `path` (a command or a change)."""
    return (method, path) in LIVE_WRITES


def _web_readable(web: websession.WebRules) -> Callable[[str], bool]:
    """Whether the site's page may read and watch a GET target on its live socket."""
    return lambda target: target.split("?", 1)[0] in web.read_routes


def _web_writable(web: websession.WebRules) -> Callable[[str, str], bool]:
    """The writes of the site's page: the owner did something; while the page reads the device
    list, signing the account's other devices out; while it reads the onboarding marks, marking
    the tour seen; while it is on, a broker key change; while it may, one showing of the device
    list's places after a fresh passkey."""
    writes = {("POST", websession.ACTIVE_ROUTE)}
    if DEVICES_ROUTE in web.read_routes:
        writes.add(("DELETE", DEVICES_ROUTE))
    if ONBOARDING_ROUTE in web.read_routes:
        writes.add(("POST", TOUR_SEEN_ROUTE))
    if web.keys is not None:
        writes.add(("POST", keyrelay.ROUTE))
    if web.places is not None and DEVICES_ROUTE in web.read_routes:
        writes.update({("POST", PLACES_CHALLENGE_ROUTE), ("POST", PLACES_ROUTE)})
    return lambda method, path: (method, path) in writes


def _live_answer(sent: list[tuple[int, bytes, str, dict[str, str]]]) -> live.Answer:
    """The one answer a route gave on the live socket: its status, its JSON body (an empty one
    is `{}`) and its Retry-After. A route that answered nothing or not JSON is an internal
    error, never passed on as it is."""
    if len(sent) != 1 or not sent[0][2].startswith(JSON_TYPE):
        return live.Answer(500, contract.dumps(ErrorV1("internal", "the route gave no single "
                                                       "JSON answer")).encode("utf-8"))
    code, body, _, extra = sent[0]
    retry = extra.get("Retry-After")
    return live.Answer(code, body or b"{}", int(retry) if retry and retry.isdigit() else None)


def _live_closing(sent: list[tuple[int, bytes, str, dict[str, str]]]) -> live.Closing:
    """The close for a check that refused the socket's device, from the error it answered."""
    answer = _live_answer(sent)
    try:
        error = contract.loads(ErrorV1, answer.body)
    except ContractError:
        return live.Closing(live.REVOKED, "the device check failed")
    return live.Closing(LIVE_CLOSES.get(error.error, live.REVOKED), error.cause)


def make_server(settings: ApiSettings, clock: Callable[[], datetime] = _now, *,
                warm: bool = False) -> ApiServer:
    """`warm`: build the past days the disk keeps ahead of their first pick (api/warm.py);
    `python -m tickr.api serve` turns it on."""
    server = ApiServer(settings, clock)
    if warm:
        # The serving process never parses a past day, for the warm or for a request: a child
        # builds it (`build_past_day_in_child`).
        server.past_days_elsewhere = True
        if server.history.bars_index is not None:
            server.history.bars_index.elsewhere = server.build_past_day_elsewhere
    server.warmer.enabled = warm
    return server


def make_remote_server(local: ApiServer) -> ApiServer:
    """The phone-facing listener next to `local`, sharing its settings, clock and inbox lock."""
    return ApiServer(local.settings, local.clock, remote=True, inbox_lock=local.inbox_lock,
                     start_lock=local.start_lock, lab=local.lab, shared=local)


def apps_follow(settings: ApiSettings) -> bool:
    """Whether a revoke ends the apps' sign-ins too. With the site's browser sessions on, the
    revokes carry the versions of the site's issuer, so they reach the apps only when the apps
    sign in through that same issuer; with them off, every revoke is the apps' (as before the
    site had sessions of its own)."""
    rules, web = settings.signin_rules, settings.web
    return web is None or rules is None or rules.issuer == web.signin.issuer


def revoked_keys(settings: ApiSettings, account: str, floors: revocation.Floors
                 ) -> tuple[str, ...]:
    """The floor keys of `account` that hold the versions of tickr-auth, the issuer that sends
    revokes: the apps' while they follow (`apps_follow`), and the site's while its sessions are
    on or one is recorded in `floors` (a browser session listed while they are switched off
    must not outlive a revoke and come back with the switch)."""
    apps = (revocation.floor_key(account, False),) if apps_follow(settings) else ()
    site = revocation.floor_key(account, True)
    web = (site,) if settings.web is not None or site in floors.accounts else ()
    return apps + web


def sign_in_keys(settings: ApiSettings, account: str, web: bool) -> tuple[str, ...]:
    """The floor keys a sign-in (a browser session's when `web`) is checked against and raises.
    While web sessions are off, the site's issuer is not configured, so an app's sign-in raises
    only the apps' floor; a revoke still reaches a recorded site floor (`revoked_keys`)."""
    return revocation.floor_keys(account, web, settings.web is not None, apps_follow(settings))


def _signin(cfg: Config) -> tuple[signin.Rules | None, signin.PublicKey | None]:
    """The sign-in rules and the pinned provider key, or (None, None) while sign-in is off."""
    api = cfg.api
    if not api.remote_signin_accounts:
        return None, None
    if api.remote_signin_max_lifetime_seconds <= 0:
        raise ConfigError("[api] remote_signin_max_lifetime_seconds must be positive")
    if api.remote_signin_clock_skew_seconds < 0:
        raise ConfigError("[api] remote_signin_clock_skew_seconds may not be negative")
    if not api.remote_signin_clients or not all(api.remote_signin_accounts):
        raise ConfigError("[api] remote_signin_clients and remote_signin_accounts must name "
                          "at least one client and no empty account")
    if any(a.startswith(devices.WEB_PREFIX) for a in api.remote_signin_accounts):
        # The site's floors are kept under that prefix (api/revocation.py `floor_key`).
        raise ConfigError(f"[api] remote_signin_accounts may not begin with "
                          f"{devices.WEB_PREFIX!r}")
    try:
        # The pinned key belongs to the code, not to the data root: the checkout the running code
        # is loaded from (`running_code.CODE_ROOT`, /app in the release image).
        key_path = running_code.CODE_ROOT / api.remote_signin_key_file
        key = signin.load_key(key_path.read_text("ascii"))
    except (OSError, UnicodeDecodeError, signin.KeyFileError) as exc:
        raise ConfigError(f"[api] remote_signin_key_file is unusable ({safe_cause(exc)})") from exc
    rules = signin.Rules(
        issuer=api.remote_signin_issuer, audience=api.remote_signin_audience,
        scope=api.remote_signin_scope, clients=frozenset(api.remote_signin_clients),
        accounts=frozenset(api.remote_signin_accounts),
        max_lifetime_seconds=api.remote_signin_max_lifetime_seconds,
        clock_skew_seconds=api.remote_signin_clock_skew_seconds,
        require_version=api.remote_signin_require_version)
    return rules, key


def _auth_sync(cfg: Config) -> authpoll.SyncSettings | None:
    """The checkpoint path, freshness, snapshot source and poll interval, or None while `[api]
    auth_sync_enabled` is false."""
    api = cfg.api
    if not 0 < api.auth_sync_live_max_age_seconds <= api.auth_sync_max_age_seconds:
        raise ConfigError("[api] auth_sync_live_max_age_seconds must be positive and at most "
                          "auth_sync_max_age_seconds")
    socket_path = Path(api.auth_sync_socket)
    enroll_path = Path(api.auth_sync_enroll_socket)
    for key, path in (("auth_sync_socket", socket_path), ("auth_sync_enroll_socket", enroll_path)):
        if not path.is_absolute() or len(str(path).encode()) > authsocket.SUN_PATH_MAX:
            raise ConfigError(f"[api] {key} must be an absolute path of at most "
                              f"{authsocket.SUN_PATH_MAX} bytes")
    if enroll_path == socket_path or enroll_path.parent != socket_path.parent:
        # Only auth_sync_socket's folder is mounted into the API's container.
        raise ConfigError("[api] auth_sync_enroll_socket must be another socket in the folder "
                          "of auth_sync_socket")
    if api.auth_sync_deployment != authsocket.NO_DEPLOYMENT \
            and not authsync.GENERATION.fullmatch(api.auth_sync_deployment):
        raise ConfigError(f'[api] auth_sync_deployment must be "{authsocket.NO_DEPLOYMENT}" or '
                          "32 lowercase hex digits")
    if not authsocket.RECIPIENT_NAME.fullmatch(api.auth_sync_recipient):
        raise ConfigError("[api] auth_sync_recipient: lowercase letters, 1 to 32")
    for key in ("auth_sync_uid", "auth_sync_timeout_seconds", "auth_sync_max_snapshot_bytes",
                "auth_sync_poll_seconds"):
        if getattr(api, key) <= 0:
            raise ConfigError(f"[api] {key} must be positive")
    if api.auth_sync_timeout_seconds >= api.auth_sync_live_max_age_seconds:
        # A fetch that may take as long as the Live window could never keep Live confirmable.
        raise ConfigError("[api] auth_sync_timeout_seconds must be below "
                          "auth_sync_live_max_age_seconds")
    if api.auth_sync_poll_seconds + api.auth_sync_timeout_seconds >= \
            api.auth_sync_live_max_age_seconds:
        # A working poll must renew freshness before even the Live window runs out.
        raise ConfigError("[api] auth_sync_poll_seconds plus auth_sync_timeout_seconds must be "
                          "below auth_sync_live_max_age_seconds")
    if not api.auth_sync_enabled:
        return None
    return authpoll.SyncSettings(
        cfg.root / cfg.run.data_dir / api.auth_sync_checkpoint_file,
        authsync.Freshness(api.auth_sync_max_age_seconds, api.auth_sync_live_max_age_seconds),
        authsocket.Source(socket_path, api.auth_sync_uid, api.auth_sync_timeout_seconds,
                          api.auth_sync_max_snapshot_bytes),
        api.auth_sync_poll_seconds,
        authsocket.Source(enroll_path, api.auth_sync_uid, api.auth_sync_timeout_seconds,
                          api.auth_sync_max_snapshot_bytes),
        api.auth_sync_deployment, api.auth_sync_recipient)


@dataclass(frozen=True)
class RevokePull:
    """`[api] revoke_pull_*`: how this bot fetches its revoke events (api/revokepull.py)."""
    url: str
    token_path: Path
    seconds: int
    timeout_seconds: int
    max_bytes: int
    alert_seconds: int


def _revoke_pull(cfg: Config) -> RevokePull | None:
    """How revoke events are fetched, or None while `[api] revoke_pull_url` is empty."""
    api = cfg.api
    if not api.revoke_pull_url:
        return None
    if api.revoke_port:
        raise ConfigError("[api] revoke_pull_url and revoke_port: revoke events come one way only")
    url = urlsplit(api.revoke_pull_url)
    if url.scheme != "https" or not url.hostname or not url.path or url.query or url.fragment \
            or url.username is not None:
        raise ConfigError("[api] revoke_pull_url must be https://<host>/<path>")
    if min(api.revoke_pull_seconds, api.revoke_pull_timeout_seconds, api.revoke_pull_max_bytes,
           api.revoke_pull_alert_seconds) <= 0:
        raise ConfigError("[api] revoke_pull_* numbers must be positive")
    return RevokePull(url=api.revoke_pull_url,
                      token_path=cfg.root / cfg.run.data_dir / api.revoke_pull_token_file,
                      seconds=api.revoke_pull_seconds,
                      timeout_seconds=api.revoke_pull_timeout_seconds,
                      max_bytes=api.revoke_pull_max_bytes,
                      alert_seconds=api.revoke_pull_alert_seconds)


def _web(cfg: Config, app: signin.Rules | None) -> websession.WebRules | None:
    """The site's browser session rules, or None while `[api] web_session_enabled` is false."""
    api = cfg.api
    if not api.web_session_enabled:
        return None
    if app is None:
        raise ConfigError("[api] web_session_enabled needs remote_signin_accounts")
    if set(api.web_signin_clients) & set(api.remote_signin_clients) or not api.web_signin_clients:
        raise ConfigError("[api] web_signin_clients must name a client and no app client")
    if api.web_signin_audience == api.remote_signin_audience:
        raise ConfigError("[api] web_signin_audience must differ from remote_signin_audience")
    if not api.web_origin.startswith("https://") or api.web_origin.count("/") != 2:
        raise ConfigError("[api] web_origin must be an https origin, no path")
    if not api.web_cookie_name.startswith("__Host-"):
        raise ConfigError("[api] web_cookie_name must start with __Host-")
    for key in ("web_idle_seconds", "web_absolute_seconds", "web_activity_write_seconds",
                "web_cors_max_age_seconds"):
        if getattr(api, key) <= 0:
            raise ConfigError(f"[api] {key} must be positive")
    if not api.web_activity_write_seconds < api.web_idle_seconds <= api.web_absolute_seconds:
        raise ConfigError("[api] web_activity_write_seconds < web_idle_seconds <= "
                          "web_absolute_seconds")
    reachable = frozenset(WEB_READABLE)
    if not set(api.web_read_routes) <= reachable:
        raise ConfigError(f"[api] web_read_routes may name only {sorted(reachable)}")
    if not api.web_signin_issuer:
        raise ConfigError("[api] web_signin_issuer must name the site grants' issuer")
    try:
        # Pinned in the checkout like remote_signin_key_file, never fetched.
        key_path = running_code.CODE_ROOT / api.web_signin_key_file
        key = signin.load_key(key_path.read_text("ascii"))
    except (OSError, UnicodeDecodeError, signin.KeyFileError) as exc:
        raise ConfigError(f"[api] web_signin_key_file is unusable ({safe_cause(exc)})") from exc
    return websession.WebRules(
        origin=api.web_origin,
        signin=replace(app, issuer=api.web_signin_issuer, audience=api.web_signin_audience,
                       clients=frozenset(api.web_signin_clients),
                       require_version=api.web_signin_require_version),
        key=key,
        cookie_name=api.web_cookie_name, idle_seconds=api.web_idle_seconds,
        absolute_seconds=api.web_absolute_seconds,
        activity_write_seconds=api.web_activity_write_seconds,
        cors_max_age_seconds=api.web_cors_max_age_seconds,
        read_routes=frozenset(api.web_read_routes), keys=_key_relay(cfg),
        places=_web_places(cfg, app))


def _web_places(cfg: Config, app: signin.Rules) -> signin.LiveRules | None:
    """What a places proof must say, or None while the site's page may not ask for places."""
    api = cfg.api
    if not (api.web_places_proof_audience and api.device_addresses_enabled
            and DEVICES_ROUTE in api.web_read_routes):
        return None
    if api.web_places_proof_audience in (api.web_signin_audience, api.remote_signin_audience):
        raise ConfigError("[api] web_places_proof_audience must differ from every grant audience")
    if api.web_places_proof_max_seconds <= 0:
        raise ConfigError("[api] web_places_proof_max_seconds must be positive")
    if api.step_up_challenge_bytes != PLACES_BINDING_BYTES:
        raise ConfigError(f"[api] step_up_challenge_bytes must be {PLACES_BINDING_BYTES} while the "
                          "site may ask for places: tickr-auth binds exactly that many bytes")
    return signin.LiveRules(issuer=api.web_signin_issuer, audience=api.web_places_proof_audience,
                            clients=frozenset(api.web_signin_clients), accounts=app.accounts,
                            max_lifetime_seconds=api.web_places_proof_max_seconds,
                            clock_skew_seconds=app.clock_skew_seconds)


def _key_relay(cfg: Config) -> keyrelay.RelaySettings | None:
    """The way to the credentials worker, or None while `[api] web_broker_keys_enabled` is
    false."""
    if not cfg.api.web_broker_keys_enabled:
        return None
    keys = cfg.broker_keys
    entered = frozenset(n for n, e in cfg.environments.items() if e.credential_state_file)
    if not entered:
        raise ConfigError("[api] web_broker_keys_enabled needs an environment with a "
                          "credential_state_file")
    folder = Path(keys.socket_dir)
    return keyrelay.RelaySettings(
        folder, entered, authsocket.Source(folder, keys.worker_uid, keys.relay_timeout_seconds,
                                           keys.max_request_bytes), keys.max_request_bytes)


def _history_simulation(cfg: Config, config_path: Path | None) -> SimulationSettings | str:
    try:
        return SimulationSettings.from_config(cfg, config_path)
    except SimulationUnavailable as exc:
        return safe_cause(exc)


def _live_trading(cfg: Config, config_path: Path | None) -> Callable[[], LiveTrading] | None:
    """Makes the API's side of the live trading switch, or None when no environment has one."""
    environments = live_environments(cfg)
    if not environments or config_path is None:
        return None
    jobs = JobsSettings.from_config(cfg)
    return lambda: LiveTrading(
        lambda: open_store(cfg), SettingsPaths.from_config(cfg, config_path), environments,
        cfg.environment_name, timedelta(seconds=cfg.live.confirm_seconds),
        timedelta(days=cfg.live.record_keep_days),
        lambda session, now: next_day_opens(jobs, session, now))


def _session_lifetimes(cfg: Config) -> sessions.Lifetimes:
    """A signed-in device's token lifetimes; each positive, none longer than the next."""
    api = cfg.api
    lifetimes = sessions.Lifetimes(api.remote_access_token_seconds,
                                   api.remote_refresh_token_seconds, api.remote_session_max_seconds)
    if not 0 < lifetimes.access_seconds <= lifetimes.refresh_seconds <= lifetimes.session_seconds:
        raise ConfigError("[api] remote_access_token_seconds, remote_refresh_token_seconds and "
                          "remote_session_max_seconds must be positive and in that order")
    return lifetimes


def _is_proof(proof: object) -> bool:
    """Whether `step_up_attestation` of a sign-in has its shape: both texts, neither empty."""
    return (isinstance(proof, dict) and set(proof) == {"key_id", "object"}
            and all(isinstance(text, str) and text for text in proof.values()))


def _used_grants(path: Path, now: datetime) -> dict[str, datetime]:
    """The redeemed grant ids still unexpired at `now` (digest -> expiry); an absent file is
    none. Any other shape raises, so a damaged file refuses sign-in instead of forgetting."""
    try:
        document = json.loads(path.read_text("ascii"))
    except FileNotFoundError:
        return {}
    if not isinstance(document, dict):
        raise ValueError("not an object")
    used = {}
    for digest, expires in document.items():
        if not devices.HEX_DIGEST.match(digest) or not isinstance(expires, str):
            raise ValueError("not a used-grant entry")
        at = contract.parse_time(expires)
        if at > now:
            used[digest] = at
    return used


def _write_private(path: Path, text: str) -> None:
    """Write `text` to `path` readable by the owner only (0600), atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)  # a leftover from a crash could carry wider permissions
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_FILE_MODE)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        os.fchmod(handle.fileno(), PRIVATE_FILE_MODE)
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    # The directory entry too: a revoke is acknowledged only once its floor survives a power cut.
    contract.fsync_dir(path.parent)


def pairing_link(address: str, code: str) -> str:
    return "tickr://pair?" + urlencode({"url": address, "code": code})


@contextlib.contextmanager
def _pairing_lock(settings: ApiSettings) -> Iterator[None]:
    """Exclusive across processes: `pair` (the CLI) and POST /pair (the API) never interleave,
    so a redemption of an old code in flight cannot burn the new code or leave its own token
    after a new pairing began. The lock file sits next to the code file and holds nothing."""
    lock = settings.pairing_code_path.with_name(settings.pairing_code_path.name + LOCK_SUFFIX)
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, PRIVATE_FILE_MODE)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing releases the lock


def pair_simulator(settings: ApiSettings) -> Path:
    """Give the iOS Simulator on this Mac its own bearer token, beside the phone's: revoke the
    Simulator's previous one, keep the new one's SHA-256 for the api server, and leave the token
    with the address it opens (the remote port's loopback, from `[api] host` and `remote_port`:
    the one source of that port) in a 0600 JSON file for a Simulator build to read at launch.
    The token opens that loopback address only. The phone's token is untouched. Nothing secret
    is printed or logged. Returns the file's path."""
    if not settings.remote_hosts:
        raise ConfigError(f"no remote host: write the HTTPS proxy's host name into "
                          f"{settings.remote_hosts_path} first (the remote port is off without it)")
    token = secrets.token_urlsafe(settings.token_bytes)
    address = f"http://{settings.host}:{settings.remote_port}"
    with _pairing_lock(settings):
        _write_private(settings.simulator_token_path,
                       json.dumps({"address": address, "token": token}) + "\n")
        _write_private(settings.simulator_token_hash_path,
                       hashlib.sha256(token.encode("utf-8")).hexdigest() + "\n")
    return settings.simulator_token_path


def unpair_simulator(settings: ApiSettings) -> None:
    """Revoke the Simulator's token: delete its hash (the api server refuses it at once) and the
    file holding it, and drop the Simulator's push tokens (StoreError after the revocation when
    they could not be). The phone's token is untouched."""
    with _pairing_lock(settings):
        settings.simulator_token_hash_path.unlink(missing_ok=True)
        settings.simulator_token_path.unlink(missing_ok=True)
    settings.alerts.push_tokens.remove_device(SIMULATOR_DEVICE)  # StoreError: kept, see revoke


def pair(settings: ApiSettings, name: str, now: datetime | None = None) -> Path:
    """Start pairing the device `name`: make a one-time pairing code that expires after
    `[api] remote_pairing_code_ttl_seconds`, keep only its SHA-256 with the name, and leave the
    pairing link with the code in a 0600 file for the owner to move to the device. The device
    redeems the code once at POST /pair for its token, so a copy of the link left anywhere is
    worthless after that or after expiry. Other paired devices keep working; a device already
    paired under `name` keeps its token until the new code is redeemed, which replaces it. A new
    `pair` replaces a code still waiting. A reserved name (`devices.RESERVED`) is refused with
    `devices.ReservedName`. Nothing secret is printed or logged. Returns the link file's path."""
    if not devices.valid_name(name):
        raise ValueError(f"device name {name!r}: letters, digits, space, dot, dash and underscore "
                         "only, starting and ending with a letter or digit")
    devices.refuse_reserved(name)
    if not settings.remote_hosts:
        raise ConfigError(f"no remote host: write the HTTPS proxy's host name into "
                          f"{settings.remote_hosts_path} first")
    now = now or _now()
    code = secrets.token_urlsafe(settings.token_bytes)
    expires_at = now + timedelta(seconds=settings.pairing_code_ttl_seconds)
    address = f"https://{settings.remote_hosts[0]}"
    with _pairing_lock(settings):
        _write_private(settings.pairing_code_path, json.dumps({
            "sha256": devices.digest(code),
            "name": name,
            "expires_at": contract.format_time(expires_at)}) + "\n")
        _write_private(settings.pairing_path, pairing_link(address, code) + "\n")
    return settings.pairing_path


def load_devices(settings: ApiSettings) -> tuple[devices.Device, ...]:
    """The paired devices; the caller holds the pairing lock. The single phone token of before
    (`token_hash_path`) is migrated here, once, as the device "default": the device list is
    written first, then the old file goes, so a crash in between leaves the same token in both
    and the next read only finishes the deletion. An old file whose token the list does not hold
    is refused, never merged by guess. Raises DeviceFileError or OSError."""
    try:
        text: str | None = settings.devices_path.read_text("ascii")
    except FileNotFoundError:
        text = None
    except UnicodeDecodeError as exc:
        raise devices.DeviceFileError(f"not ASCII ({type(exc).__name__})") from exc
    paired = () if text is None else devices.parse(text)
    if not settings.token_hash_path.exists():
        return paired
    legacy = devices.legacy_device(settings.token_hash_path)
    if text is None:
        text = devices.render((legacy,))
        _write_private(settings.devices_path, text)
        paired = devices.parse(text)  # as stored: times to the millisecond
    elif not any(d.sha256 == legacy.sha256 for d in paired):
        raise devices.DeviceFileError(f"{settings.token_hash_path.name} holds a token the device "
                                      "list does not: delete one of the two by hand")
    settings.token_hash_path.unlink()
    return paired


def list_devices(settings: ApiSettings) -> tuple[devices.Device, ...]:
    """The paired devices, for `python -m tickr.api devices` (migrating an old single token)."""
    with _pairing_lock(settings):
        return load_devices(settings)


def bind_push_tokens(settings: ApiSettings) -> int:
    """At start: bind each push token registered before tokens carried their sign-in to the
    sign-in holding its name now (`PushTokenStore.bind`), so the sender, which pushes only to
    each name's current holder, keeps every signed-in recipient. Under the pairing locks; how
    many were bound. Raises DeviceFileError, OSError or StoreError (the caller says so)."""
    with _pairing_lock(settings):
        signed_in = {d.name: d.session.family for d in load_devices(settings)
                     if d.session is not None}
        return settings.alerts.push_tokens.bind(signed_in)


def drop_push_tokens(settings: ApiSettings, name: str) -> str:
    """Drop the APNs tokens of `name`, a device just signed out or revoked, or a name just taken
    by a new sign-in or pairing, so nothing is pushed to the earlier holder again. "" when done;
    otherwise a clause for the caller's alert or message naming why they are kept (the device is
    signed out, or the new one signed in, all the same)."""
    try:
        settings.alerts.push_tokens.remove_device(name)
    except StoreError as exc:
        return (f"; its push tokens could not be dropped ({safe_cause(exc)}): delete "
                f"{settings.alerts.push_tokens.path.name}")
    return ""


def revoke_device(settings: ApiSettings, name: str) -> bool:
    """Revoke one device's token and drop its push tokens: the api server refuses it from the
    next request on; the other devices keep working. False when no device has that name (any
    push tokens left under the name are dropped all the same). StoreError, after the device is
    revoked, when its push tokens could not be dropped."""
    with _pairing_lock(settings):
        kept = devices.without(load_devices(settings), name)
        if kept is not None:
            _write_private(settings.devices_path, devices.render(kept))
    settings.alerts.push_tokens.remove_device(name)
    return kept is not None
