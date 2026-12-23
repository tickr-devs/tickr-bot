"""The account the operator chooses: the adapter lists the key's accounts by handle and, at the
start, trades the chosen one (or says it is missing); the choice file keeps it."""

from __future__ import annotations

import json
import logging
import os
from collections import deque
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tickr.broker.base import AccountChooser, BrokerCapabilities, BrokerError
from tickr.broker.budget import RequestBudget, RouteLimit
from tickr.broker.choice import (
    ChoiceUnreadable,
    account_handle,
    choice_path,
    handle_key,
    key_path,
    read_choice,
    restore_choice,
    write_choice,
)
from tickr.broker.webull import (
    AdapterConfigError,
    Route,
    TransportFailure,
    WebullBroker,
    WireResponse,
    bot_handle_key,
    chosen_account,
    chosen_broker,
)
from tickr.config import ConfigError, GateResult, load, loads

ROOT = Path(__file__).resolve().parents[2]
CAPABILITIES = BrokerCapabilities("Webull", 32, Decimal("0.01"), True)
PREFIXES = ("ap-", "probe-")
CONFIGURED = "CANARY-OLD-1100"
MARGIN = "CANARY-NEW-4410"
CASH = "CANARY-CASH-1"
KEY = b"k" * 32


def handle(account_id: str) -> str:
    return account_handle(KEY, account_id)


def listing(*rows: tuple[str, str, str, str]) -> WireResponse:
    return WireResponse(200, [{"account_id": a, "account_number": n, "account_label": label,
                               "account_class": c} for a, n, label, c in rows])


LISTED = listing((CASH, "5MV07310", "Individual Cash", "INDIVIDUAL_CASH"),
                 (MARGIN, "5MV04821", "Individual Margin", "INDIVIDUAL_MARGIN"),
                 ("CANARY-FUT-2", "", "", "FUTURES"))


class Script:
    """A scripted transport that, like SdkTransport, names a chosen account."""

    def __init__(self, *responses: WireResponse | Exception) -> None:
        self.responses: deque[WireResponse | Exception] = deque(responses)
        self.sent: list[Route] = []
        self.configured_account = CONFIGURED
        self.account_id = CONFIGURED

    def send(self, route: Route, params: dict[str, Any]) -> WireResponse:
        self.sent.append(route)
        item = self.responses.popleft()
        if isinstance(item, Exception):
            raise item
        return item

    def is_own_account(self, account_id: str) -> bool:
        return account_id == self.account_id

    def use_account(self, account_id: str) -> None:
        self.account_id = account_id


def broker(*responses: WireResponse | Exception, follow: bool = True,
           key: bytes | None = KEY) -> tuple[WebullBroker, Script]:
    transport = Script(*responses)
    budget = RequestBudget(RouteLimit(30, 60, 60), clock=lambda: 1000.0)
    b = WebullBroker(transport, budget, 3, CAPABILITIES, PREFIXES,
                     lambda _protective: GateResult(True, "test: open"), clock=lambda: 1000.0,
                     history_max_pages=3, history_fill_max_pages=3, cash_activities_max_pages=3,
                     follow_account_class=follow, account_relist_seconds=60.0,
                     handle_key=key)
    return b, transport


def test_the_adapter_is_what_the_runtime_checks_for():
    assert isinstance(broker()[0], AccountChooser)


def test_without_a_handle_key_nothing_is_listed_or_chosen():
    b, _ = broker(LISTED, key=None)
    with pytest.raises(BrokerError):
        b.account_choices()
    with pytest.raises(AdapterConfigError, match="no account handles"):
        b.resolve_account(handle(MARGIN))


def test_choices_name_each_account_by_handle_never_by_id_or_number():
    b, transport = broker(LISTED)
    transport.account_id = MARGIN
    choices = b.account_choices()
    assert [(c.label, c.number_last4, c.tradable, c.in_use) for c in choices] == [
        ("Individual Cash", "7310", False, False), ("Individual Margin", "4821", True, True),
        ("FUTURES", None, False, False)]
    assert [c.handle for c in choices] == [handle(CASH), handle(MARGIN), handle("CANARY-FUT-2")]
    text = repr(choices)
    assert "CANARY" not in text and "5MV0" not in text


def test_a_chosen_listed_account_is_traded_and_never_followed_by_class(caplog):
    b, transport = broker(LISTED)
    with caplog.at_level(logging.INFO):
        b.resolve_account(handle(MARGIN))
    assert transport.account_id == MARGIN and not b.chosen_missing
    assert "CANARY" not in caplog.text
    assert b._follow_class is False  # a later denied read never picks by class


def test_a_chosen_account_missing_from_the_list_keeps_the_configured_one_and_says_so():
    b, transport = broker(LISTED)
    b.resolve_account(handle("CANARY-GONE-9"))
    assert transport.account_id == CONFIGURED and b.chosen_missing


def test_with_a_choice_an_unreadable_list_refuses_the_start():
    b, _ = broker(TransportFailure("down"))
    with pytest.raises(AdapterConfigError, match="the chosen account is not confirmed"):
        b.resolve_account(handle(MARGIN))


def test_without_a_choice_the_start_is_as_before():
    b, transport = broker(LISTED)
    b.resolve_account()  # configured not listed: the one margin account (following on)
    assert transport.account_id == MARGIN and not b.chosen_missing


@pytest.fixture
def cfg(tmp_path):
    config = load(ROOT / "config" / "bot.toml")
    return replace(config, root=tmp_path)


def test_the_choice_file_round_trips_owner_only(cfg):
    assert read_choice(cfg) is None
    write_choice(cfg, handle(MARGIN))
    assert read_choice(cfg) == handle(MARGIN) == chosen_account(cfg)
    assert Path(choice_path(cfg)).stat().st_mode & 0o777 == 0o600
    assert MARGIN not in Path(choice_path(cfg)).read_text("utf-8")
    restore_choice(cfg, None)
    assert read_choice(cfg) is None
    restore_choice(cfg, handle(CASH))
    assert read_choice(cfg) == handle(CASH)


@pytest.mark.parametrize("content, cause", [
    ("not json", "unreadable"),
    ('{"format": 1, "environment": "sandbox"}', "malformed"),
    ('{"format": 1, "environment": "sandbox", "account": "ABC"}', "malformed"),
    ('{"format": 2, "environment": "sandbox", "account": "' + "a" * 64 + '"}', "malformed"),
    ('{"format": 1, "environment": "elsewhere", "account": "' + "a" * 64 + '"}',
     "another environment"),
    *(('{"format": 1, "environment": "sandbox", "account": "' + "a" * 64 + '", "generation": '
       + value + "}", "malformed") for value in ("2", "null", '""', "[]", '"x"', '"2\\n"', '"²"')),
])
def test_a_choice_file_that_cannot_be_used_refuses_never_reads_as_no_choice(cfg, content, cause):
    path = Path(choice_path(cfg))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, "utf-8")
    with pytest.raises(ChoiceUnreadable, match=cause):
        read_choice(cfg)
    with pytest.raises(AdapterConfigError, match=cause):
        chosen_account(cfg)


def test_a_choice_counts_only_for_the_key_it_was_made_under(cfg, monkeypatch):
    variable = cfg.environment.generation_variable
    write_choice(cfg, "a" * 64)
    monkeypatch.setenv(variable, "2")  # a key from the site, with the account picked for it
    assert read_choice(cfg) is None
    write_choice(cfg, "b" * 64)
    assert read_choice(cfg) == "b" * 64
    monkeypatch.setenv(variable, "3")
    assert read_choice(cfg) is None


def test_a_generation_that_is_no_number_refuses_the_choice(cfg, monkeypatch):
    monkeypatch.setenv(cfg.environment.generation_variable, "x")
    for use in (lambda: read_choice(cfg), lambda: write_choice(cfg, "a" * 64)):
        with pytest.raises(ChoiceUnreadable, match="not a number"):
            use()


def test_only_a_handle_is_ever_written(cfg):
    with pytest.raises(ValueError):
        write_choice(cfg, MARGIN)
    assert not Path(choice_path(cfg)).exists()
    write_choice(cfg, handle(MARGIN))
    assert set(json.loads(Path(choice_path(cfg)).read_text("utf-8"))) == {
        "format", "environment", "account"}


def test_the_handle_key_is_made_once_owner_only_and_never_replaced(cfg):
    key = handle_key(cfg)
    assert len(key) == 32 and handle_key(cfg) == key == bot_handle_key(cfg)
    assert os.stat(key_path(cfg)).st_mode & 0o777 == 0o600
    other = replace(cfg, root=cfg.root / "other")
    assert handle_key(other) != key  # another bot, another key: handles say nothing of ids


def test_a_handle_key_file_that_is_not_a_key_refuses(cfg):
    path = key_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"short")
    with pytest.raises(ChoiceUnreadable, match="malformed"):
        handle_key(cfg)
    with pytest.raises(AdapterConfigError, match="malformed"):
        bot_handle_key(cfg)
    assert path.read_bytes() == b"short"  # never replaced


def test_a_failed_choice_write_changes_nothing(cfg, monkeypatch):
    write_choice(cfg, handle(CASH))

    def refuse(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(OSError):
        write_choice(cfg, handle(MARGIN))
    assert read_choice(cfg) == handle(CASH)
    assert [p.name for p in Path(choice_path(cfg)).parent.iterdir()
            if p.name.endswith(".tmp")] == []


def test_each_environment_has_choice_files_of_its_own(cfg):
    assert len({e.account_choice_file for e in cfg.environments.values()}) == len(
        cfg.environments)
    write_choice(cfg, handle(MARGIN))
    production = replace(cfg, run=replace(cfg.run, environment="production"))
    assert read_choice(production) is None  # a sandbox choice never stops another start
    text = (ROOT / "config" / "bot.toml").read_text("utf-8").replace(
        'account_choice_file = "production-account-choice.json"',
        'account_choice_file = "sandbox-account-choice.json"')
    with pytest.raises(ConfigError, match="a file of their own"):
        loads(text.encode(), ROOT / "config" / "bot.toml")


def test_the_side_processes_read_the_chosen_account(cfg):
    write_choice(cfg, account_handle(handle_key(cfg), MARGIN))
    transport = Script(LISTED)
    chosen_broker(cfg, transport=transport)
    assert transport.account_id == MARGIN


def test_the_side_processes_refuse_a_missing_chosen_account_never_read_it_as_flat(cfg):
    write_choice(cfg, account_handle(handle_key(cfg), "CANARY-GONE-9"))
    with pytest.raises(AdapterConfigError, match="positions and orders are unknown"):
        chosen_broker(cfg, transport=Script(LISTED))
    with pytest.raises(AdapterConfigError, match="not confirmed"):
        chosen_broker(cfg, transport=Script(TransportFailure("down")))


def test_without_a_choice_the_side_processes_read_the_account_the_run_picks(cfg):
    transport = Script(LISTED)
    chosen_broker(cfg, transport=transport)
    assert transport.account_id == MARGIN and not key_path(cfg).exists()


def test_a_key_made_at_the_same_time_elsewhere_wins_whole(cfg, monkeypatch):
    other = b"o" * 32
    link = os.link

    def racing(source, target):
        Path(target).write_bytes(other)  # the other process linked its key first
        link(source, target)

    monkeypatch.setattr(os, "link", racing)
    assert handle_key(cfg) == other
    assert [p.name for p in key_path(cfg).parent.iterdir()] == [key_path(cfg).name]


def test_a_key_write_that_fails_leaves_no_file_behind(cfg, monkeypatch):
    def failing(source, target):
        raise OSError("disk full")

    monkeypatch.setattr(os, "link", failing)
    with pytest.raises(OSError):
        handle_key(cfg)
    assert not any(key_path(cfg).parent.iterdir())
    monkeypatch.undo()
    assert len(handle_key(cfg)) == 32


def test_the_watchdog_require_flat_and_manual_commands_build_the_chosen_broker(cfg, monkeypatch):
    from tickr import cli
    from tickr.broker import registry
    from tickr.runtime import __main__ as runtime_main

    built: list[str] = []

    class Adapter:
        def chosen_broker(self, config, on_token_pending):
            built.append("chosen")
            return "broker"

    monkeypatch.setattr(registry, "adapter", lambda config: Adapter())
    assert runtime_main.WATCHDOG_BROKER(cfg, lambda: None) == "broker"
    assert runtime_main.FLAT_BROKER(cfg, lambda: None) == "broker"
    assert cli.BROKER_FACTORY(cfg) == "broker"
    assert built == ["chosen"] * 3
