"""The broker adapters the code has, by the name an environment gives in `[environments.*]
broker`. An adapter package is imported only when its broker is the active environment's: its
SDK is an optional dependency, so the demo, the tests and the API never load it.

Each adapter package offers the same factories (`BrokerAdapter`); callers outside the adapter
ask `adapter(config)` for them and never name a broker."""

from __future__ import annotations

import importlib
from collections.abc import Callable
from typing import Any, Protocol, cast

from tickr.broker.base import Broker
from tickr.config import Config

# Broker name (`[environments.*] broker`, a `[brokers.*]` table) -> its adapter package.
ADAPTER_PACKAGES = {"webull": "tickr.broker.webull"}


class BrokerAdapter(Protocol):
    """The factories every adapter package defines, each built from the active environment."""

    def broker_from_config(self, config: Config, *,
                           on_token_pending: Callable[[], None]) -> Broker: ...

    def chosen_broker(self, config: Config, on_token_pending: Callable[[], None]) -> Broker: ...

    def bot_adapters(self, config: Config, on_token_pending: Callable[[], None]) -> Broker: ...

    def probe_broker(self, config: Config, on_token_pending: Callable[[], None]) -> Broker: ...

    def check_token(self, config: Config, on_token_pending: Callable[[], None]) -> None: ...

    def app_key_endings(self, config: Config) -> dict[str, str | None]: ...

    def trade_events_source_from_config(self, config: Config, broker: Any = None) -> Any: ...


def adapter(config: Config) -> BrokerAdapter:
    """The adapter package of the broker the active environment trades with."""
    return cast(BrokerAdapter,
                importlib.import_module(ADAPTER_PACKAGES[config.environment.broker]))

