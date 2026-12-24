"""Turning live trading on and off from a signed-in app (api/livetrading.py), over the live
socket, on a repo whose gated environment has a committed key and an authorization."""

from __future__ import annotations

import base64
import json
import sqlite3
from dataclasses import replace
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from live.test_authorize import NOW, commit, repo  # noqa: F401 - the fixture

from tickr.api import attest, contract, livetrading, revoke
from tickr.api.server import settings_from_config
from tickr.live import authorize
from tickr.live.control import Cause, State, Store, StoreUnusable

from .fake_apple import FakeApple
from .live_call import over_live
from .test_contract import FIXTURES
from .test_remote import REMOTE, remote, with_remote_hosts
from .test_server import doc
from .test_session import NAME, alerts, serve  # noqa: F401 - fixtures
from .test_signin import GRANTS, RULES, _key

LIMIT = "max_daily_loss_usd"
APP = "2C66ZTA2N4.bot.tickr.ios"


class Phone:
    """A device signed in with a step-up key of its own."""

    def __init__(self, server, with_key=True, apple=None):
        self.server = server
        self._private = ec.generate_private_key(ec.SECP256R1())
        point = self._private.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        body = {"name": NAME}
        if with_key:
            body["step_up_key"] = base64.b64encode(point).decode()
        self.body, self._apple = body, apple
        self.sign_in("valid")

    def sign_in(self, grant):
        body = self.body | {"grant": GRANTS["tokens"][grant]}
        if self._apple is not None:
            body["step_up_attestation"] = self._apple.attest(
                attest.client_data(body["step_up_key"], body["grant"]), APP)
        response, payload = remote(self.server, "POST", "/session", body=body)
        assert response.status == 200, payload
        self.session = doc(payload)
        self.token = self.session["access_token"]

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


def _code(refused):
    return refused["cause_codes"][0]["code"]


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


@pytest.fixture
def one_issuer(repo, serve):  # noqa: F811
    """The API with the site and the apps signing in through one issuer: a revoke is the apps'."""
    authorize.write(authorize.draft(repo, repo.environment_name, NOW))
    cfg = with_remote_hosts(repo, REMOTE)
    settings = replace(settings_from_config(cfg, repo.root / "config" / "bot.toml"), port=0,
                       remote_port=0, signin_rules=RULES, signin_key=_key())
    if settings.web is not None:
        settings = replace(settings, web=replace(settings.web, signin=replace(
            settings.web.signin, issuer=RULES.issuer)))
    contract.write_broker(settings.broker_path, contract.BrokerV1(tuple(
        contract.BrokerEnvironmentV1(name, env.requires_owner_authorization, None, None, None,
                                     None) for name, env in repo.environments.items())))
    return serve(settings)


@pytest.fixture
def apple(server, monkeypatch):
    made = FakeApple(server.clock())
    monkeypatch.setattr(attest, "APPLE_ROOT", made.root)
    return made


def _own(repo, **values):  # noqa: F811
    """The owner's settings as the apps change them."""
    path = repo.root / repo.run.data_dir / repo.api.settings_overrides_file
    lines = "".join(f'"risk.{key}" = {value}\n' for key, value in values.items())
    path.write_text(f"[platform]\n{lines}", "utf-8")


def test_live_is_turned_on_by_the_signed_text_and_off_without_one(server, repo, apple, alerts):  # noqa: F811
    phone, name = Phone(server, apple=apple), repo.environment_name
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


def test_until_the_bot_moved_it_is_starting(server, repo, apple):  # noqa: F811
    server.live_trading._running = repo.default_environment
    phone = Phone(server, apple=apple)
    assert _row(phone.turn_on(repo.environment_name)[1], repo.environment_name)[1:3] == (
        "starting", False)


@pytest.mark.parametrize("seen", [False, True])  # by the bot
def test_a_changed_limit_waits_for_a_confirmation_of_the_new_one(server, repo, apple, seen):  # noqa: F811
    phone, name = Phone(server, apple=apple), repo.environment_name
    phone.turn_on(name)
    _own(repo, max_daily_loss_usd=4000)
    assert phone.row(name) == (True, "limits_changed", True, True)
    if seen:
        server.live_trading._store.authority_changed(
            server.live_trading._authority(server.live_trading._config(name), None))
        assert phone.row(name) == (True, "limits_changed", True, True)
    status, intent = phone.intent(name)
    assert (intent["confirms"], intent["limits"][LIMIT]) == ("limits", "4000")
    assert (intent["changed"], intent["next_from"]) == ([f"risk.{LIMIT}"], None)
    assert _row(phone.confirm(intent)[1], name) == (True, "on", True, False)


def test_a_limit_of_the_next_day_is_confirmed_ahead(server, repo, apple, monkeypatch):  # noqa: F811
    phone, name = Phone(server, apple=apple), repo.environment_name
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


def test_todays_changed_limit_is_named_also_while_another_waits(server, repo, apple, monkeypatch):  # noqa: F811
    phone, name = Phone(server, apple=apple), repo.environment_name
    phone.turn_on(name)
    _own(repo, max_daily_loss_usd=4000)
    monkeypatch.setattr(livetrading, "next_day_text", lambda paths: repo.text)
    _, intent = phone.intent(name)
    assert (intent["confirms"], intent["changed"]) == ("limits", [f"risk.{LIMIT}"])
    assert (intent["limits"][LIMIT], intent["next_limits"][LIMIT]) == (
        "4000", str(repo.risk.max_daily_loss_usd))


@pytest.mark.parametrize("broken", [False, True])
def test_next_day_limits_that_cannot_be_told_are_not_signed_around(server, repo, apple, broken):  # noqa: F811
    phone, name = Phone(server, apple=apple), repo.environment_name
    _, intent = phone.intent(name)
    history = json.loads((FIXTURES / "settings-history-v1.json").read_text("utf-8"))
    history["versions"][-1]["state"] = "writing"
    path = server.live_trading._paths.history
    path.write_text("not json" if broken else json.dumps(history), "utf-8")
    assert phone.row(name)[1] == "off"  # nothing of the next day is asked while it is off
    for status, refused in (phone.intent(name), phone.confirm(intent)):
        assert (status, _code(refused)) == (503, "live_switch_unreadable")
    path.unlink()
    assert _row(phone.confirm(intent)[1], name)[1] == "on"
    path.write_text("not json", "utf-8")
    assert over_live(server, "GET", "/broker", phone.token)[0].status == 503


def test_a_confirmation_that_is_not_the_asked_one_changes_nothing(server, repo, apple):  # noqa: F811
    phone, name = Phone(server, apple=apple), repo.environment_name
    _, first = phone.intent(name)
    _, second = phone.intent(name)
    unsigned = {"environment": name, "intent_id": second["intent_id"],
                "signature": base64.b64encode(b"not a signature").decode()}
    for (status, refused), code in (
            (phone.confirm(first), "confirmation_used"),  # a newer one replaced it
            (phone.confirm(second | {"intent_id": "unknown"}), "confirmation_unknown"),
            (phone.confirm(second | {"message": first["message"]}), "step_up_invalid"),
            (phone.post(livetrading.CONFIRM_ROUTE, **unsigned), "step_up_invalid")):
        assert (status, _code(refused)) == (409, code)
        assert phone.row(name)[1] == "off"
    assert _row(phone.confirm(second)[1], name)[1] == "on"  # the open one stayed open


def test_a_confirmation_counts_only_for_the_configured_seconds(server, repo, apple):  # noqa: F811
    phone, name = Phone(server, apple=apple), repo.environment_name
    lifetime = timedelta(seconds=repo.live.confirm_seconds)
    _, intent = phone.intent(name)
    server.clock.now += lifetime
    status, refused = phone.confirm(intent)
    assert (status, _code(refused)) == (409, "confirmation_late")
    assert phone.row(name)[1] == "off"
    _, intent = phone.intent(name)
    server.clock.now += lifetime - timedelta(seconds=1)
    assert phone.confirm(intent)[0] == 200


def test_a_new_sign_in_cannot_confirm_what_the_ended_one_asked(server, repo, apple):  # noqa: F811
    phone, name = Phone(server, apple=apple), repo.environment_name
    _, intent = phone.intent(name)
    assert remote(server, "DELETE", "/session", token=phone.token)[0].status == 204
    phone.sign_in("valid_mac_list_audience")
    status, refused = phone.confirm(intent)
    assert (status, _code(refused)) == (409, "confirmation_stale")
    assert phone.row(name)[1] == "off"


def test_a_sign_in_older_than_a_security_change_turns_nothing_on(server, repo, apple):  # noqa: F811
    phone, name = Phone(server, apple=apple), repo.environment_name
    _, intent = phone.intent(name)
    server.live_trading.raise_floor("1", 99)
    status, refused = phone.intent(name)
    assert (status, _code(refused)) == (409, "sign_in_too_old")
    assert phone.confirm(intent)[0] == 409
    assert phone.row(name)[1] == "off"


def test_what_an_earlier_key_opened_ends_before_live_is_turned_on_again(server, repo, apple):  # noqa: F811
    phone, name = Phone(server, apple=apple), repo.environment_name
    phone.turn_on(name)
    commit(repo, account_digest="cd" * 32)
    authorize.write(authorize.draft(repo, name, NOW))
    assert phone.row(name)[1] == "turning_off"
    status, refused = phone.intent(name)
    assert (status, _code(refused)) == (409, "live_still_ending")


def test_what_changes_between_the_question_and_the_answer_refuses_it(server, repo, apple):  # noqa: F811
    phone, name = Phone(server, apple=apple), repo.environment_name
    _, intent = phone.intent(name)
    _own(repo, max_daily_loss_usd=4000)
    status, refused = phone.confirm(intent)
    assert (status, [c["code"] for c in refused["cause_codes"]]) == (409, ["confirmation_stale"])
    assert phone.row(name)[1] == "off"


def test_without_a_valid_authorization_or_key_it_cannot_be_turned_on(server, repo, apple):  # noqa: F811
    phone, name = Phone(server, apple=apple), repo.environment_name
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


def test_a_device_without_a_step_up_key_may_only_turn_it_off(server, repo, apple):  # noqa: F811
    phone, name = Phone(server, with_key=False), repo.environment_name
    status, refused = phone.intent(name)
    assert (status, refused["error"]) == (403, "biometric_required")
    assert (phone.session["step_up_key"], phone.session["step_up_attested"]) == (False, False)
    assert phone.post(livetrading.OFF_ROUTE, environment=name)[0] == 200


def test_a_key_apple_did_not_confirm_may_only_turn_it_off(server, repo, monkeypatch, apple, capsys):  # noqa: F811
    name = repo.environment_name
    stranger = FakeApple(server.clock())
    phone = Phone(server, apple=stranger)
    assert (phone.session["step_up_key"], phone.session["step_up_attested"]) == (True, False)
    assert "proof of a step-up key refused: its certificates are not Apple's" in (
        capsys.readouterr().err)
    status, refused = phone.intent(name)
    assert (status, refused["cause_codes"][0]["code"]) == (403, "step_up_unattested")
    assert phone.post(livetrading.OFF_ROUTE, environment=name)[0] == 200


def test_with_the_check_off_a_key_without_apples_word_turns_live_on(server, repo):  # noqa: F811
    settings = server.settings
    server.settings = replace(settings, step_up=replace(settings.step_up, attested_only=False))
    phone, name = Phone(server), repo.environment_name
    assert phone.session["step_up_attested"] is False
    status, broker = phone.turn_on(name)
    assert status == 200 and _row(broker, name) == (True, "on", True, False)


def test_apples_word_belongs_to_the_sign_in_and_survives_a_refresh(server, apple):
    phone = Phone(server, apple=apple)
    assert phone.session["step_up_attested"] is True
    response, payload = remote(server, "POST", "/session/refresh",
                               body={"refresh_token": phone.session["refresh_token"]})
    assert response.status == 200 and doc(payload)["step_up_attested"] is True


def test_a_security_change_of_the_account_ends_live(one_issuer, repo, monkeypatch):  # noqa: F811
    made = FakeApple(one_issuer.clock())
    monkeypatch.setattr(attest, "APPLE_ROOT", made.root)
    phone, name = Phone(one_issuer, apple=made), repo.environment_name
    phone.turn_on(name)
    version = one_issuer.live_trading._store.switch(name).security_version
    revoke.apply(one_issuer, "1", version + 1)
    assert one_issuer.live_trading._store.switch(name).state is State.WINDING_DOWN


def test_a_revoke_of_the_sites_issuer_leaves_live_of_the_apps_alone(server, repo, apple):  # noqa: F811
    """The site signs in through another issuer than the apps (as shipped): its versions are
    not the apps', so a revoke neither winds Live down nor refuses the app's next intent."""
    assert server.settings.web is not None
    assert server.settings.web.signin.issuer != server.settings.signin_rules.issuer
    phone, name = Phone(server, apple=apple), repo.environment_name
    phone.turn_on(name)
    revoke.apply(server, "1", 9)
    assert server.live_trading._store.switch(name).state is not State.WINDING_DOWN
    status, refused = phone.intent(name)  # asked again: still on, not too old
    assert (status, _code(refused)) == (409, "live_already_on")


@pytest.mark.parametrize("failure", [sqlite3.OperationalError, StoreUnusable])
def test_a_revoke_that_could_not_end_live_is_tried_again(one_issuer, monkeypatch, failure):
    def locked(*_):
        raise failure("locked")
    monkeypatch.setattr(Store, "raise_floor", locked)
    with pytest.raises(revoke.CleanupPending, match="live trading not ended"):
        revoke.apply(one_issuer, "1", 9)


def test_a_wrong_body_or_an_unreadable_switch_changes_nothing(server, repo, apple, monkeypatch):  # noqa: F811
    phone, name = Phone(server, apple=apple), repo.environment_name
    for path, body in ((livetrading.INTENT_ROUTE, {}),
                       (livetrading.INTENT_ROUTE, {"environment": repo.default_environment}),
                       (livetrading.OFF_ROUTE, {"environment": name, "more": "x"}),
                       (livetrading.CONFIRM_ROUTE, {"environment": name, "intent_id": 1,
                                                    "signature": ""})):
        assert phone.post(path, **body)[0] == 400

    def locked(*_):
        raise sqlite3.OperationalError("locked")
    monkeypatch.setattr(Store, "read_switch", locked)
    status, refused = phone.intent(name)
    assert (status, refused["cause_codes"][0]["code"]) == (503, "live_switch_unreadable")


def test_a_store_that_cannot_be_opened_refuses_only_what_needs_it(server, repo, apple):  # noqa: F811
    path = repo.root / repo.run.data_dir / repo.live.store_file
    Store(path)
    path.chmod(0o640)
    phone, name = Phone(server, apple=apple), repo.environment_name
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


