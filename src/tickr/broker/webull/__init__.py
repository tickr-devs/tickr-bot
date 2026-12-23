"""Webull OpenAPI broker adapter. The only module allowed to import the Webull SDK.

Layers, outermost first:

- `WebullBroker` implements `tickr.broker.base.Broker`. It takes request budget, sends
  through a `Transport`, maps HTTP outcomes to typed `BrokerError`s and parses bodies with
  the tolerant readers below. It never sees credentials or the account id.
- `Transport` is the wire boundary: `send(route, params) -> WireResponse`. Tests use a
  recorded transport; the running bot uses `SdkTransport`.
- `SdkTransport` wraps `webull-openapi-python-sdk` (optional dependency group `webull`). It
  pins every request to the configured host, which must be on the allowlist; turns SDK
  retries off; removes the SDK's log handlers (KD-4); never constructs `TradeEventsClient`
  (KD-3; probe M3's `SdkTradeEventsSource` signs the same gRPC request itself) and never
  imports the SDK's order enums (KD-5). It holds the account id and adds it
  to each request; nothing else in the process does.

Known SDK defects KD-1 (streaming close) and KD-2 (tick request limits) concern market data,
which this adapter does not read; the market-data adapter must handle them.

Rules this module enforces (CLAUDE.md, spec section 9):
- Trading POSTs (place, cancel) are sent exactly once. Any doubt about the outcome raises
  `OutcomeUnknown`; resolving it is the caller's job (Detail, never a resend).
- Unknown order status maps to `OrderState.UNKNOWN`, never to a guess.
- Missing or malformed fields raise `MalformedResponse` naming the field, never a default.
- Prices and quantities are `Decimal`; JSON numbers are parsed as `Decimal`, never float.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from tickr.broker.base import (
    BrokerCapabilities,
)
from tickr.broker.budget import RequestBudget, RouteLimit
from tickr.broker.choice import ChoiceUnreadable, handle_key, read_choice
from tickr.broker.enrollment import Candidate
from tickr.broker.webull.adapter import (
    WebullBroker,
)
from tickr.broker.webull.events import (
    SdkTradeEventsSource,
    TradeEventsSettings,
    trade_event_record,
    trade_events_source_from_config,
)
from tickr.broker.webull.keycheck import WebullKeyCheck
from tickr.broker.webull.sdk import (
    CandidateSession,
    SdkTransport,
    WebullSettings,
    _no_token_hook,
    app_key_endings,
)
from tickr.broker.webull.wire import (
    ACCOUNT_FREE_ROUTES,
    DETAIL_NOT_VISIBLE,
    GATE_CLOSED,
    SECONDS_PER_MINUTE,
    AdapterConfigError,
    BrokerReadFailed,
    ForeignOrdersUnreadable,
    MalformedResponse,
    Route,
    Transport,
    TransportFailure,
    WireResponse,
    build_order_body,
    parse_json,
    read_accounts,
    read_acknowledgement,
    read_order,
    read_order_detail,
    read_order_rows,
    read_positions,
    read_replace_ack,
    to_decimal,
)
from tickr.config import Config, trading_gate
from tickr.live.control import Store
from tickr.live.fence import LiveFence

# The adapter's public names: callers import them from the package.
__all__ = [
    "ACCOUNT_FREE_ROUTES",
    "AdapterConfigError",
    "BrokerReadFailed",
    "DETAIL_NOT_VISIBLE",
    "ForeignOrdersUnreadable",
    "GATE_CLOSED",
    "MalformedResponse",
    "Route",
    "SdkTradeEventsSource",
    "SdkTransport",
    "TradeEventsSettings",
    "TransportFailure",
    "WebullBroker",
    "WebullSettings",
    "WireResponse",
    "app_key_endings",
    "bot_adapters",
    "broker_from_config",
    "budget_from_config",
    "build_order_body",
    "capabilities_from_config",
    "check_token",
    "parse_json",
    "probe_broker",
    "read_accounts",
    "read_acknowledgement",
    "read_order",
    "read_order_detail",
    "read_order_rows",
    "read_positions",
    "read_replace_ack",
    "settings_from_config",
    "to_decimal",
    "trade_event_record",
    "trade_events_source_from_config",
]

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------------------------
# Construction from config (the only place adapter numbers come from)
# --------------------------------------------------------------------------------------------


def settings_from_config(config: Config) -> WebullSettings:
    env = config.connection
    return WebullSettings(
        trading_host=env.http_host,
        http_port=env.http_port,
        allowed_hosts=env.hosts,
        region_id=env.region_id,
        connect_timeout_seconds=env.http_connect_timeout_seconds,
        read_timeout_seconds=env.http_read_timeout_seconds,
        token_dir=str(config.root / config.run.data_dir / env.token_dir),
        token_check_duration_seconds=env.token_check_duration_seconds,
        token_check_interval_seconds=env.token_check_interval_seconds,
        app_key_env=env.app_key_variable,
        app_secret_env=env.app_secret_variable,
        account_id_env=env.account_variable,
        token_env=env.access_token_variable,
        generation_env=config.environment.generation_variable,
    )


def key_check(config: Config, environment: str, candidate: Candidate) -> WebullKeyCheck:
    """The read-only check of a key entered on the site for `environment`, which need not be the
    one the bot runs in."""
    there = replace(config, run=replace(config.run, environment=environment))
    return WebullKeyCheck(CandidateSession(settings_from_config(there), candidate.app_key,
                                           candidate.app_secret))


def budget_from_config(
    config: Config, clock: Callable[[], float] = time.monotonic,
) -> RequestBudget:
    """The bot's (and every bot-side tool's) request budget: the active environment's route
    limits, the whole of each (no other process reads Webull market data)."""
    env = config.connection
    pause = float(env.rate_limit_cooldown_seconds)
    default = RouteLimit(env.requests_per_route_per_minute, SECONDS_PER_MINUTE, pause)
    limits = {
        route: RouteLimit(count, float(window), pause)
        for route, (count, window) in env.route_limits.items()
    }
    return RequestBudget(default, limits, clock=clock)


def check_token(config: Config, on_token_pending: Callable[[], None]) -> None:
    """Preflight: make the active environment's Webull token usable (may wait for the owner's
    confirmation in the app). Raises AdapterConfigError with the cause when it is not."""
    SdkTransport(settings_from_config(config), on_token_pending)


def capabilities_from_config(config: Config) -> BrokerCapabilities:
    """The active environment's broker profile (`[brokers.<name>]`) as the adapter carries it."""
    profile = config.broker
    return BrokerCapabilities(profile.display_name, profile.client_order_id_max_length,
                              profile.row_price_step, profile.refuses_identical_stops)


def broker_from_config(config: Config, transport: Transport | None = None,
                       budget: RequestBudget | None = None,
                       on_token_pending: Callable[[], None] = _no_token_hook,
                       handle_key: bytes | None = None) -> WebullBroker:
    """The adapter for the active environment. `transport` defaults to the SDK transport
    (which reads credentials); tests pass a recorded one. `handle_key`: the bot's account
    handle key (broker/choice.py); None names no account handles."""
    return WebullBroker(
        transport if transport is not None
        else SdkTransport(settings_from_config(config), on_token_pending),
        budget if budget is not None else budget_from_config(config),
        config.connection.open_orders_max_pages,
        capabilities_from_config(config),
        (config.orders.client_order_id_prefix, config.orders.probe_client_order_id_prefix),
        gate=lambda protective: trading_gate(config, protective=protective),
        history_max_pages=config.connection.history_max_pages,
        history_fill_max_pages=config.broker.history_fill_max_pages,
        cash_activities_max_pages=config.connection.cash_activities_max_pages,
        follow_account_class=config.connection.follow_account_class,
        account_relist_seconds=float(config.connection.account_relist_seconds),
        handle_key=handle_key,
        fence=live_fence(config),
    )


def live_fence(config: Config) -> LiveFence | None:
    """The Live switch's fence for an environment that requires owner authorization."""
    if not config.environment.requires_owner_authorization:
        return None
    folder = config.root / config.run.data_dir
    folder.mkdir(parents=True, exist_ok=True)
    longest = config.connection.http_connect_timeout_seconds \
        + config.connection.http_read_timeout_seconds
    return LiveFence(Store(folder / config.live.store_file), config, lambda: datetime.now(UTC),
                     timedelta(seconds=config.live.absent_after_request_times * longest))


def bot_handle_key(config: Config) -> bytes:
    """The bot's account handle key (broker/choice.py), made once; a file that is not a key
    refuses the start."""
    try:
        return handle_key(config)
    except ChoiceUnreadable as exc:
        raise AdapterConfigError(str(exc)) from None


def chosen_account(config: Config) -> str | None:
    """The handle of the account the operator chose (broker/choice.py), or None. A choice
    file that cannot be used refuses the start: never read as "no choice"."""
    try:
        return read_choice(config)
    except ChoiceUnreadable as exc:
        raise AdapterConfigError(str(exc)) from None


def chosen_broker(config: Config, on_token_pending: Callable[[], None] = _no_token_hook,
                  transport: Transport | None = None) -> WebullBroker:
    """The broker on the account the bot trades, for the processes beside the run (watchdog,
    `require-flat`, the manual commands): the chosen account as the run resolves it, or
    without a choice the one `resolve_account` picks. A chosen account the list does not name
    refuses (AdapterConfigError): its positions and orders are unknown, never read as flat."""
    chosen = chosen_account(config)
    broker = broker_from_config(config, transport, on_token_pending=on_token_pending,
                                handle_key=bot_handle_key(config) if chosen else None)
    broker.resolve_account(chosen)
    if broker.chosen_missing:
        raise AdapterConfigError("the chosen account is not listed for the broker key: its "
                                 "positions and orders are unknown")
    return broker


def probe_broker(config: Config, on_token_pending: Callable[[], None] = _no_token_hook,
                 ) -> WebullBroker:
    """The broker for the manual probe commands (their quotes come from Massive)."""
    transport = SdkTransport(settings_from_config(config), on_token_pending)
    broker = broker_from_config(config, transport, budget_from_config(config),
                                handle_key=bot_handle_key(config))
    broker.resolve_account(chosen_account(config))
    return broker


def bot_adapters(
    config: Config, on_token_pending: Callable[[], None] = _no_token_hook,
) -> WebullBroker:
    """The broker for `tickr run`. The run reads no Webull market data: lists, profiles, bars
    and quotes come from Massive (runtime.massive_market)."""
    transport = SdkTransport(settings_from_config(config), on_token_pending)
    broker = broker_from_config(config, transport, budget_from_config(config),
                                handle_key=bot_handle_key(config))
    broker.resolve_account(chosen_account(config))
    return broker
