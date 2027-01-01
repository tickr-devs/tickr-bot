"""Each account signs in to its own bot only: the audiences signed for it, the origin the answer
names, and what an account without a bot gets."""

from __future__ import annotations

import hashlib
import threading
import tomllib
from dataclasses import replace
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from authenticator import OWNER, Authenticator
from conftest import CONFIG
from test_live_proof import BINDING, _call, _parts

from tickr.api import brokergrant, signin
from tickr.auth import config, grant, server
from tickr.auth.config import BotConfig
from tickr.auth.store import Account

FIRST, SECOND = "https://api.tickr.bot", "https://second.tickr.bot"
TOKEN = "the-second-bots-token"
DIGEST = hashlib.sha256(TOKEN.encode()).hexdigest()
SERVERS = CONFIG.parent / "servers"


def _with(cfg, **bots):
    return replace(cfg, bots={
        name: BotConfig(origin, accounts, accounts[0], config.POSTED if origin == FIRST else DIGEST)
        for name, (origin, accounts) in bots.items()},
                   grant=replace(cfg.grant, web_enabled=True),
                   site=replace(cfg.site, enabled=True))


@pytest.fixture
def serve(setup, rsa_key):
    """serve(rules) starts tickr-auth with these settings and returns its port."""
    store, _ = setup
    started = []

    def start(rules):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(server.Service.build(
            rules, store, grant.signer(rsa_key, rules.grant))))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        started.append(httpd)
        return httpd.server_address[1]

    yield start
    for httpd in started:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture
def sign_in(serve, setup):
    _, device = setup

    def run(rules, client):
        port = serve(rules)
        origin = {} if client == "tickr-web" else {"origin": None}  # an app sends no Origin
        _, body = _call(port, "/passkey/challenge", {"client": client}, **origin)
        return _call(port, "/passkey/sign-in",
                     {"credential": device.assertion(body["challenge"])}, **origin)

    return run


@pytest.mark.parametrize("client", ["tickr-ios", "tickr-web"])
@pytest.mark.parametrize("home", [FIRST, SECOND])
def test_a_grant_is_for_the_accounts_own_bot_and_no_other(cfg, sign_in, rsa_key, client, home):
    other = SECOND if home == FIRST else FIRST
    names = {FIRST: "first", SECOND: "second"}
    rules = _with(cfg, **{names[home]: (home, (OWNER,)), names[other]: (other, ("77",))})
    status, answer = sign_in(rules, client)
    assert status == 200, answer
    assert answer["bot"] == home
    path = "/web" if client == "tickr-web" else ""
    assert _parts(answer["grant"])[1]["aud"] == home + path
    if client == "tickr-web":
        assert _parts(answer["site_grant"])[1]["bot"] == home  # signed: the site may rely on it
    key = signin.load_key(grant.public_pem(grant.signer(rsa_key, cfg.grant)).decode())
    for origin, accepted in ((home, True), (other, False)):
        # a bot that lists this very account: the audience alone must keep the grant out
        at_bot = signin.Rules(
            issuer=cfg.grant.issuer, audience=origin + path, scope=cfg.grant.scope,
            clients=frozenset({client}), accounts=frozenset({OWNER}), max_lifetime_seconds=60,
            clock_skew_seconds=5, require_version=True)
        if accepted:
            assert signin.check(answer["grant"], key, at_bot, datetime.now(UTC)).account == OWNER
        else:
            with pytest.raises(signin.SignInRefused, match="another audience"):
                signin.check(answer["grant"], key, at_bot, datetime.now(UTC))


def test_every_audience_a_bot_checks_moves_to_the_accounts_bot(cfg):
    own, origin = _with(cfg, first=(FIRST, ("1",)), second=(SECOND, ("2",))).for_account("2")
    assert origin == SECOND
    assert (own.grant.audience, own.grant.web_audience, own.live.proof_audience,
            own.broker.grant_audience, own.places.proof_audience) == (
        SECOND, f"{SECOND}/web", f"{SECOND}/live", f"{SECOND}/broker", f"{SECOND}/places")
    assert own.site == replace(cfg.site, enabled=True)  # the site is one for everybody


def test_the_first_bots_audiences_are_the_ones_in_the_file(cfg):
    own, origin = cfg.for_account(OWNER)
    assert own == cfg and origin == cfg.grant.audience


def test_an_account_without_a_bot_opens_the_site_only(cfg, sign_in):
    rules = _with(cfg, first=(FIRST, ("77",)))
    status, answer = sign_in(rules, "tickr-web")
    assert status == 200 and answer["bot"] is None
    assert "grant" not in answer and "expires_in" not in answer
    claims = _parts(answer["site_grant"])[1]
    assert claims["sub"] == OWNER and claims["bot"] is None
    for refused in (sign_in(rules, "tickr-ios"),
                    sign_in(replace(rules, site=replace(rules.site, enabled=False)), "tickr-web")):
        assert refused == (403, {"error": "no_bot"})


# Each route only the owner may use: its challenge, the tokens it answers, how their `aud` ends.
OWNER_ROUTES = {
    "/live/proof": ({"purpose": "live-on", "binding": BINDING}, ("proof",), "/live"),
    "/places/proof": ({"purpose": "device-places", "binding": BINDING}, ("proof",), "/places"),
    "/broker/grant": ({"purpose": "broker-key", "request": {
        "action": "remove", "environment": "sandbox", "generation": 3, "mode": "when_flat"}},
        ("grant", "read_grant"), "/broker"),
}


def _confirmed(port, device, route):
    asked = OWNER_ROUTES[route][0]
    status, body = _call(port, "/passkey/challenge", {**asked, "client": "tickr-web"})
    assert status == 200, body
    return _call(port, route, {"credential": device.assertion(body["challenge"])})


def _confirming(cfg, **bots):
    on = _with(cfg, **bots)
    return replace(on, live=replace(on.live, enabled=True),
                   places=replace(on.places, enabled=True),
                   broker=replace(on.broker, enabled=True))


@pytest.mark.parametrize("route", OWNER_ROUTES)
def test_what_the_owner_confirms_is_for_the_owners_bot_only(cfg, setup, serve, rsa_key, route):
    rules = _confirming(cfg, first=(FIRST, ("77",)), second=(SECOND, (OWNER,)))
    status, answer = _confirmed(serve(rules), setup[1], route)
    assert status == 200, answer
    _, tokens, end = OWNER_ROUTES[route]
    for token in tokens:
        assert _parts(answer[token])[1]["aud"] == SECOND + end
    key = signin.load_key(grant.public_pem(grant.signer(rsa_key, cfg.grant)).decode())

    def check(origin):  # the bot's own check, with this account as its owner
        if route == "/broker/grant":
            at_bot = brokergrant.Rules(
                issuer=cfg.grant.issuer, audience=origin + end, owners=frozenset({OWNER}),
                environments=frozenset({"sandbox"}), max_lifetime_seconds=300,
                max_read_lifetime_seconds=3600, clock_skew_seconds=5)
            return brokergrant.check(answer["grant"], key, at_bot, brokergrant.Action.REMOVE,
                                     datetime.now(UTC))
        at_bot = signin.LiveRules(
            issuer=cfg.grant.issuer, audience=origin + end, clients=frozenset({"tickr-web"}),
            accounts=frozenset({OWNER}), max_lifetime_seconds=60, clock_skew_seconds=5)
        took = signin.check_live_proof if route == "/live/proof" else signin.check_places_proof
        return took(answer["proof"], key, at_bot, datetime.now(UTC))

    assert check(SECOND)
    with pytest.raises((signin.SignInRefused, brokergrant.BrokerGrantRefused), match="audience"):
        check(FIRST)


@pytest.fixture
def second_user(setup):
    """second_user(role) adds the account "2" with this role; the device that confirms for it."""
    store, _ = setup

    def add(role):
        user = Authenticator(credential_id=b"second-credential", handle=b"second-handle")
        with store.ceremony() as work:
            work.add_account(Account("2", "second@example.invalid", role, True), datetime.now(UTC))
            work.add_passkey(user.passkey(account="2"), datetime.now(UTC))
        return user

    return add


@pytest.mark.parametrize("role", ["owner", "member"])
def test_a_user_without_a_bot_confirms_nothing_and_is_not_locked_out(
        cfg, setup, serve, second_user, role):
    store, seeded = setup
    device = seeded if role == "owner" else second_user(role)
    rules = _confirming(cfg, first=(FIRST, ("77",)))
    port = serve(rules)
    tries = [*OWNER_ROUTES] * 4
    assert len(tries) > max(rules.limits.failures_per_address, rules.limits.failures_per_account)
    for route in tries:  # were one counted as a failure, the last would answer 429
        assert _confirmed(port, device, route) == (403, {"error": "no_bot"})
    events = [row[0] for row in store.read().db.execute(
        "SELECT event FROM journal WHERE cause = 'no bot'")]
    assert sorted(events) == sorted(
        ["live_proof_refused", "places_proof_refused", "broker_grant_refused"] * 4)


@pytest.mark.parametrize("route", OWNER_ROUTES)
@pytest.mark.parametrize(("role", "first", "second", "status"), [
    ("member", (OWNER,), ("2",), 200),  # an invited person, at their own bot
    ("admin", (OWNER,), ("2",), 401),  # an admin never confirms, not even at a bot of its own
    ("admin", (OWNER,), ("77",), 401),  # nor is it told that it has none
    ("member", (OWNER, "2"), ("77",), 401),  # signs in to another user's bot, and only that
])
def test_only_a_bots_owner_confirms_there(cfg, serve, second_user, route, role, first, second,
                                          status):
    user = second_user(role)
    port = serve(_confirming(cfg, first=(FIRST, first), second=(SECOND, second)))
    got, answer = _confirmed(port, user, route)
    assert got == status, answer
    if status == 200:
        _confirmed_for_second_user(answer, route, SECOND)


def _confirmed_for_second_user(answer, route, origin):
    _, tokens, end = OWNER_ROUTES[route]
    for token in tokens:
        claims = _parts(answer[token])[1]
        assert (claims["sub"], claims["aud"]) == ("2", origin + end)


@pytest.mark.parametrize("route", OWNER_ROUTES)
def test_the_role_owner_confirms_nothing_at_another_users_bot(cfg, setup, serve, second_user,
                                                              route):
    """The account with the role `owner` signs in to a bot that trades for a member."""
    user = second_user("member")
    port = serve(_confirming(cfg, first=(FIRST, ("2", OWNER))))
    status, answer = _confirmed(port, setup[1], route)
    assert status == 401, answer
    status, answer = _confirmed(port, user, route)
    assert status == 200, answer
    _confirmed_for_second_user(answer, route, FIRST)


@pytest.mark.parametrize(("bots", "match"), [
    (None, "bots"), ({}, "bots"),
    ({"First": {"origin": FIRST, "accounts": ["1"]}}, "name"),
    ({"first": {"origin": FIRST + "/", "accounts": ["1"]}}, "origin"),
    ({"first": {"origin": "http://api.tickr.bot", "accounts": ["1"]}}, "origin"),
    ({"first": {"origin": SECOND, "accounts": ["1"]}}, "audience"),
    ({"first": {"origin": FIRST, "accounts": []}}, "accounts"),
    ({"first": {"origin": FIRST, "accounts": ["1"], "owner": "2"}}, "owner: must be one"),
    ({"first": {"origin": FIRST, "accounts": ["1"]},
      "second": {"origin": FIRST, "accounts": ["2"], "owner": "2"}}, "one origin"),
    ({"first": {"origin": FIRST, "accounts": ["1"]},
      "second": {"origin": SECOND, "accounts": ["1"], "events_token_sha256": DIGEST}},
     "listed twice"),
    ({"first": {"origin": FIRST, "accounts": ["1"], "events_token_sha256": DIGEST}},
     "for the bot at"),
    ({"first": {"origin": FIRST, "accounts": ["1"]},
      "second": {"origin": SECOND, "accounts": ["2"], "owner": "2"}}, "64 lowercase"),
    ({"first": {"origin": FIRST, "accounts": ["1"]},
      "second": {"origin": SECOND, "accounts": ["2"], "owner": "2", "events_token_sha256": DIGEST},
      "third": {"owner": "3", "origin": "https://third.tickr.bot", "accounts": ["3"],
                "events_token_sha256": DIGEST}}, "one events_token"),
])
def test_a_wrong_bots_table_is_refused(tmp_path, bots, match):
    raw = tomllib.loads(CONFIG.read_text("utf-8"))
    raw["bots"] = bots and {name: {"events_token_sha256": config.POSTED, "owner": "1", **table}
                            for name, table in bots.items()}
    if bots is None:
        del raw["bots"]
    with pytest.raises(config.ConfigError, match=match):
        config.parse(raw, tmp_path)


def test_an_audience_outside_the_bots_origin_is_refused(tmp_path):
    raw = tomllib.loads(CONFIG.read_text("utf-8"))
    raw["places"]["proof_audience"] = "https://api.tickr.bot.example/places"
    with pytest.raises(config.ConfigError, match="under"):
        config.parse(raw, tmp_path)


def _api(path: Path) -> dict:
    return tomllib.loads(path.read_text("utf-8"))["api"]


def test_each_bot_lists_the_accounts_that_are_sent_to_it(cfg):
    served = {"first": _api(CONFIG.parent / "bot.toml"),
              **{p.stem: _api(p) for p in SERVERS.glob("*.toml")}}
    at_bots = {name: (api["bound_session_origin"], tuple(api["remote_signin_accounts"]))
               for name, api in served.items() if api["remote_signin_accounts"]}
    assert at_bots == {name: (bot.origin, bot.accounts) for name, bot in cfg.bots.items()}


@pytest.mark.parametrize("name", ["first", *sorted(p.stem for p in SERVERS.glob("*.toml"))])
def test_each_bot_checks_the_audiences_signed_for_it(cfg, name):
    """A further server's file states its audiences; tickr-auth derives them from its origin."""
    path = CONFIG.parent / "bot.toml" if name == "first" else SERVERS / f"{name}.toml"
    raw = tomllib.loads(path.read_text("utf-8"))  # serverconfig: a server's file has all of these
    api = raw["api"]
    own = cfg.at(api["bound_session_origin"])
    assert (api["remote_signin_audience"], api["web_signin_audience"],
            api["web_places_proof_audience"], raw["broker_keys"]["grant_audience"]) == (
        own.grant.audience, own.grant.web_audience, own.places.proof_audience,
        own.broker.grant_audience)
