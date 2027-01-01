"""POST /broker/key on the live socket of the site's page (api/keyrelay.py): a whole key change
through the API and the credentials worker's real socket, and what the relay does when either
end is wrong."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from baseline import env_keys
from broker.test_keysocket import desk as desk  # noqa: F401 - fixtures used below
from broker.test_keysocket import server as worker  # noqa: F401
from broker.test_keysocket import state as state  # noqa: F401
from broker.test_keyworker import NOW, PAIR

from tickr import config
from tickr.api import authsocket, brokergrant, contract, keyrelay, signin, websession
from tickr.api.contract import BrokerKeyCause as Cause
from tickr.api.server import Handler, _web
from tickr.broker import enrollment, keyentry, keystate, keyworker
from tickr.config import ConfigError

from .schema_check import errors
from .test_live import ask, open_live, reply, send
from .test_revocation import ACCOUNT, sign_in
from .test_revocation import provider as provider  # noqa: F401
from .test_revocation import settings as revocation_settings  # noqa: F401
from .test_server import ROOT, schema
from .test_session import alerts as alerts  # noqa: F401
from .test_session import serve as serve  # noqa: F401
from .test_session import settings as base_settings  # noqa: F401
from .test_signin import RULES
from .test_websession import grant, opened, page, web
from .test_websession import settings as settings  # noqa: F401


@pytest.fixture
def relay(worker):  # noqa: F811
    worker.path.rename(worker.path.with_name("paper.sock"))
    folder = worker.path.parent
    yield keyrelay.RelaySettings(folder, frozenset({"paper"}),
                                 authsocket.Source(folder, os.getuid(), 5, 8192), 8192)


def answering(worker, times=1):  # noqa: F811
    """The worker answers the next `times` requests on a thread of its own."""
    def run():
        for _ in range(times):
            worker.answer_one()
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_a_key_is_entered_chosen_and_removed_from_the_page(
        settings, serve, provider, relay, worker, desk, alerts, capsys):  # noqa: F811
    server = serve(replace(settings, web=replace(
        settings.web, keys=relay, read_routes=frozenset({"/broker"}))))
    cookie, _, _ = opened(server, provider)
    with page(server, cookie) as ws:
        def step(action, token, **fields):
            thread = answering(worker)
            got = ask(ws, f"k-{action}", "POST", keyrelay.ROUTE, body={
                "environment": "paper", "action": action, "grant": token, **fields})
            thread.join(5)
            assert got["status"] == 200, got
            assert errors(schema("broker-key-answer-v1"), got["body"]) == []
            return contract.from_jsonable(contract.BrokerKeyAnswerV1, got["body"])

        contract.write_broker(server.settings.broker_path, contract.BrokerV1(()))
        assert ask(ws, "b", "GET", "/broker")["body"]["owner"] == ACCOUNT
        envelope = desk.seal()
        attempt = step("create", desk.create(envelope), envelope=envelope).attempt
        assert (attempt.state, attempt.key_last4) == ("pending", "8K2Q")
        worker.worker.poll(NOW)
        attempt = step("read", desk.grant("read")).attempt
        assert (attempt.state, attempt.choices[0].label) == ("valid", "Margin · •••• 4821")
        select = desk.grant("select", generation=None, attempt=attempt.attempt_id)
        assert step("select", select, handle=attempt.choices[0].handle).generation == 1
        assert step("read", desk.grant("read")).pending == "replace"
        again = step("select", select, handle=attempt.choices[0].handle)
        assert again.refused.code is Cause.CONFIRM_AGAIN
        remove = desk.grant("remove", generation=1, mode="now")
        assert step("remove", remove).refused.code is Cause.CHANGE_UNDER_WAY
        assert worker.worker.adopted(1)
        assert step("remove", desk.grant("remove", generation=1, mode="now")).refused is None
    told = [text for _, text in alerts.shown if "broker key" in text]
    assert [t.split(" by ")[0] for t in told] == [
        "broker key create (paper)", "broker key select (paper)", "broker key remove (paper)"]
    logged = capsys.readouterr()
    for secret in (*PAIR.values(), envelope, select):
        assert secret not in logged.out + logged.err + json.dumps(alerts.shown)


def test_the_page_gets_other_answers_while_the_worker_is_asked(
        settings, serve, provider, relay, worker, desk):  # noqa: F811
    server = serve(replace(settings, web=replace(settings.web, keys=relay)))
    cookie, _, _ = opened(server, provider)
    with page(server, cookie) as ws:
        send(ws, type="request", id="key", method="POST", path=keyrelay.ROUTE, key=None,
             body={"environment": "paper", "action": "read", "grant": desk.grant("read")})
        assert ask(ws, "active", "POST", websession.ACTIVE_ROUTE, body={})["status"] == 204
        send(ws, type="request", id="again", method="POST", path=keyrelay.ROUTE, key=None,
             body={"environment": "paper", "action": "read", "grant": desk.grant("read")})
        for n in range(settings.live.read_workers):  # both relays wait; every read still answers
            assert ask(ws, f"get-{n}", "GET", "/status")["status"] in (200, 503)
        answering(worker, times=2)
        assert [reply(ws, name)["status"] for name in ("key", "again")] == [200, 200]


@pytest.mark.parametrize("action", ["select", "read"])
def test_a_change_whose_answer_is_lost_raises_the_alert_too(
        settings, serve, provider, relay, alerts, action):  # noqa: F811
    slow = replace(relay, peer=replace(relay.peer, timeout_seconds=0.2))
    server = serve(replace(settings, web=replace(settings.web, keys=slow)))
    cookie, _, _ = opened(server, provider)
    body = {"environment": "paper", "action": action, "grant": "g",
            **({"handle": "h"} if action == "select" else {})}
    with page(server, cookie) as ws:
        assert ask(ws, "k1", "POST", keyrelay.ROUTE, body=body)["status"] == 503
        missing = replace(slow, folder=relay.folder / "missing")
        server.settings = replace(server.settings, web=replace(settings.web, keys=missing))
        assert ask(ws, "k2", "POST", keyrelay.ROUTE, body=body)["status"] == 503  # nothing sent
    told = [text for _, text in alerts.shown if "broker key" in text]
    assert len(told) == (action == "select")
    assert all("select (paper), which got no answer and may have been" in t for t in told)


def test_a_fault_in_the_relay_is_answered(settings, serve, provider, relay,
                                          monkeypatch):  # noqa: F811
    server = serve(replace(settings, web=replace(settings.web, keys=relay)))
    cookie, _, _ = opened(server, provider)
    as_built = Handler._live_call

    def call(self, method, target, key, body):  # past the route's own handling of a fault
        if target == keyrelay.ROUTE:
            raise RuntimeError("a fault")
        return as_built(self, method, target, key, body)

    monkeypatch.setattr(Handler, "_live_call", call)
    with page(server, cookie) as ws:
        for name in ("k1", "k2"):  # the thread outlives the first
            got = ask(ws, name, "POST", keyrelay.ROUTE, body={"environment": "paper"})
            assert (got["status"], got["body"]["error"]) == (500, "internal")


def test_only_the_page_reaches_it_and_only_while_it_is_on(settings, serve, provider,
                                                          relay):  # noqa: F811
    body = {"environment": "paper", "action": "read", "grant": "g"}
    server = serve(settings)
    cookie, _, _ = opened(server, provider)
    with page(server, cookie) as ws:
        assert ask(ws, "k1", "POST", keyrelay.ROUTE, body=body)["status"] == 404
    server = serve(replace(settings, web=replace(settings.web, keys=relay)))
    cookie, _, _ = opened(server, provider)
    assert web(server, "POST", keyrelay.ROUTE, cookie, body=body)[0].status == 403
    token = json.loads(sign_in(server, grant(provider, sv=0), "Dana iPhone")[1])["access_token"]
    with open_live(server, token) as ws:
        assert ask(ws, "k1", "POST", keyrelay.ROUTE, body=body)["status"] == 404


@pytest.mark.parametrize("change", [
    {"environment": "elsewhere"}, {"environment": "../paper"}, {"environment": ["paper"]},
    {"environment": None}, {"action": "sell"}, {"action": 1}, {"grant": 1}, {"handle": "h"},
    {"action": "create"}, {"format": "x"}, {"mode": 1}])
def test_another_shape_is_refused_before_anything_is_sent(relay, change):
    with pytest.raises(keyrelay.BadKeyRequest):
        keyrelay.relay(relay, {"environment": "paper", "action": "read", "grant": "g", **change})


def test_a_silent_missing_or_foreign_worker(relay, worker):  # noqa: F811
    body = {"environment": "paper", "action": "read", "grant": "g"}
    foreign = replace(relay, peer=replace(relay.peer, uid=os.getuid() + 1))
    with pytest.raises(keyrelay.RelayFailed, match="nothing was sent"):
        keyrelay.relay(foreign, body)
    slow = replace(relay, peer=replace(relay.peer, timeout_seconds=0.2))
    with pytest.raises(keyrelay.RelayFailed, match="read what came"):
        keyrelay.relay(slow, body)
    with pytest.raises(keyrelay.RelayFailed, match="nothing was sent"):
        keyrelay.relay(replace(relay, folder=relay.folder / "missing"), body)


@pytest.mark.parametrize("answer", [
    "", "[]", "{}", '{"format": "x"}', '{"format": "F", "refused": 1}',
    '{"format": "F", "generation": "1"}', '{"format": "F", "pending": "later"}',
    '{"format": "F", "attempt": {"id": "a"}}'])
def test_an_answer_in_no_known_shape_is_no_answer(relay, monkeypatch, answer):
    monkeypatch.setattr(authsocket, "exchange", lambda *_: answer.replace(
        '"F"', json.dumps(keyrelay.ANSWER_FORMAT)))
    with pytest.raises(keyrelay.RelayFailed, match="read what came"):
        keyrelay.relay(relay, {"environment": "paper", "action": "read", "grant": "g"})


def _sources(*modules):
    return " ".join(Path(m.__file__).read_text("utf-8") for m in modules)


def test_the_causes_with_a_code_are_the_workers_own():
    written = _sources(enrollment, keyentry, keystate, keyworker, brokergrant, signin)
    written = written.replace("; sign in again", "; ask again")  # as brokergrant words it
    webull = (Path(enrollment.__file__).parent / "webull" / "keycheck.py").read_text("utf-8")
    for text in (*keyrelay._CAUSES, keyrelay._UNDER_WAY, keyrelay._OTHER_STEP):
        assert text in written + webull, text
    assert keyrelay._cause("the key could not be stored; the active key is unchanged").code \
        is Cause.OTHER
    assert keyrelay._cause("the grant is not for select").code is Cause.CONFIRM_AGAIN


def test_a_grant_no_new_passkey_check_cures_does_not_ask_for_one():
    for text in ("the grant is issued in the future; check the bot's clock",
                 "the grant lives longer than the issuer's grants do",
                 "the grant is for an environment this bot does not have",
                 "the grant is from another issuer"):
        assert text in _sources(brokergrant, signin)
        assert keyrelay._cause(text).code is Cause.OTHER


def test_the_states_are_the_workers_own():
    assert {s.value for s in enrollment.AttemptState} == set(contract.BrokerKeyAttemptState)


def test_as_shipped_the_page_reaches_the_worker_of_the_switched_over_environment_only():
    cfg = config.load(ROOT / "config" / "bot.toml")
    assert cfg.api.web_broker_keys_enabled and cfg.broker_keys.grant_key_file
    assert _web(cfg, RULES).keys.environments == {"sandbox"}


def test_it_is_off_with_keys_in_the_env_file_and_needs_an_environment_with_entered_keys(tmp_path):
    cfg = env_keys(config.load(ROOT / "config" / "bot.toml", root=tmp_path))
    cfg = replace(cfg, api=replace(cfg.api, web_session_enabled=True))
    assert _web(cfg, RULES).keys is None
    on = replace(cfg, api=replace(cfg.api, web_broker_keys_enabled=True))
    with pytest.raises(ConfigError, match="credential_state_file"):
        _web(on, RULES)
    name = cfg.environment_name
    env = replace(cfg.environment, credential_state_file="/srv/tickr-keys/state/x.json")
    keys = _web(replace(on, environments={**cfg.environments, name: env}), RULES).keys
    assert keys.environments == {name} and keys.folder == Path(cfg.broker_keys.socket_dir)
