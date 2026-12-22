"""The adapter registry: one adapter package per broker config accepts, chosen by the active
environment's `broker`, imported only then."""

from __future__ import annotations

import importlib
from pathlib import Path

from tickr import config
from tickr.broker import registry

BOT = Path(__file__).resolve().parents[2] / "config" / "bot.toml"


def test_every_broker_config_accepts_has_an_adapter_package_and_back():
    assert set(registry.ADAPTER_PACKAGES) == set(config.BROKER_PROBES)


def test_the_active_environment_names_its_adapter():
    cfg = config.load(BOT)
    module = registry.adapter(cfg)
    assert module is importlib.import_module(registry.ADAPTER_PACKAGES[cfg.environment.broker])
    for factory in ("broker_from_config", "bot_adapters", "probe_broker", "check_token",
                    "app_key_endings", "trade_events_source_from_config"):
        assert callable(getattr(module, factory))
