"""Checking an entered key with Webull (broker/webull/keycheck.py): what each answer means, and
that a short silence of the broker is never taken for a refusal."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from tickr.broker import webull
from tickr.broker.enrollment import Candidate, EnrollmentRefused, TokenState
from tickr.broker.webull.keycheck import CheckUnavailable, KeyRefused, Token, WebullKeyCheck
from tickr.config import load

ROOT = Path(__file__).parents[2]
ACCOUNTS = [{"account_id": "ID-1", "account_number": "5XA14821", "account_label": "Margin",
             "account_class": "INDIVIDUAL_MARGIN"},
            {"account_id": "ID-2", "account_number": "5XA11190", "account_class": "CRYPTO"}]


class Session:
    """Answers each call from its list, in order; an exception is raised."""

    def __init__(self, needed=(True,), created=(), checked=(), listed=()):
        self.answers = {"needed": list(needed), "created": list(created),
                        "checked": list(checked), "listed": list(listed)}
        self.asked: list[str] = []
        self.used: list[str] = []

    def _next(self, call):
        self.asked.append(call)
        answer = self.answers[call].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def token_needed(self):
        return self._next("needed")

    def create_token(self):
        return Token("T-1", self._next("created"))

    def check_token(self, value):
        assert value == "T-1"
        return Token(value, self._next("checked"))

    def use_token(self, value):
        self.used.append(value)

    def account_list(self):
        return self._next("listed")


def test_a_key_waits_for_the_owner_then_offers_its_accounts():
    session = Session(created=["PENDING"], checked=["PENDING", "NORMAL"], listed=[ACCOUNTS])
    check = WebullKeyCheck(session)
    assert check.begin() is TokenState.PENDING
    assert check.poll() is TokenState.PENDING and session.used == []
    assert check.poll() is TokenState.APPROVED and session.used == ["T-1"]
    margin, crypto = check.accounts()
    assert (margin.account_id, margin.number, margin.label, margin.tradable) \
        == ("ID-1", "5XA14821", "Margin", True)
    assert (crypto.label, crypto.tradable) == ("CRYPTO", False)
    assert check.token() == "T-1"


def test_without_token_checking_the_accounts_come_at_once():
    session = Session(needed=[False], listed=[ACCOUNTS])
    check = WebullKeyCheck(session)
    assert check.begin() is TokenState.APPROVED and check.token() is None
    assert session.asked == ["needed", "listed"] and session.used == []


@pytest.mark.parametrize("answers", [
    {"needed": [KeyRefused()]}, {"created": [KeyRefused()]}, {"created": ["INVALID"]},
    {"created": ["NORMAL"], "listed": [KeyRefused()]}])
def test_a_key_the_broker_does_not_take_is_refused_at_once(answers):
    assert WebullKeyCheck(Session(**answers)).begin() is TokenState.REFUSED


@pytest.mark.parametrize("answer", [KeyRefused(), "INVALID", "EXPIRED"])
def test_a_token_that_ends_while_it_waits_ends_the_check(answer):
    check = WebullKeyCheck(Session(created=["PENDING"], checked=[answer]))
    assert check.begin() is TokenState.PENDING
    assert check.poll() is TokenState.REFUSED


@pytest.mark.parametrize("answers", [{"needed": [CheckUnavailable()]},
                                     {"created": [CheckUnavailable()]}])
def test_no_answer_at_the_start_says_to_try_again(answers):
    with pytest.raises(EnrollmentRefused, match="did not answer"):
        WebullKeyCheck(Session(**answers)).begin()


def test_no_answer_later_only_means_ask_again():
    session = Session(created=["PENDING"], checked=[CheckUnavailable(), "NORMAL"],
                      listed=[CheckUnavailable(), [{"account_label": "no id"}], ACCOUNTS])
    check = WebullKeyCheck(session)
    assert check.begin() is TokenState.PENDING
    assert [check.poll() for _ in range(3)] \
        == [TokenState.PENDING, TokenState.LISTING, TokenState.LISTING]
    assert check.poll() is TokenState.APPROVED
    assert session.asked.count("checked") == 2  # an approved token is not asked about again


def test_a_token_state_nobody_knows_is_refused_not_guessed():
    with pytest.raises(EnrollmentRefused, match="does not know"):
        WebullKeyCheck(Session(created=["VERIFIED"])).begin()


@pytest.mark.parametrize("name", ["sandbox", "production"])
@pytest.mark.parametrize("running", ["sandbox", "production"])
def test_a_key_is_asked_about_at_its_own_environments_host(monkeypatch, name, running):
    shipped = load(ROOT / "config" / "bot.toml")
    config = replace(shipped, run=replace(shipped.run, environment=running))
    asked = []
    monkeypatch.setattr(webull, "CandidateSession", lambda *args: asked.append(args))
    webull.key_check(config, name, Candidate("KEY-1", "SECRET-1"))
    [(settings, key, secret)] = asked
    there = config.webull_connections[name]
    assert (settings.trading_host, settings.http_port, settings.allowed_hosts,
            settings.region_id) == (there.http_host, there.http_port, there.hosts, there.region_id)
    assert (key, secret) == ("KEY-1", "SECRET-1")


def test_the_two_environments_have_different_hosts():
    links = load(ROOT / "config" / "bot.toml").webull_connections
    assert links["sandbox"].http_host != links["production"].http_host
