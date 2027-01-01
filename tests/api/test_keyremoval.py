"""The bot's half of the removal of its user (api/revokepull.py): what its fetch says about the
broker keys, and the grants it hands to the credentials worker's real socket."""

from __future__ import annotations

from dataclasses import replace

import pytest
from broker.test_keysocket import desk as desk  # noqa: F401 - fixtures used below
from broker.test_keysocket import server as worker  # noqa: F401
from broker.test_keysocket import state as state  # noqa: F401
from broker.test_keyworker import NOW

from tickr.api import revokepull

from .test_keyrelay import answering
from .test_keyrelay import relay as relay  # noqa: F401
from .test_revocation import provider as provider  # noqa: F401
from .test_revocation import settings as revocation_settings  # noqa: F401
from .test_revokepull import Auth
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


def puller(serve, settings, rules, *answers):  # noqa: F811
    auth, log, told = Auth(*answers), [], []
    made = revokepull.Puller(serve(settings), rules, send=auth, log=log.append, alert=told.append)
    return made, auth, log, told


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
    assert told == [revokepull.REMOVING.format(environment="paper")]
    assert "api revoke fetch: removal of the broker key (paper): taken\n" in log
    assert grant not in "".join(log + told)


def test_a_removal_that_fails_is_logged_once_and_tried_with_the_next_grant(
        trading, serve, rules, worker, desk, state, connected):  # noqa: F811
    missing = replace(trading.web.keys, folder=trading.web.keys.folder / "missing")
    lost = replace(trading, web=replace(trading.web, keys=missing))
    grants = [desk.grant("remove", generation=n, mode="when_flat") for n in (1, 1, 7, 1)]
    made, _, log, told = puller(serve, lost, rules, *map(removal, grants))
    made.pull_once()
    made.pull_once()
    made.api.settings = trading
    for _ in range(2):  # first refused by the worker: another generation
        thread = answering(worker)
        made.pull_once()
        thread.join(5)
    outcomes = [line.split("(paper): ")[1] for line in log if "removal" in line]
    assert outcomes == ["the broker keys service cannot be reached; nothing was sent\n",
                        "the active key changed since the owner looked\n", "taken\n"]
    assert len(told) == 1 and state.read().pending == "remove_when_flat"


def test_with_the_keys_switched_off_nothing_is_sent(trading, serve, rules, desk):  # noqa: F811
    off = replace(trading, web=replace(trading.web, keys=None))
    made, _, log, told = puller(serve, off, rules, removal(desk.grant("remove")))
    made.pull_once()
    assert any("broker keys from the site are off" in line for line in log) and not told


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
