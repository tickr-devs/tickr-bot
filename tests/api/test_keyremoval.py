"""The bot's half of the removal of its user (api/revokepull.py): what its fetch says about the
broker keys, and the grants it hands to the credentials worker's real socket."""

from __future__ import annotations

from dataclasses import replace

import pytest
from broker.test_keysocket import desk as desk  # noqa: F401 - fixtures used below
from broker.test_keysocket import server as worker  # noqa: F401
from broker.test_keysocket import state as state  # noqa: F401
from broker.test_keyworker import NOW

from tickr.api import keyrelay, revokepull

from .test_keyrelay import answering
from .test_keyrelay import relay as relay  # noqa: F401
from .test_revocation import provider as provider  # noqa: F401
from .test_revocation import settings as revocation_settings  # noqa: F401
from .test_revokepull import BODY, Auth
from .test_revokepull import rules as rules  # noqa: F401
from .test_session import alerts as alerts  # noqa: F401
from .test_session import serve as serve  # noqa: F401
from .test_session import settings as base_settings  # noqa: F401
from .test_websession import settings as settings  # noqa: F401

NONE = {"generation": None, "pending": None}


@pytest.fixture
def trading(settings, relay, state):  # noqa: F811
    """A bot that trades in the environment whose key the worker holds."""
    return replace(settings, web=replace(settings.web, keys=relay),
                   history=replace(settings.history, environment="paper"),
                   key_states={"paper": state._path})


@pytest.fixture
def connected(worker, desk):  # noqa: F811
    envelope = desk.seal()
    attempt = worker.worker.create(desk.create(envelope), envelope, NOW).attempt_id
    worker.worker.poll(NOW)
    [choice] = worker.worker.read(desk.grant("read"), NOW).attempt.choices
    worker.worker.select(desk.grant("select", generation=None, attempt=attempt), choice.handle,
                         NOW)
    assert worker.worker.adopted(1)


def puller(serve, settings, rules, *answers, **options):  # noqa: F811
    auth, log, told = Auth(*answers), [], []
    made = revokepull.Puller(serve(settings), rules, send=auth, log=log.append,
                             **{"alert": told.append, **options})
    return made, auth, log, told


REMOVING = revokepull.REMOVING.format(environment="paper")


def stuck(outcome):
    return revokepull.STUCK.format(environment="paper", outcome=outcome)


def removal(grant):
    return {"events": [], "removals": [{"environment": "paper", "grant": grant}]}


def test_the_key_is_removed_by_the_grant_and_its_end_is_reported(
        trading, serve, rules, worker, desk, connected):  # noqa: F811
    grant = desk.grant("remove", generation=1, mode="when_flat")
    made, auth, log, told = puller(serve, trading, rules, removal(grant),
                                   {"events": []}, {"events": []})
    thread = answering(worker)
    made.pull_once()
    thread.join(5)
    made.pull_once()
    worker.worker.advance_removal(lambda _change: True)
    assert worker.worker.adopted(0)
    made.pull_once()
    assert [asked["keys"]["paper"] for asked in auth.asked] == [
        {"generation": 1, "pending": None}, {"generation": 1, "pending": "remove_when_flat"}, NONE]
    assert told == [REMOVING]
    assert "api revoke fetch: removal of the broker key (paper): taken\n" in log
    assert grant not in "".join(log + told)


def test_a_removal_that_fails_is_logged_once_and_tried_with_the_next_grant(
        trading, serve, rules, worker, desk, state, connected):  # noqa: F811
    missing = replace(trading.web.keys, folder=trading.web.keys.folder / "missing")
    lost = replace(trading, web=replace(trading.web, keys=missing))
    grants = [desk.grant("remove", generation=n, mode="when_flat") for n in (1, 1, 7, 1)]
    now = [0.0]
    made, _, log, told = puller(serve, lost, rules, *map(removal, grants), clock=lambda: now[0])
    made.pull_once()
    now[0] = rules.alert_seconds - 1
    made.pull_once()
    made.api.settings = trading
    for _ in range(2):  # first refused by the worker: another generation
        thread = answering(worker)
        made.pull_once()
        thread.join(5)
    outcomes = [line.split("(paper): ")[1] for line in log if "removal" in line]
    assert outcomes == ["the broker keys service cannot be reached; nothing was sent\n",
                        "the active key changed since the owner looked\n", "taken\n"]
    assert told == [REMOVING] and state.read().pending == "remove_when_flat"


def test_with_the_keys_switched_off_nothing_is_sent_and_that_is_alerted(
        trading, serve, rules, desk, connected):  # noqa: F811
    off = replace(trading, web=replace(trading.web, keys=None))
    now, tries = [0.0], []

    def alert(text):
        tries.append(text)
        if len(tries) == 1:
            raise OSError

    due = removal(desk.grant("remove"))
    made, _, log, _ = puller(serve, off, rules, due, due, due, due, {"events": []}, due, due,
                             clock=lambda: now[0], alert=alert)
    wait = rules.alert_seconds
    for at, tried in ((0, 0), (wait, 1), (wait + 1, 2), (wait + 2, 2),  # failed once, told once
                      (wait + 3, 2), (wait + 4, 2), (2 * wait + 4, 3)):  # over, then again
        now[0] = at
        made.pull_once()
        assert len(tries) == tried
    assert set(tries) == {stuck("broker keys from the site are off")}
    assert len([line for line in log if "broker keys from the site are off" in line]) == 1


def test_a_worker_that_stays_away_is_alerted_until_it_takes_the_removal(
        trading, serve, rules, worker, desk, connected):  # noqa: F811
    missing = replace(trading.web.keys, folder=trading.web.keys.folder / "missing")
    lost = replace(trading, web=replace(trading.web, keys=missing))
    now = [0.0]
    due = removal(desk.grant("remove", generation=1, mode="when_flat"))
    made, _, _, told = puller(serve, lost, rules, due, due, due, clock=lambda: now[0])
    made.pull_once()
    now[0] = rules.alert_seconds
    made.pull_once()
    made.api.settings = trading
    thread = answering(worker)
    made.pull_once()
    thread.join(5)
    assert told == [stuck(keyrelay.NOT_SENT), REMOVING]


@pytest.mark.parametrize("gone", [False, True])
def test_a_lost_answer_is_told_from_the_key_state(
        trading, serve, rules, worker, desk, connected, monkeypatch, gone):  # noqa: F811
    real = keyrelay.relay

    def loses(*asked):
        real(*asked)
        raise keyrelay.RelayFailed(keyrelay.NO_ANSWER, sent=True)

    monkeypatch.setattr(keyrelay, "relay", loses)
    made, _, log, told = puller(
        serve, trading, rules, removal(desk.grant("remove", generation=1, mode="when_flat")),
        {"events": []}, {"events": []})
    thread = answering(worker)
    made.pull_once()
    thread.join(5)
    assert not told
    if gone:
        worker.worker.advance_removal(lambda _change: True)
        assert worker.worker.adopted(0)
    made.pull_once()
    made.pull_once()
    assert told == [REMOVING]
    assert log[-1] == "api revoke fetch: removal of the broker key (paper): taken\n"


def test_a_removal_begun_by_a_late_grant_is_told_though_the_next_was_refused(
        trading, serve, rules, worker, desk, connected, monkeypatch):  # noqa: F811
    first, second = (desk.grant("remove", generation=1, mode="when_flat") for _ in range(2))
    real = keyrelay.relay

    def late(settings, body):
        if body["grant"] == first:  # held up: nothing has come of it yet
            raise keyrelay.RelayFailed(keyrelay.NO_ANSWER, sent=True)
        worker.worker.remove(first, NOW)
        return real(settings, body)

    monkeypatch.setattr(keyrelay, "relay", late)
    made, auth, log, told = puller(serve, trading, rules, removal(first), removal(second),
                                   {"events": []}, {"events": []})
    made.pull_once()
    thread = answering(worker)
    made.pull_once()
    thread.join(5)
    assert auth.asked[1]["keys"]["paper"]["pending"] is None and not told
    assert "another key change is under way (remove_when_flat)" in log[-1]
    made.pull_once()
    made.pull_once()
    assert told == [REMOVING]
    assert log[-1] == "api revoke fetch: removal of the broker key (paper): taken\n"


def test_a_removal_called_off_is_not_told_when_the_key_is_removed_later(
        trading, serve, rules, worker, desk, connected, monkeypatch):  # noqa: F811
    def loses(*_asked):
        raise keyrelay.RelayFailed(keyrelay.NO_ANSWER, sent=True)

    monkeypatch.setattr(keyrelay, "relay", loses)
    made, auth, _, told = puller(serve, trading, rules, removal(desk.grant("remove")),
                                 {"events": []}, {"events": []})
    made.pull_once()
    made.pull_once()
    worker.worker.remove(desk.grant("remove", generation=1, mode="when_flat"), NOW)  # the page's
    made.pull_once()
    assert auth.asked[2]["keys"]["paper"]["pending"] == "remove_when_flat"
    assert not told


def test_an_alert_that_fails_is_raised_again(
        trading, serve, rules, worker, desk, connected):  # noqa: F811
    tries = []

    def alert(text):
        tries.append(text)
        if len(tries) == 1:
            raise OSError

    made, _, _, _ = puller(
        serve, trading, rules, removal(desk.grant("remove", generation=1, mode="when_flat")),
        revokepull.FetchError("HTTP 502"), {"events": []}, alert=alert)
    thread = answering(worker)
    made.pull_once()
    thread.join(5)
    made.pull_once()
    made.pull_once()
    assert tries == [REMOVING, REMOVING]


@pytest.mark.parametrize("bad", [
    None, "x", {}, ["x"], [{}], [{"environment": "paper"}], [{"environment": "paper", "grant": 1}],
    [{"environment": ["paper"], "grant": "x"}], [{"environment": "other", "grant": "x"}]])
def test_removals_out_of_shape_hold_back_nothing(
        trading, serve, provider, rules, worker, desk, connected, bad):  # noqa: F811
    good = removal(desk.grant("remove", generation=1, mode="when_flat"))["removals"]
    both = [*bad, *good] if isinstance(bad, list) else bad
    made, auth, log, told = puller(serve, trading, rules, {"events": [BODY], "removals": bad},
                                   {"events": [], "removals": both}, {"events": []})
    assert made.pull_once() is True
    thread = answering(worker) if isinstance(bad, list) else None
    made.pull_once()
    if thread is not None:
        thread.join(5)
    made.pull_once()
    assert auth.asked[1]["delivered"] == [BODY["event_id"]]
    assert told == ([REMOVING] if isinstance(bad, list) else [])
    assert [line for line in log if "removals" in line] == [
        "api revoke fetch: removals out of shape\n", "api revoke fetch: removals in shape again\n"]


def test_the_keys_are_named_only_when_all_of_them_are_known(trading, tmp_path):
    assert revokepull.held_keys(trading) == {"paper": NONE}
    for unknown in ({"key_states": {}},  # the key is not entered on the site
                    {"history": replace(trading.history, environment="other")},
                    {"key_states": {**trading.key_states, "other": tmp_path / "missing.json"}}):
        assert revokepull.held_keys(replace(trading, **unknown)) is None


def test_a_bot_with_another_kind_of_key_says_nothing_of_it(settings, serve, rules):  # noqa: F811
    made, auth, _, _ = puller(serve, settings, rules, {"events": []})
    made.pull_once()
    assert auth.asked == [{"delivered": [], "newest": True}]
