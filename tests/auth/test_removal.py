"""Removing a member whose bot is on another server (tickr.auth.removal): the bot is emptied
first, the account closed last."""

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
from test_factors import factors as factors  # noqa: F401 - the fixture
from test_invite import _owner_proof
from test_live_proof import BINDING, _call, _parts
from test_members import EMAIL, MEMBER, _member

from tickr.api import brokergrant, signin
from tickr.auth import grant, removal, server

ENV = "sandbox"
NONE = {"generation": None, "pending": None}
HELD = {"generation": 3, "pending": None}
LEAVING = {"generation": 3, "pending": "remove_when_flat"}


class Site:
    def __init__(self, rules, store, owner, member, port):
        self.rules, self.store, self.owner, self.member, self.port = \
            rules, store, owner, member, port

    def remove(self):
        return _call(self.port, "/member/remove", {
            "proof": _owner_proof(self.port, self.owner, "member-remove"), "email": EMAIL})

    def removal(self, watch):
        return _call(self.port, "/member/removal", {"watch": watch})

    def fetch(self, **keys):
        """The bot's fetch with its report of the keys; the answer."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/auth/v1/bot/events", json.dumps(
            {"delivered": [], "newest": False, **keys}).encode(), {
                "Host": "api.tickr.bot", "Content-Type": "application/json",
                "Authorization": f"Bearer {TOKEN}"})
        response = conn.getresponse()
        answer = response.status, json.loads(response.read())
        conn.close()
        return answer

    def report(self, **row):
        status, answer = self.fetch(keys={ENV: row})
        assert status == 200
        return answer["removals"]

    def again(self):
        return _call(self.port, "/invite/again", {
            "proof": _owner_proof(self.port, self.owner, "member-invite-again"), "email": EMAIL})

    def signed(self):
        """The journal's lines of signed removal grants."""
        return [line[1:] for line in self.store.read().journal_lines()
                if line[1] == "broker_removal_signed"]

    def active(self):
        return self.store.read().account(MEMBER).active


@pytest.fixture
def serve(factors, cfg, rsa_key):  # noqa: F811
    f, store, owner = factors
    member = _member(store)
    started = []

    def start(**changes):
        rules = _with(cfg, first=(FIRST, (OWNER,)), second=(SECOND, (MEMBER, "9")))
        rules = replace(rules, live=replace(rules.live, enabled=True),
                        broker=replace(rules.broker, enabled=True),
                        invite=replace(rules.invite, enabled=True))
        rules = replace(rules, **changes)
        f.cfg = rules
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(server.Service.build(
            rules, store, grant.signer(rsa_key, rules.grant), f)))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        started.append(httpd)
        return Site(rules, store, owner, member, httpd.server_address[1])

    yield start
    for httpd in started:
        httpd.shutdown()
        httpd.server_close()


def test_the_account_is_closed_only_once_its_bot_holds_no_key(serve):
    site = serve()
    status, begun = site.remove()
    watch = begun.pop("watch")
    assert (status, begun) == (200, {"status": "closing", "state": "waiting",
                                     "buys_stopped_at": None})
    stopped = []
    for row, state in (({"generation": None, "pending": "replace"}, "waiting"),
                       (HELD, "waiting"), (LEAVING, "closing_positions"),
                       ({"generation": None, "pending": "remove_when_flat"}, "deleting_key")):
        site.report(**row)
        status, told = site.removal(watch)
        assert status == 200 and (told["status"], told["state"]) == ("closing", state)
        stopped.append(told["buys_stopped_at"])
        assert site.active()
    assert stopped[:2] == [None, None] and stopped[2] == stopped[3] is not None
    status, answer = site.fetch(keys={ENV: NONE})
    assert [e["cause"] for e in answer["events"]] == ["member_removed"]  # in the same answer
    assert not site.active()
    for status, closed in (site.removal(watch), site.remove()):
        assert status == 200 and set(closed) == {"status", "receipt"} and closed["status"] == "ok"
        claims = _parts(closed["receipt"])[1]
        assert (claims["change"], claims["sub"], claims["email"], claims["by"]) == (
            "remove", MEMBER, EMAIL, "owner@example.invalid")


def test_the_grant_removes_the_reported_key_once_flat_at_that_bot_only(serve, rsa_key):
    site = serve()
    assert site.report(**HELD) == []  # nobody is being removed
    site.remove()
    (told,) = site.report(**HELD)
    assert told["environment"] == ENV
    assert len(site.report(**HELD)) == 1  # again until the bot has taken it
    assert site.signed() == [("broker_removal_signed", MEMBER, f"{ENV} 3")]  # journaled once
    key = signin.load_key(grant.public_pem(grant.signer(rsa_key, site.rules.grant)).decode())
    rules = brokergrant.Rules(
        issuer=site.rules.grant.issuer, audience=f"{SECOND}/broker", owners=frozenset({MEMBER}),
        environments=frozenset({ENV}), clock_skew_seconds=5,
        max_lifetime_seconds=site.rules.broker.grant_lifetime_seconds,
        max_read_lifetime_seconds=site.rules.broker.read_lifetime_seconds)
    signed = brokergrant.check(told["grant"], key, rules, brokergrant.Action.REMOVE,
                               datetime.now(UTC))
    assert (signed.owner, signed.generation, signed.mode) == \
        (MEMBER, HELD["generation"], brokergrant.RemoveMode.WHEN_FLAT)
    with pytest.raises(brokergrant.BrokerGrantRefused, match="another audience"):
        brokergrant.check(told["grant"], key, replace(rules, audience=f"{FIRST}/broker"),
                          brokergrant.Action.REMOVE, datetime.now(UTC))
    assert site.report(**LEAVING) == []  # taken: not asked again
    assert site.report(generation=3, pending="replace") == []  # the worker would refuse it


def test_every_key_must_be_gone(serve):
    site = serve()
    watch = site.remove()[1]["watch"]
    _, answer = site.fetch(keys={"production": LEAVING, ENV: NONE})
    assert answer["removals"] == [] and site.active()
    assert site.removal(watch)[1]["state"] == "closing_positions"
    _, answer = site.fetch(keys={"production": LEAVING, ENV: HELD})
    assert [r["environment"] for r in answer["removals"]] == [ENV]
    assert site.removal(watch)[1]["state"] == "waiting"


def test_no_report_of_the_keys_closes_nothing(serve):
    site = serve()
    watch = site.remove()[1]["watch"]
    for more in ({}, {"keys": {}}):  # unreadable here, or kept where the site cannot remove it
        assert site.fetch(**more)[1]["removals"] == []
        assert site.active() and site.removal(watch)[1]["state"] == "waiting"


@pytest.mark.parametrize("keys", [
    None, [], {"Sandbox": NONE}, {ENV: None}, {ENV: {"generation": 1}},
    {ENV: {"generation": 0, "pending": None}}, {ENV: {"generation": None, "pending": "a b"}}])
def test_a_report_out_of_shape_is_refused(serve, keys):
    site = serve()
    site.remove()
    assert site.fetch(keys=keys) == (400, {"error": "bad_request"})
    assert site.active()


def test_a_key_connected_at_the_last_moment_is_removed_after_the_end(serve):
    site = serve()
    site.remove()
    site.report(**NONE)
    assert not site.active()
    (told,) = site.report(**HELD)
    assert told["environment"] == ENV


def test_while_closing_the_member_signs_in_but_confirms_nothing(serve):
    site = serve()

    def signs(path, **challenge):
        _, body = _call(site.port, "/passkey/challenge",
                        {"client": "tickr-web", **challenge})
        return _call(site.port, path, {"credential": site.member.assertion(body["challenge"])})

    asked = {"/live/proof": {"purpose": "live-on", "binding": BINDING},
             "/broker/grant": {"purpose": "broker-key", "request": {
                 "action": "create", "environment": ENV, "generation": None,
                 "envelope": "e" * 43}}}
    for path, challenge in asked.items():
        assert signs(path, **challenge)[0] == 200
    site.remove()
    for path, challenge in asked.items():
        assert signs(path, **challenge) == (409, {"error": removal.UNDER_WAY})
    with site.store.ceremony() as work:  # its other factors, or a site sign-in goes on to the setup
        work.set_password(MEMBER, "hash", datetime.now(UTC))
        work.set_totp(MEMBER, b"sealed", 0, datetime.now(UTC))
    status, answer = signs("/passkey/sign-in")
    assert status == 200 and answer["bot"] == SECOND


def test_asked_again_it_goes_on_with_a_new_token(serve):
    site = serve()
    first = site.remove()[1]["watch"]
    site.report(**LEAVING)
    status, again = site.remove()
    assert (status, again["state"]) == (200, "closing_positions")
    assert site.removal(first) == (401, {"error": "removal_refused"})
    assert site.removal(again["watch"])[0] == 200


def test_a_member_being_removed_is_not_invited_again_until_it_is_over(serve):
    site = serve()
    watch = site.remove()[1]["watch"]
    assert site.again() == (409, {"error": removal.UNDER_WAY})
    site.report(**NONE)
    assert site.again()[0] == 200 and site.active()
    assert site.report(**HELD) == []  # the new start keeps its key
    assert site.removal(watch)[0] == 401


def test_a_bot_taken_out_of_the_config_ends_the_removal(serve):
    watch = serve().remove()[1]["watch"]
    site = serve()
    alone = serve(bots={"first": site.rules.bots["first"]})
    status, gone = alone.remove()
    assert status == 200 and gone["status"] == "ok" and not alone.active()
    assert alone.removal(watch)[1]["status"] == "ok"


def test_an_account_that_only_signs_in_to_anothers_bot_is_closed_at_once(serve):
    site = serve()
    second = replace(site.rules.bots["second"], owner="9")
    shared = serve(bots={**site.rules.bots, "second": second})
    assert shared.remove()[1]["status"] == "ok" and not shared.active()


def test_a_second_removal_journals_its_grants_again(serve):
    site = serve()
    site.remove()
    site.report(**HELD)
    alone = serve(bots={"first": site.rules.bots["first"]})  # closed with the key still there
    assert alone.remove()[1]["status"] == "ok" and alone.again()[0] == 200
    site = serve()
    site.remove()
    for _ in range(2):
        assert len(site.report(**HELD)) == 1
    assert site.signed() == [("broker_removal_signed", MEMBER, f"{ENV} 3")] * 2


def test_no_grant_is_signed_once_broker_grants_are_off(serve, cfg):
    watch = serve().remove()[1]["watch"]
    off = serve(broker=cfg.broker)
    assert off.report(**HELD) == [] and off.signed() == []
    assert off.removal(watch)[1]["state"] == "waiting" and off.active()
    off.report(**NONE)  # a bot without a key needs no grant
    assert not off.active()
    assert off.report(**HELD) == [] and off.signed() == []  # nor after the end


def test_it_is_refused_while_no_broker_grant_is_signed(serve, cfg):
    site = serve(broker=cfg.broker)
    assert not cfg.broker.enabled
    assert site.remove() == (409, {"error": "has_bot"}) and site.active()
