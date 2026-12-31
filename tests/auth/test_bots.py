"""Each account signs in to its own bot only: the audiences signed for it, the origin the answer
names, and what an account without a bot gets."""

from __future__ import annotations

import threading
import tomllib
from dataclasses import replace
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from authenticator import OWNER
from conftest import CONFIG
from test_live_proof import _call, _parts

from tickr.api import signin
from tickr.auth import config, grant, server
from tickr.auth.config import BotConfig

FIRST, SECOND = "https://api.tickr.bot", "https://second.tickr.bot"
SERVERS = CONFIG.parent / "servers"


def _with(cfg, **bots):
    return replace(cfg, bots={name: BotConfig(origin, accounts)
                              for name, (origin, accounts) in bots.items()},
                   grant=replace(cfg.grant, web_enabled=True),
                   site=replace(cfg.site, enabled=True))


@pytest.fixture
def sign_in(cfg, setup, rsa_key):
    store, device = setup
    started = []

    def run(rules, client):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(server.Service.build(
            rules, store, grant.signer(rsa_key, rules.grant))))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        started.append(httpd)
        port = httpd.server_address[1]
        origin = {} if client == "tickr-web" else {"origin": None}  # an app sends no Origin
        _, body = _call(port, "/passkey/challenge", {"client": client}, **origin)
        return _call(port, "/passkey/sign-in",
                     {"credential": device.assertion(body["challenge"])}, **origin)

    yield run
    for httpd in started:
        httpd.shutdown()
        httpd.server_close()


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


@pytest.mark.parametrize(("bots", "match"), [
    (None, "bots"), ({}, "bots"),
    ({"First": {"origin": FIRST, "accounts": ["1"]}}, "name"),
    ({"first": {"origin": FIRST + "/", "accounts": ["1"]}}, "origin"),
    ({"first": {"origin": "http://api.tickr.bot", "accounts": ["1"]}}, "origin"),
    ({"first": {"origin": SECOND, "accounts": ["1"]}}, "audience"),
    ({"first": {"origin": FIRST, "accounts": []}}, "accounts"),
    ({"first": {"origin": FIRST, "accounts": ["1"]},
      "second": {"origin": FIRST, "accounts": ["2"]}}, "one origin"),
    ({"first": {"origin": FIRST, "accounts": ["1"]},
      "second": {"origin": SECOND, "accounts": ["1"]}}, "listed twice"),
])
def test_a_wrong_bots_table_is_refused(tmp_path, bots, match):
    raw = tomllib.loads(CONFIG.read_text("utf-8"))
    raw["bots"] = bots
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
