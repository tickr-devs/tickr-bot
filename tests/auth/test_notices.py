"""Telling the trading API of a recovery (tickr.auth.notices)."""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from authenticator import OWNER
from test_factors import factors as factors  # noqa: F401 - the fixture
from test_mail import ADDRESS, OUTBOX_BOX, OWNER_EMAIL
from test_selfrecovery import FROM, _over, _sent, _started, _token
from test_selfrecovery import on as on  # noqa: F401 - fixtures
from test_selfrecovery import ready as ready  # noqa: F401

from tickr.auth import config, notices, revoker, selfrecovery
from tickr.auth.store import RECOVERY, RECOVERY_CANCEL, Account, Refusal

TOKEN = "service-token"
# The body the trading API reads (tests/api reads the same bytes).
NOTICE_FIXTURE = Path(__file__).parents[1] / "fixtures" / "revoke" / "recovery.json"


class Api:
    """The trading API's listener: keeps what it is told, or answers `failing`."""

    def __init__(self):
        self.told, self.failing = [], None

    def __call__(self, url, data, token, timeout_seconds):
        assert url.endswith("/internal/recovery") and token == TOKEN and timeout_seconds > 0
        if self.failing is not None:
            return self.failing
        self.told.append(json.loads(data))
        return revoker.DELIVERED


def _notifier(on, store, api):  # noqa: F811
    return notices.Notifier(on, store, OUTBOX_BOX, TOKEN, api)


def test_the_body_is_the_format_the_trading_api_reads():
    sent = json.loads(NOTICE_FIXTURE.read_bytes())
    assert notices.body(sent["account"], sent["recovery"]) == NOTICE_FIXTURE.read_bytes()


def test_an_open_recovery_is_told_once_and_its_token_cancels_it(ready, on):  # noqa: F811
    f, mails, store, *_, now = ready
    api = Api()
    told = _notifier(on, store, api)
    assert told.tell_once(now) and api.told == []
    link, mailed = _started(f, mails, now)
    assert told.tell_once(now) and told.tell_once(now)
    (said,) = api.told
    recovery = said["recovery"]
    opens = _over(on, now).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    assert (said["account"], recovery["opens_at"]) == (OWNER, opens)
    assert {k: recovery[k] for k in FROM} == FROM
    assert recovery["cancel"] not in (link, mailed)
    ((_, sealed),) = store.read().notices()
    assert recovery["cancel"].encode() not in sealed
    selfrecovery.cancel(f, recovery["cancel"], now=now)
    assert told.tell_once(now) and told.tell_once(now)
    assert api.told[1:] == [{"account": OWNER, "recovery": None}]
    assert store.read().notices() == []
    with pytest.raises(Refusal):
        selfrecovery.cancel(f, recovery["cancel"], now=now)


def test_a_recovery_that_runs_out_is_told_as_over(ready, on):  # noqa: F811
    f, mails, store, *_, now = ready
    api = Api()
    told = _notifier(on, store, api)
    _started(f, mails, now)
    assert told.tell_once(now)
    end = _over(on, now) + timedelta(seconds=on.self_recovery.setup_link_seconds)
    assert told.tell_once(end - timedelta(seconds=1)) and len(api.told) == 1
    assert told.tell_once(end) and api.told[1]["recovery"] is None


def test_a_failed_notice_is_kept_and_holds_back_no_grant(ready, on, capsys):  # noqa: F811
    f, mails, store, *_, now = ready
    api = Api()
    told = _notifier(on, store, api)
    waiting = store.read().undelivered()
    _started(f, mails, now)
    api.failing = "HTTP 503"
    assert not told.tell_once(now) and not told.tell_once(now)
    assert store.read().undelivered() == waiting  # the revoke outbox is untouched
    assert capsys.readouterr().err.count("not delivered (HTTP 503)") == 1
    api.failing = None
    assert told.tell_once(now) and api.told[0]["recovery"] is not None
    assert "delivered after failures" in capsys.readouterr().err
    api.failing = "HTTP 503"
    with store.ceremony() as work:
        work.end_recovery(OWNER, now, "cancelled")
    assert not told.tell_once(now) and len(store.read().notices()) == 1
    api.failing = None
    assert told.tell_once(now) and api.told[-1]["recovery"] is None


def test_a_restart_says_an_open_recovery_again(ready, on):  # noqa: F811
    f, mails, store, *_, now = ready
    api = Api()
    _started(f, mails, now)
    assert _notifier(on, store, api).tell_once(now) and _notifier(on, store, api).tell_once(now)
    assert len(api.told) == 2 and api.told[0] == api.told[1]


def test_a_recovery_opened_before_the_last_ones_end_was_told(ready, on):  # noqa: F811
    f, mails, store, *_, now = ready
    api = Api()
    told = _notifier(on, store, api)
    _started(f, mails, now)
    assert told.tell_once(now)
    with store.ceremony() as work:
        work.end_recovery(OWNER, now, "cancelled")
    later = now + timedelta(seconds=on.email.resend_seconds)
    _started(f, mails, later)
    assert told.tell_once(later)
    first, second = (t["recovery"]["cancel"] for t in api.told)
    assert first != second


def _bot_elsewhere(on, owner=OWNER):  # noqa: F811
    """The settings with the bot of account `owner` on another server; it fetches."""
    return replace(on, bots={
        "first": config.BotConfig(on.grant.audience, ("2",), "2", config.POSTED),
        "second": config.BotConfig("https://other.example.invalid", (owner,), owner, "a" * 64)})


@pytest.mark.parametrize("bot", ["here", "elsewhere", "none"])
def test_only_an_account_with_a_bot_reads_of_the_apps(ready, on, bot):  # noqa: F811
    f, mails, store, *_, now = ready
    cfgs = {"here": on, "elsewhere": _bot_elsewhere(on), "none": _bot_elsewhere(on, "3")}
    f, has_apps = replace(f, cfg=cfgs[bot]), bot != "none"
    for language, words in (("en", "in any signed-in tickr.bot app"),
                            ("es", "en cualquier app de tickr.bot con la sesión iniciada")):
        selfrecovery.request(f, mails, OWNER_EMAIL, language, ADDRESS, now=now)
        link = _token(_sent(mails, now)[0], "recover")
        selfrecovery.start(f, mails, link, FROM, now=now)
        (text,) = _sent(mails, now)
        assert (words in text) is has_apps
        assert [account for account, _ in store.read().notices()] == ([OWNER] if has_apps else [])
        cancels = store.read().db.execute("SELECT COUNT(*) FROM pending WHERE kind = ?",
                                          (RECOVERY_CANCEL,)).fetchone()[0]
        assert cancels == (2 if has_apps else 1)  # no token that nobody holds
        selfrecovery.cancel(f, link, now=now)
        now += timedelta(seconds=on.email.resend_seconds)


def test_a_notice_that_does_not_open_does_not_hold_back_the_next(ready, on, capsys):  # noqa: F811
    f, mails, store, *_, now = ready
    _started(f, mails, now)
    other = Account("0", "other@example.invalid", "admin", True)  # told before the owner
    bots = {"first": replace(on.bots["first"], accounts=(other.id, OWNER))}
    with store.ceremony() as work:
        work.add_account(other, now)
        work.add_pending(b"o" * 32, other.id, RECOVERY, json.dumps(
            {"opens_at": now.timestamp(), "from": FROM}).encode(), now.timestamp() + 60, 0)
        work.set_notice(other.id, b"sealed with a key that is gone")
    api = Api()
    assert not _notifier(replace(on, bots=bots), store, api).tell_once(now)
    assert [said["account"] for said in api.told] == [OWNER]
    assert "not delivered" in capsys.readouterr().err


def test_a_notice_of_an_account_whose_bot_is_gone_is_dropped_unsent(ready, on):  # noqa: F811
    f, mails, store, *_, now = ready
    _started(f, mails, now)
    api = Api()
    assert _notifier(_bot_elsewhere(on, "3"), store, api).tell_once(now)
    assert api.told == [] and store.read().notices() == []


def test_a_bot_elsewhere_is_told_the_same_in_every_answer_and_nothing_is_posted(ready, on):  # noqa: F811
    f, mails, store, *_, now = ready
    here, elsewhere = Api(), Api()
    fetched = _notifier(_bot_elsewhere(on), store, elsewhere)
    assert fetched.said_to((OWNER,), now) == [{"account": OWNER, "recovery": None}]
    _started(f, mails, now)
    assert _notifier(on, store, here).tell_once(now)
    for _ in range(2):
        assert fetched.tell_once(now)
        assert fetched.said_to((OWNER,), now) == here.told
    cancel = here.told[0]["recovery"]["cancel"]
    selfrecovery.cancel(f, cancel, now=now)
    assert fetched.said_to((OWNER,), now) == [{"account": OWNER, "recovery": None}]
    assert fetched.tell_once(now) and store.read().notices() == []
    assert elsewhere.told == []


def test_a_recovery_whose_token_does_not_open_is_left_out_not_called_over(ready, on, capsys):  # noqa: F811
    f, mails, store, *_, now = ready
    _started(f, mails, now)
    with store.ceremony() as work:
        work.set_notice(OWNER, b"sealed with a key that is gone")
    fetched = _notifier(_bot_elsewhere(on), store, Api())
    assert fetched.said_to((OWNER, "3"), now) == [{"account": "3", "recovery": None}]
    assert not fetched.tell_once(now) and "not delivered" in capsys.readouterr().err


@pytest.mark.parametrize("url", [
    "https://127.0.0.1:8771/internal/recovery", "http://203.0.113.7:8771/internal/recovery",
    "http://api.tickr.bot:8771/internal/recovery", "http://127.0.0.1/internal/recovery"])
def test_a_notice_goes_to_a_loopback_port_only(cfg, url):
    raw = config.tomllib.loads(config.Path(config.__file__).parents[3].joinpath(
        "config", "auth.toml").read_text("utf-8"))
    raw["self_recovery"]["notice_url"] = url
    with pytest.raises(config.ConfigError, match=r"\[self_recovery\] notice_url: http to a loop"):
        config.parse(raw, cfg.root)


def test_the_notice_is_posted_with_the_service_token():
    seen = []

    class Listener(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            seen.append((self.path, self.headers["Authorization"],
                         self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Listener)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{httpd.server_port}/internal/recovery"
        assert revoker.send(url, notices.body(OWNER, None), TOKEN, 5) == revoker.DELIVERED
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert seen == [("/internal/recovery", f"Bearer {TOKEN}",
                     b'{"account":"1","recovery":null}')]
