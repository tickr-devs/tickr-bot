"""The adapter is built only from config/bot.toml values, for every environment."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr import config
from tickr.broker.base import Refused
from tickr.broker.webull import (
    GATE_CLOSED,
    Route,
    WireResponse,
    broker_from_config,
    budget_from_config,
    settings_from_config,
)
from tickr.types import ComboRole, Side

from .test_webull_broker import ScriptedTransport, limit_buy

BOT = Path(__file__).resolve().parents[2] / "config" / "bot.toml"
TEXT = BOT.read_text("utf-8")
ENVIRONMENTS = list(config.load(BOT).environments)


def load_env(tmp_path: Path, name: str) -> config.Config:
    (tmp_path / "config").mkdir()
    target = tmp_path / "config" / "bot.toml"
    target.write_text(
        re.sub(r'(?m)^environment = ".*"$', f'environment = "{name}"', TEXT, count=1), "utf-8"
    )
    return config.load(target)


@pytest.mark.parametrize("name", ENVIRONMENTS)
def test_settings_come_from_the_environment(tmp_path, name):
    cfg = load_env(tmp_path, name)
    env = cfg.connection
    s = settings_from_config(cfg)
    assert s.trading_host == env.http_host and s.trading_host in s.allowed_hosts
    assert s.allowed_hosts == env.hosts
    assert (s.connect_timeout_seconds, s.read_timeout_seconds) == (
        env.http_connect_timeout_seconds, env.http_read_timeout_seconds)
    assert s.account_id_env == env.account_variable
    assert s.token_dir.endswith(env.token_dir) and cfg.run.data_dir in s.token_dir


@pytest.mark.parametrize("name", ENVIRONMENTS)
def test_budget_uses_default_and_route_limits(tmp_path, name):
    cfg = load_env(tmp_path, name)
    env = cfg.connection
    budget = budget_from_config(cfg, clock=lambda: 0.0)
    for route in Route:
        limit = budget.limit_for(route.path)  # the whole limit: no other process reads Webull
        if route.path in env.route_limits:
            count, window = env.route_limits[route.path]
            assert (limit.max_requests, limit.window_seconds) == (count, float(window))
        else:
            assert limit.max_requests == env.requests_per_route_per_minute
        assert limit.pause_after_429_seconds == float(env.rate_limit_cooldown_seconds)


@pytest.mark.parametrize("name", ENVIRONMENTS)
def test_gate_follows_config(tmp_path, name):
    cfg = load_env(tmp_path, name)
    transport = ScriptedTransport()
    broker = broker_from_config(cfg, transport)
    if config.trading_gate(cfg).open:
        return  # an open gate is exercised by the broker tests
    with pytest.raises(Refused) as exc:
        broker.place(limit_buy())
    assert exc.value.code == GATE_CLOSED
    assert transport.sent == []


def broker_during_a_key_change(tmp_path, monkeypatch, pending: str):
    """The real adapter of an environment whose gate is open but for the key change `pending`."""
    name = next(n for n, e in config.load(BOT).environments.items()
                if e.trading_enabled and not e.requires_owner_authorization)
    cfg = load_env(tmp_path, name)
    state = cfg.root / cfg.run.data_dir / "broker-state.json"
    env = replace(cfg.environment, credential_state_file=str(state))
    cfg = replace(cfg, environments={**cfg.environments, name: env})
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"format": 1, "environment": name, "owner": "1", "generation": 3,
                                 "issued": 4, "account_digest": "ab" * 32, "key_last4": "8K2Q",
                                 "account_label": "Margin · •••• 4821", "pending": pending,
                                 "changing_since": None}),
                     "utf-8")
    monkeypatch.setenv(env.generation_variable, "3")
    ack = WireResponse(200, {"client_order_id": "ap-1", "order_id": "X"})
    transport = ScriptedTransport(ack, ack, ack)
    return broker_from_config(cfg, transport), transport


def protective_sends(broker):
    sell = replace(limit_buy(), side=Side.SELL)
    return (lambda: broker.place(sell), lambda: broker.cancel("ap-1"),
            lambda: broker.replace_stop_price("ap-1", D("1"), D("9")))


def entry_sends(broker):
    return (lambda: broker.place(limit_buy()),
            lambda: broker.place_combo("ap-c", [(ComboRole.MASTER, limit_buy())]))


def assert_refused(sends):
    for send in sends:
        with pytest.raises(Refused) as exc:
            send()
        assert exc.value.code == GATE_CLOSED


@pytest.mark.parametrize("pending", ["replace", "remove_when_flat"])
def test_a_key_change_stops_entries_and_lets_protection_through(tmp_path, monkeypatch, pending):
    broker, transport = broker_during_a_key_change(tmp_path, monkeypatch, pending)
    assert_refused(entry_sends(broker))
    assert transport.sent == []
    for send in protective_sends(broker):
        send()
    assert [route for route, _ in transport.sent] == [Route.PLACE, Route.CANCEL, Route.REPLACE]


def test_a_key_taken_out_at_once_sends_nothing(tmp_path, monkeypatch):
    broker, transport = broker_during_a_key_change(tmp_path, monkeypatch, "remove_now")
    assert_refused(entry_sends(broker) + protective_sends(broker))
    assert transport.sent == []
