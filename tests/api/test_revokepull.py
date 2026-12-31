"""Fetching revoke events from a tickr-auth on another server (api/revokepull.py)."""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from tickr import config, serverconfig
from tickr.api import revokepull
from tickr.api.server import ConfigError, RevokePull, settings_from_config

from .test_remote import remote
from .test_revocation import ACCOUNT, BODY, floors, grant, sign_in
from .test_revocation import alerts as alerts  # noqa: F401 - fixtures used below
from .test_revocation import base_settings as base_settings  # noqa: F401
from .test_revocation import provider as provider  # noqa: F401
from .test_revocation import serve as serve  # noqa: F401
from .test_revocation import settings as settings  # noqa: F401
from .test_server import doc


@pytest.fixture
def rules(tmp_path):
    path = tmp_path / "pull-token.txt"
    path.write_text("secret-token\n", "ascii")
    return RevokePull("https://auth.example/auth/v1/bot/events", path, seconds=5,
                      timeout_seconds=2, max_bytes=4096, alert_seconds=300)


class Auth:
    """tickr-auth's side: one answer per request, the requests kept."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def __call__(self, _rules, body):
        self.asked.append(body)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _puller(serve, settings, rules, auth, **more):  # noqa: F811
    return revokepull.Puller(serve(settings), rules, send=auth, log=lambda _line: None, **more)


def test_a_fetched_event_ends_the_sign_in_and_is_named_next(settings, serve, provider, rules):  # noqa: F811
    auth = Auth({"events": [BODY]}, {"events": []})
    puller = _puller(serve, settings, rules, auth)
    answer = doc(sign_in(puller.api, grant(provider, sv=1))[1])
    assert puller.pull_once() is True  # ask again at once, to acknowledge
    assert remote(puller.api, "GET", "/status", token=answer["access_token"])[0].status == 401
    assert puller.pull_once() is False
    assert auth.asked == [{"delivered": [], "newest": True},
                          {"delivered": [BODY["event_id"]], "newest": False}]


def test_a_lost_answer_keeps_what_is_to_be_acknowledged(settings, serve, provider, rules):  # noqa: F811
    auth = Auth({"events": [BODY]}, revokepull.FetchError("HTTP 502"), {"events": []})
    puller = _puller(serve, settings, rules, auth)
    for _ in range(3):
        puller.pull_once()
    assert [asked["delivered"] for asked in auth.asked] == [[], ["evt-1"], ["evt-1"]]


def test_an_event_that_can_not_be_applied_is_not_acknowledged(settings, serve, provider, rules):  # noqa: F811
    auth = Auth({"events": [{**BODY, "account": "77"}]}, {"events": []})
    puller = _puller(serve, settings, rules, auth)
    assert puller.pull_once() is False
    puller.pull_once()
    assert auth.asked[1] == {"delivered": [], "newest": True}


def test_one_event_that_never_applies_does_not_make_it_ask_without_a_pause(
        settings, serve, provider, rules):  # noqa: F811
    both = {"events": [BODY, {**BODY, "event_id": "evt-2", "account": "77"}]}
    auth = Auth(both, both)
    puller = _puller(serve, settings, rules, auth)
    assert [puller.pull_once(), puller.pull_once()] == [False, False]
    assert auth.asked[1] == {"delivered": ["evt-1"], "newest": True}


@pytest.mark.parametrize("answer", [
    [], {}, {"events": "x"}, {"events": [{**BODY, "security_version": 0}]}])
def test_an_answer_out_of_shape_applies_nothing(settings, serve, provider, rules, answer):  # noqa: F811
    good = {**BODY, "account": ACCOUNT}
    if isinstance(answer, dict) and isinstance(answer.get("events"), list):
        answer["events"].insert(0, good)
    puller = _puller(serve, settings, rules, Auth(answer, answer))
    before = floors(settings)
    assert puller.pull_once() is False
    assert floors(settings) == before


def test_silence_is_alerted_once_and_so_is_the_return(settings, serve, provider, rules):  # noqa: F811
    lost = revokepull.FetchError("HTTP 502")
    now, told = [0.0], []
    puller = _puller(serve, settings, rules, Auth(lost, lost, lost, {"events": []}, {"events": []}),
                     alert=told.append, clock=lambda: now[0])
    for at in (299.0, 300.0, 400.0, 401.0, 402.0):
        now[0] = at
        puller.pull_once()
    assert told == [revokepull.SILENT.format(outcome="HTTP 502"), revokepull.BACK]


@pytest.fixture
def auth_server():
    """A loopback HTTP server answering as told; it keeps (path, bearer, body)."""
    seen, reply = [], {"status": 200, "body": b'{"events":[]}', "headers": {}}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, self.headers["Authorization"], json.loads(body)))
            self.send_response(reply["status"])
            for name, value in reply["headers"].items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(reply["body"])))
            self.end_headers()
            self.wfile.write(reply["body"])

        do_GET = do_POST

        def log_message(self, *_args):
            return

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", seen, reply
    httpd.shutdown()
    httpd.server_close()


def test_the_request_carries_the_token_and_goes_nowhere_else(rules, auth_server):
    url, seen, reply = auth_server
    at = replace(rules, url=url + "/auth/v1/bot/events")
    assert revokepull.fetch(at, {"delivered": [], "newest": True}) == {"events": []}
    assert seen == [("/auth/v1/bot/events", "Bearer secret-token",
                     {"delivered": [], "newest": True})]
    reply.update(status=302, headers={"Location": url + "/elsewhere"})
    with pytest.raises(revokepull.FetchError):
        revokepull.fetch(at, {})
    assert len(seen) == 2  # the redirect was not followed
    for change in ({"status": 401}, {"status": 200, "body": b"{"},
                   {"status": 200, "body": b" " * (rules.max_bytes + 1)}):
        reply.update(headers={}, **change)
        with pytest.raises(revokepull.FetchError):
            revokepull.fetch(at, {})


def test_without_a_token_nothing_is_sent(rules, auth_server):
    url, seen, _ = auth_server
    rules.token_path.unlink()
    with pytest.raises(revokepull.FetchError, match="events-token"):
        revokepull.fetch(replace(rules, url=url), {})
    assert not seen


def test_the_new_token_is_private_and_only_its_digest_is_given(settings, rules):  # noqa: F811
    digest = revokepull.new_token(replace(settings, revoke_pull=rules))
    token = rules.token_path.read_text("ascii").strip()
    assert digest == hashlib.sha256(token.encode()).hexdigest() and token != "secret-token"
    assert rules.token_path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(ConfigError):
        revokepull.new_token(replace(settings, revoke_pull=None))


def test_a_further_server_fetches_and_the_first_one_listens(tmp_path):
    text = serverconfig.text_for("second")
    path = serverconfig.CODE_ROOT / "config" / "bot.toml"
    second = config.loads(text.encode("utf-8"), path, serverconfig.CODE_ROOT)
    made = settings_from_config(second)
    assert made.revoke_port == 0 and made.revoke_pull is not None
    assert made.revoke_pull.url == "https://api.tickr.bot/auth/v1/bot/events"
    both = replace(second, api=replace(second.api, revoke_port=8771))
    with pytest.raises(ConfigError, match="one way"):
        settings_from_config(both)
    for url in ("http://api.tickr.bot/x", "https://api.tickr.bot", "https://a@api.tickr.bot/x"):
        with pytest.raises(ConfigError, match="revoke_pull_url"):
            settings_from_config(replace(second, api=replace(second.api, revoke_pull_url=url)))
