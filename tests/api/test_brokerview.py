"""GET /broker for keys entered on the site: the bot's file joined with the key state
(api/brokerview.py), at each step of a change."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from baseline import env_keys

from tickr import config
from tickr.api import brokerview, contract
from tickr.api.contract import BrokerChangeKind, BrokerChangeState, BrokerKeyState
from tickr.api.server import settings_from_config
from tickr.broker.keystate import KeyState, KeyStateRefused

from .test_server import ROOT, doc, request
from .test_server import api as api  # noqa: F401 - fixtures used below
from .test_server import settings as settings  # noqa: F401

T0 = datetime(2026, 11, 13, 15, 0, tzinfo=UTC)
FIRST, SECOND = ("8K2Q", "••••4821"), ("7Z1A", "••••9034")
DIGEST = "ab" * 32
KIND, STATE = BrokerChangeKind, BrokerChangeState
LIVE = contract.BrokerEnvironmentV1("live", True, None, None, False, False)
PAPER = contract.BrokerEnvironmentV1("paper", False, None, None, None, None)


@pytest.fixture
def state(tmp_path):
    made = KeyState(tmp_path / "live.json", "live")
    made.create()
    return made


def _running(generation, key=FIRST):
    """The bot's own row once it reads with the key of `generation`."""
    active = contract.BrokerKeyV1(*key, generation, T0,
                                  BrokerKeyState.WORKING, None)
    return replace(LIVE, active=active, live_ready=True, live_on=True)


def _shown(state, row=LIVE):
    written = contract.BrokerV1((PAPER, row))
    paper, live = brokerview.with_entered_keys(written, {"live": state._path}).environments
    assert paper == PAPER  # an environment with its keys in the env file stays as written
    return live


def _step(shown):
    return (shown.change.kind, shown.change.state, shown.change.key_last4,
            shown.change.account_label)


def _connect(state, key=FIRST, seen=None):
    state.begin(KIND.REPLACE, seen, T0)
    return state.install("1", DIGEST, *key)


def test_no_key_connected_whatever_an_older_file_says(state):
    shown = _shown(state, _running(0))
    assert (shown.active, shown.change, shown.live_ready, shown.live_on) \
        == (None, None, False, False)


def test_a_first_key_waits_for_the_bot_then_is_confirmed(state):
    _connect(state)
    shown = _shown(state, _running(0))  # the env file's key was never entered here
    assert shown.active is None and shown.change.requested_at == T0
    assert _step(shown) == (KIND.REPLACE, STATE.RESTART_PENDING, *FIRST)
    shown = _shown(state, _running(1))
    assert _step(shown) == (KIND.REPLACE, STATE.APPLYING, *FIRST)
    assert shown.active.generation == 1 and not shown.live_ready and not shown.live_on
    state.settle()
    shown = _shown(state, _running(1))
    assert shown == replace(_running(1), active=replace(_running(1).active,
                                                        account_digest=DIGEST))


def test_the_old_key_is_shown_until_the_bot_runs_the_new_one(state):
    _connect(state)
    state.settle()
    state.begin(KIND.REPLACE, 1, T0)
    assert _step(_shown(state, _running(1))) == (KIND.REPLACE, STATE.APPLYING, None, None)
    state.install("1", DIGEST, *SECOND)
    shown = _shown(state, _running(1))
    assert (shown.active.key_last4, shown.active.account_digest) == ("8K2Q", None)
    assert _step(shown) == (KIND.REPLACE, STATE.RESTART_PENDING, *SECOND)


def test_a_key_no_bot_runs_is_shown_from_the_key_state(state):
    _connect(state)
    state.settle()
    shown = _shown(state)
    assert (shown.active.key_last4, shown.active.account_label, shown.active.generation,
            shown.active.state, shown.active.checked_at) \
        == (*FIRST, 1, BrokerKeyState.CHECKING, None)
    assert (shown.change, shown.live_ready, shown.live_on) == (None, False, False)


def test_the_masked_account_is_the_same_before_and_after_the_bot_runs_the_key(state):
    _connect(state)
    waiting, bare = _shown(state, _running(0)), _running(1, (FIRST[0], "••••"))
    started = _shown(state, bare)  # its first account read is still to come
    assert waiting.change.account_label == started.change.account_label \
        == started.active.account_label == "••••4821"


def test_a_change_with_an_unknown_name_is_refused(state):
    state.begin("connect", None, T0)
    with pytest.raises(KeyStateRefused, match="unknown change"):
        _shown(state)


def test_a_removal_waits_for_a_flat_account_then_leaves_nothing(state):
    _connect(state)
    state.settle()
    state.begin(KIND.REMOVE_WHEN_FLAT, 1, T0)
    shown = _shown(state, _running(1))
    assert _step(shown) == (KIND.REMOVE_WHEN_FLAT, STATE.WAITING_FLAT, None, None)
    assert shown.active.generation == 1
    state.begin(KIND.REMOVE_NOW, 1, T0)
    state.clear()
    shown = _shown(state, _running(1))
    assert _step(shown) == (KIND.REMOVE_NOW, STATE.APPLYING, None, None)
    assert shown.active is None
    state.settle()
    assert _shown(state, _running(1)).change is None


def test_the_route_serves_it_and_refuses_a_damaged_state(api, settings, state):  # noqa: F811
    server, _ = api
    server.settings = replace(settings, key_states={"live": state._path})
    contract.write_broker(settings.broker_path, contract.BrokerV1((PAPER, LIVE)))
    _connect(state)
    resp, payload = request(server, "GET", "/broker")
    assert resp.status == 200
    assert doc(payload)["environments"][1]["change"]["state"] == "restart_pending"
    state._path.write_text("{")
    resp, payload = request(server, "GET", "/broker")
    assert (resp.status, doc(payload)["cause"]) == (503, "the key state is unreadable")
    state._path.unlink()
    assert request(server, "GET", "/broker")[0].status == 503


def test_a_first_key_is_shown_before_any_bot_wrote_its_file(api, settings, state):  # noqa: F811
    server, _ = api
    server.settings = replace(settings, key_states={"live": state._path},
                              real_money=frozenset({"live"}))
    assert not settings.broker_path.exists()
    _connect(state)
    resp, payload = request(server, "GET", "/broker")
    assert resp.status == 200
    (row,) = doc(payload)["environments"]
    assert (row["environment"], row["real_money"], row["active"], row["live_ready"],
            row["live_on"]) == ("live", True, None, False, False)
    assert (row["change"]["state"], row["change"]["key_last4"]) == ("restart_pending", "8K2Q")


def test_the_api_takes_the_key_states_and_real_money_from_the_config(tmp_path):
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    real = {name: env.requires_owner_authorization for name, env in cfg.environments.items()}
    assert sorted(real.values()) == [False, True]
    states = {name: tmp_path / f"{name}.json" for name in real}
    entered = settings_from_config(replace(cfg, environments={
        name: replace(env, credential_state_file=str(states[name]))
        for name, env in cfg.environments.items()}))
    assert entered.key_states == states
    assert entered.real_money == {name for name, needs in real.items() if needs}
    assert settings_from_config(env_keys(cfg)).key_states == {}


def test_before_any_bot_an_environment_without_real_money_has_no_live_flags(tmp_path):
    paper = KeyState(tmp_path / "paper.json", "paper")
    paper.create()
    (row,) = brokerview.without_bot({"paper": paper._path}, {"live"}).environments
    assert row == PAPER
