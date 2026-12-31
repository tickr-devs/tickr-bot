"""Telling the trading API of a recovery (tickr.auth.notices)."""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from authenticator import OWNER
from test_factors import factors as factors  # noqa: F401 - the fixture
from test_mail import OUTBOX_BOX
from test_selfrecovery import FROM, _over, _started
from test_selfrecovery import on as on  # noqa: F401 - fixtures
from test_selfrecovery import ready as ready  # noqa: F401

from tickr.auth import config, notices, revoker, selfrecovery
from tickr.auth.store import Account, Refusal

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


@pytest.mark.parametrize(("origin", "told"), [
    (None, False), ("https://other.example.invalid", False), ("https://api.tickr.bot", True)])
def test_only_an_account_of_the_trading_apis_own_bot_is_told(ready, on, origin, told):  # noqa: F811
    store = ready[2]
    member = Account("9", "member@example.invalid", "member", True)
    bots = dict(on.bots)
    if origin == on.grant.audience:
        bots["first"] = config.BotConfig(origin, ("1", member.id), config.POSTED)
    elif origin is not None:
        bots["second"] = config.BotConfig(origin, (member.id,), "a" * 64)
    with store.ceremony() as work:
        work.add_account(member, datetime.now(UTC))
        notices.keep(work, replace(on, bots=bots), OUTBOX_BOX, member, "c" * 43)
    assert [account for account, _ in store.read().notices()] == ([member.id] if told else [])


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
