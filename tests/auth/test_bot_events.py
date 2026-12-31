"""A bot on another server fetches its own revoke events (POST /auth/v1/bot/events), and the
sender posts only those of the bot on this server."""

from __future__ import annotations

import http.client
import json
import threading
from dataclasses import replace
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer

import pytest
from authenticator import OWNER
from test_bots import FIRST, SECOND, TOKEN, _with

from tickr.auth import grant, revoker, server
from tickr.auth.store import Account

SECOND_USER, NO_BOT = "2", "3"


@pytest.fixture
def two(cfg, setup, rsa_key):
    """(store, ask): the owner at the first bot, account 2 at the second, account 3 at none."""
    store, _ = setup
    rules = _with(cfg, first=(FIRST, (OWNER,)), second=(SECOND, (SECOND_USER,)))
    with store.ceremony() as work:
        for account in (SECOND_USER, NO_BOT):
            work.add_account(Account(account, f"{account}@example.invalid", "member", True),
                             datetime.now(UTC))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(server.Service.build(
        rules, store, grant.signer(rsa_key, rules.grant))))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def ask(delivered=(), newest=False, token=TOKEN, scheme="Bearer ", **more):
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
        headers = {"Host": "api.tickr.bot", "Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"{scheme}{token}"
        body = {"delivered": list(delivered), "newest": newest, **more}
        conn.request("POST", "/auth/v1/bot/events", json.dumps(body).encode(), headers)
        response = conn.getresponse()
        status, answer = response.status, json.loads(response.read())
        conn.close()
        return (status, answer["events"]) if status == 200 else (status, answer["error"])

    yield rules, store, ask
    httpd.shutdown()
    httpd.server_close()


def _change(store, *accounts):
    with store.ceremony() as work:
        for account in accounts:
            work.advance(account, "sign_out_everywhere", datetime.now(UTC))


def _pending(store, account):
    return store.read().revoke_pending(account)


def test_a_bot_gets_its_own_events_until_it_names_them(two):
    _, store, ask = two
    _change(store, OWNER, SECOND_USER)
    status, events = ask()
    assert status == 200
    (mine,) = [e for e in store.read().undelivered() if e.account == SECOND_USER]
    assert events == [json.loads(revoker.body(mine))]  # exactly what the sender would post
    assert ask() == (200, events)  # not applied yet: again
    assert _pending(store, SECOND_USER)
    assert ask(delivered=[mine.event_id]) == (200, [])
    assert not _pending(store, SECOND_USER)
    assert ask(newest=True) == (200, events)  # a bot that starts gets the newest again


def test_a_bot_can_not_acknowledge_another_bots_event(two):
    _, store, ask = two
    _change(store, OWNER)
    (theirs,) = store.read().undelivered()
    assert ask(delivered=[theirs.event_id], newest=True) == (200, [])
    assert _pending(store, OWNER)


@pytest.mark.parametrize("token", [None, "", "another", TOKEN + "x"])
def test_only_a_bots_token_opens_the_route(two, token):
    _, store, ask = two
    _change(store, SECOND_USER)
    assert ask(token=token) == (401, "unauthorized")


@pytest.mark.parametrize("scheme", ["", "bearer ", "Basic "])
def test_the_token_counts_only_as_a_bearer_token(two, scheme):
    _, _, ask = two
    assert ask(scheme=scheme) == (401, "unauthorized")


@pytest.mark.parametrize("change", [
    {"delivered": [1]}, {"newest": 1}, {"extra": True}])
def test_a_body_of_another_shape_is_refused(two, change):
    _, _, ask = two
    assert ask(**change) == (400, "bad_request")


def test_an_answer_carries_at_most_the_configured_events(two, rsa_key):
    rules, store, ask = two
    most = rules.revoke.events_per_answer
    _change(store, *[SECOND_USER] * (most + 1))
    status, events = ask()
    assert status == 200 and len(events) == most
    status, rest = ask(delivered=[e["event_id"] for e in events])
    assert status == 200 and [e["security_version"] for e in rest] == [most + 1]


def test_the_sender_posts_only_the_events_of_the_bot_here(two):
    rules, store, _ = two
    _change(store, OWNER, SECOND_USER, NO_BOT)
    posted = []

    def send(_rules, _token, event):
        posted.append(event.account)
        return revoker.DELIVERED

    sender = revoker.Revoker(rules.revoke, store, "token", rules.posted_accounts,
                             rules.bot_accounts, send)
    assert sender.deliver_once()
    assert set(posted) == {OWNER}
    assert not _pending(store, OWNER) and _pending(store, SECOND_USER)
    assert not _pending(store, NO_BOT)  # no bot, so no sign-in to end


def test_the_route_is_closed_while_revokes_are_off(cfg, setup, rsa_key):
    store, _ = setup
    handler = server.handler(server.Service.build(
        replace(cfg, revoke=replace(cfg.revoke, enabled=False)), store,
        grant.signer(rsa_key, cfg.grant)))
    assert handler._routes(handler.__new__(handler))["/bot/events"][0] is False  # noqa: SLF001
