"""Turning live trading on and off from a signed-in app (api/livetrading.py), over the live
socket, on a repo whose gated environment has a committed key and an authorization."""

from __future__ import annotations

import base64
import json
import sqlite3
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from live.test_authorize import NOW, commit, repo  # noqa: F401 - the fixture

from tickr.api import contract, livetrading, revoke
from tickr.api.server import settings_from_config
from tickr.live import authorize
from tickr.live.control import Cause, State, Store, StoreUnusable

from .live_call import over_live
from .test_remote import REMOTE, remote, with_remote_hosts
from .test_server import doc
from .test_session import NAME, alerts, serve  # noqa: F401 - fixtures
from .test_signin import GRANTS, RULES, _key

LIMIT = "max_daily_loss_usd"


class Phone:
    """A device signed in with a step-up key of its own."""

    def __init__(self, server, with_key=True):
        self.server = server
        self._private = ec.generate_private_key(ec.SECP256R1())
        point = self._private.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        body = {"grant": GRANTS["tokens"]["valid"], "name": NAME}
        if with_key:
            body["step_up_key"] = base64.b64encode(point).decode()
        response, payload = remote(server, "POST", "/session", body=body)
        assert response.status == 200, payload
        self.token = doc(payload)["access_token"]

    def post(self, path, **body):
        response, payload = over_live(self.server, "POST", path, self.token, body=body)
        return response.status, json.loads(payload)

    def intent(self, environment):
        return self.post(livetrading.INTENT_ROUTE, environment=environment)

    def confirm(self, intent):
        signature = self._private.sign(intent["message"].encode(), ec.ECDSA(hashes.SHA256()))
        return self.post(livetrading.CONFIRM_ROUTE, environment=intent["environment"],
                         intent_id=intent["intent_id"],
                         signature=base64.b64encode(signature).decode())

    def turn_on(self, environment):
        status, intent = self.intent(environment)
        assert status == 200, intent
        return self.confirm(intent)

    def row(self, environment):
        status, found = over_live(self.server, "GET", "/broker", self.token)
        assert status.status == 200, found
        return _row(json.loads(found), environment)


def _row(broker, environment):
    row = next(r for r in broker["environments"] if r["environment"] == environment)
    return row["live_ready"], row["live_state"], row["live_on"], row["limits_to_confirm"]


@pytest.fixture
def server(repo, serve):  # noqa: F811
    authorize.write(authorize.draft(repo, repo.environment_name, NOW))
    cfg = with_remote_hosts(repo, REMOTE)
    settings = replace(settings_from_config(cfg, repo.root / "config" / "bot.toml"), port=0,
                       remote_port=0, signin_rules=RULES, signin_key=_key())
    contract.write_broker(settings.broker_path, contract.BrokerV1(tuple(
        contract.BrokerEnvironmentV1(name, env.requires_owner_authorization, None, None, None,
                                     None) for name, env in repo.environments.items())))
    return serve(settings)


def _own(repo, **values):  # noqa: F811
    """The owner's settings as the apps change them."""
    path = repo.root / repo.run.data_dir / repo.api.settings_overrides_file
    lines = "".join(f'"risk.{key}" = {value}\n' for key, value in values.items())
    path.write_text(f"[platform]\n{lines}", "utf-8")


def test_live_is_turned_on_by_the_signed_text_and_off_without_one(server, repo, alerts):  # noqa: F811
    phone, name = Phone(server), repo.environment_name
    assert phone.row(name) == (True, "off", False, False)
    assert phone.row(repo.default_environment)[1] is None
    status, intent = phone.intent(name)
    assert (status, intent["confirms"], intent["next_limits"]) == (200, "live_on", None)
    assert intent["limits"][LIMIT] == str(repo.risk.max_daily_loss_usd)
    assert (intent["changed"], intent["next_from"]) == ([], None)
    status, broker = phone.confirm(intent)
    assert status == 200 and _row(broker, name) == (True, "on", True, False)
    assert any("live trading on" in text for _, text in alerts.shown)
    assert phone.confirm(intent)[0] == 409  # once
    status, broker = phone.post(livetrading.OFF_ROUTE, environment=name)
    assert status == 200 and _row(broker, name) == (True, "turning_off", False, False)


def test_until_the_bot_moved_it_is_starting(server, repo):  # noqa: F811
    server.live_trading._running = repo.default_environment
    phone = Phone(server)
    assert _row(phone.turn_on(repo.environment_name)[1], repo.environment_name)[1:3] == (
        "starting", False)


def test_a_changed_limit_waits_for_a_confirmation_of_the_new_one(server, repo):  # noqa: F811
    phone, name = Phone(server), repo.environment_name
    phone.turn_on(name)
    _own(repo, max_daily_loss_usd=4000)
    assert phone.row(name) == (True, "limits_changed", True, True)
    # The bot saw it too.
    server.live_trading._store.authority_changed(
        server.live_trading._authority(server.live_trading._config(name), None))
    status, intent = phone.intent(name)
    assert (intent["confirms"], intent["limits"][LIMIT]) == ("limits", "4000")
    assert (intent["changed"], intent["next_from"]) == ([f"risk.{LIMIT}"], None)
    assert _row(phone.confirm(intent)[1], name) == (True, "on", True, False)


def test_a_limit_of_the_next_day_is_confirmed_ahead(server, repo, monkeypatch):  # noqa: F811
    phone, name = Phone(server), repo.environment_name
    phone.turn_on(name)
    text = repo.text.replace(f"{LIMIT} = {repo.risk.max_daily_loss_usd}".encode(),
                             f"{LIMIT} = 7000".encode())
    assert text != repo.text
    monkeypatch.setattr(livetrading, "next_day_text", lambda paths: text)
    assert phone.row(name) == (True, "on", True, True)
    status, intent = phone.intent(name)
    assert (intent["confirms"], intent["next_limits"][LIMIT]) == ("next_limits", "7000")
    assert intent["changed"] == [f"risk.{LIMIT}"]
    assert intent["next_from"] > intent["expires_at"]
    assert _row(phone.confirm(intent)[1], name) == (True, "on", True, False)
    assert phone.intent(name)[1]["cause"] == livetrading.TEXTS[Cause.NOT_OFF]


def test_what_changes_between_the_question_and_the_answer_refuses_it(server, repo):  # noqa: F811
    phone, name = Phone(server), repo.environment_name
    _, intent = phone.intent(name)
    _own(repo, max_daily_loss_usd=4000)
    status, refused = phone.confirm(intent)
    assert (status, [c["code"] for c in refused["cause_codes"]]) == (409, ["confirmation_stale"])
    assert phone.row(name)[1] == "off"


def test_without_a_valid_authorization_or_key_it_cannot_be_turned_on(server, repo):  # noqa: F811
    phone, name = Phone(server), repo.environment_name
    commit(repo, account_digest="cd" * 32)  # not the authorized account
    assert phone.row(name)[0] is False
    status, refused = phone.intent(name)
    assert (status, refused["cause_codes"][0]["code"]) == (409, "authorization_missing")
    commit(repo, generation=0, owner=None, account_digest=None, key_last4=None,
           account_label=None)  # no key at all
    assert phone.row(name)[0] is False
    assert phone.intent(name)[1]["cause_codes"][0]["code"] == "authorization_missing"
    commit(repo, owner="2")
    authorize.write(authorize.draft(repo, name, NOW))
    assert phone.intent(name)[1]["cause_codes"][0]["code"] == "not_owner"


def test_a_device_without_a_step_up_key_may_only_turn_it_off(server, repo):  # noqa: F811
    phone, name = Phone(server, with_key=False), repo.environment_name
    status, refused = phone.intent(name)
    assert (status, refused["error"]) == (403, "biometric_required")
    assert phone.post(livetrading.OFF_ROUTE, environment=name)[0] == 200


def test_a_security_change_of_the_account_ends_live(server, repo):  # noqa: F811
    phone, name = Phone(server), repo.environment_name
    phone.turn_on(name)
    version = server.live_trading._store.switch(name).security_version
    revoke.apply(server, "1", version + 1)
    assert server.live_trading._store.switch(name).state is State.WINDING_DOWN


@pytest.mark.parametrize("failure", [sqlite3.OperationalError, StoreUnusable])
def test_a_revoke_that_could_not_end_live_is_tried_again(server, monkeypatch, failure):
    def locked(*_):
        raise failure("locked")
    monkeypatch.setattr(Store, "raise_floor", locked)
    with pytest.raises(revoke.CleanupPending, match="live trading not ended"):
        revoke.apply(server, "1", 9)


def test_a_wrong_body_or_an_unreadable_switch_changes_nothing(server, repo, monkeypatch):  # noqa: F811
    phone, name = Phone(server), repo.environment_name
    for path, body in ((livetrading.INTENT_ROUTE, {}),
                       (livetrading.INTENT_ROUTE, {"environment": repo.default_environment}),
                       (livetrading.OFF_ROUTE, {"environment": name, "more": "x"}),
                       (livetrading.CONFIRM_ROUTE, {"environment": name, "intent_id": 1,
                                                    "signature": ""})):
        assert phone.post(path, **body)[0] == 400

    def locked(*_):
        raise sqlite3.OperationalError("locked")
    monkeypatch.setattr(Store, "switch", locked)
    status, refused = phone.intent(name)
    assert (status, refused["cause_codes"][0]["code"]) == (503, "live_switch_unreadable")


def test_a_store_that_cannot_be_opened_refuses_only_what_needs_it(server, repo):  # noqa: F811
    path = repo.root / repo.run.data_dir / repo.live.store_file
    Store(path)
    path.chmod(0o640)
    phone, name = Phone(server), repo.environment_name
    for refused in (phone.intent(name), phone.post(livetrading.OFF_ROUTE, environment=name)):
        assert (refused[0], refused[1]["cause_codes"][0]["code"]) == (503, "live_switch_unreadable")
    assert over_live(server, "GET", "/broker", phone.token)[0].status == 503
    assert over_live(server, "GET", "/status", phone.token)[0].status == 200
    path.chmod(0o600)
    assert phone.intent(name)[0] == 200


def test_as_shipped_there_is_nothing_to_turn_on(tmp_path):
    from tickr import config

    from .test_server import ROOT
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    assert settings_from_config(cfg, ROOT / "config" / "bot.toml").live_trading is None


