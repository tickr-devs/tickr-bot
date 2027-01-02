"""tickr-feed: the bots get exactly what they asked for, acknowledgments and drops are Massive's,
and one bot can not harm another."""

from __future__ import annotations

import dataclasses
import http.server
import io
import json
import re
import threading
import tomllib
import urllib.error
import urllib.request

import pytest
from feedfakes import CONFIG, KEY, TOKENS, Bot, until

from tickr.feedshare import __main__ as command
from tickr.feedshare import config
from tickr.feedshare import server as feed_server
from tickr.feedshare.hub import Client, Hub
from tickr.feedshare.server import FeedServer


def quote(symbol, price=1.5):
    return {"ev": "Q", "sym": symbol, "bp": price}


def ready(port, name):
    bot = Bot(port, TOKENS[name])
    until(lambda: bot.statuses("auth_success"))
    return bot


def test_each_bot_gets_only_what_it_asked_for(feed, massive):
    port, _, feeder = feed
    first, second = ready(port, "first"), ready(port, "second")
    first.ask("subscribe", "AM.*,Q.AAPL")
    second.ask("subscribe", "Q.AAPL,T.MSFT")
    until(lambda: len(first.statuses("success")) == 2 and len(second.statuses("success")) == 2)
    assert massive.asked("auth") == [KEY]  # one connection, with Massive's own key
    assert feeder.urls == ["wss://socket.massive.com/stocks"]
    assert sorted(",".join(massive.asked("subscribe")).split(",")) == [
        "AM.*", "Q.AAPL", "T.MSFT"]  # what both want is asked for once
    bar = {"ev": "AM", "sym": "XYZ", "c": 2.25}
    trade = {"ev": "T", "sym": "MSFT", "p": 400.1}
    massive.send(bar, quote("AAPL"), trade, quote("TSLA"))
    until(lambda: len(first.data()) == 2 and len(second.data()) == 2)
    assert first.data() == [bar, quote("AAPL")]
    assert second.data() == [quote("AAPL"), trade]


def test_a_frame_wanted_whole_is_passed_on_as_sent(feed, massive):
    port, _, _ = feed
    bot = ready(port, "first")
    bot.ask("subscribe", "Q.AAPL")
    until(lambda: bot.statuses("success"))
    raw = '[ {"ev":"Q", "sym":"AAPL","bp":1.50} ]'
    massive.connections[-1].send(raw)
    until(lambda: bot.data())
    assert bot.frames[-1] == raw


def test_an_acknowledgment_waits_for_massive(feed, massive):
    port, hub, _ = feed
    bot = ready(port, "first")
    massive.acks = False
    bot.ask("subscribe", "Q.AAPL")
    until(lambda: massive.asked("subscribe"))
    massive.send(quote("AAPL"))  # before its acknowledgment: not this bot's yet
    massive.ack("Q.AAPL")
    massive.send(quote("AAPL", 2))
    until(lambda: bot.data())
    assert bot.data() == [quote("AAPL", 2)]
    # dropped and wanted again: the answer to the first request does not acknowledge the second
    bot.ask("unsubscribe", "Q.AAPL")
    until(lambda: massive.asked("unsubscribe") == ["Q.AAPL"])
    bot.ask("subscribe", "Q.AAPL")
    bot.ask("unsubscribe", "Q.AAPL")
    bot.ask("subscribe", "Q.AAPL")
    until(lambda: len(massive.asked("subscribe")) == 3)
    massive.ack("Q.AAPL")
    massive.send(quote("AAPL", 3))
    massive.ack("Q.AAPL")
    massive.send(quote("AAPL", 4))
    until(lambda: len(bot.data()) == 2)
    assert bot.data()[-1] == quote("AAPL", 4)


def test_a_symbol_is_dropped_upstream_only_when_no_bot_wants_it(feed, massive):
    port, _, _ = feed
    first, second = ready(port, "first"), ready(port, "second")
    first.ask("subscribe", "Q.AAPL,Q.MSFT")
    until(lambda: len(first.statuses("success")) == 2)
    second.ask("subscribe", "Q.AAPL")
    until(lambda: second.statuses("success"))
    first.ws.close()
    until(lambda: massive.asked("unsubscribe"))
    assert massive.asked("unsubscribe") == ["Q.MSFT"]
    massive.send(quote("AAPL"))
    until(lambda: second.data())


def test_an_upstream_drop_ends_every_bot_and_a_new_login_waits_for_massive(feed, massive):
    port, _, _ = feed
    bots = [ready(port, "first"), ready(port, "second")]
    massive.connections[-1].close()
    for bot in bots:
        assert bot.closed.wait(5)
    back = Bot(port, TOKENS["first"])  # during the pause: held, then welcomed
    until(lambda: back.statuses("connected"))
    assert not back.statuses("auth_success") or len(massive.asked("auth")) == 2
    until(lambda: back.statuses("auth_success"))
    assert len(massive.asked("auth")) == 2


def test_a_subscribe_before_the_login_answer_ends_the_connection(cfg, caplog):
    hub = Hub(cfg, lambda *_args, **_kw: pytest.fail("connected"))  # Massive is never reached
    server = FeedServer(cfg, hub, TOKENS).bind(0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        bot = Bot(server.socket.getsockname()[1], TOKENS["first"])
        until(lambda: hub.clients)
        bot.ask("subscribe", "Q.AAPL")
        assert bot.closed.wait(5)
        assert not bot.statuses("auth_success")
        until(lambda: not hub.clients)
        assert "first subscribed before it was logged in" in caplog.text
    finally:
        server.shutdown()


def test_a_subscribe_that_crosses_the_end_of_its_connection_is_no_fault_of_the_bot(cfg, caplog):
    hub = Hub(cfg, lambda *_args, **_kw: pytest.fail("connected"))
    read = []

    class Crossing:
        """A bot whose subscribe was on its way when its connection was dropped."""

        def send(self, _text): ...
        def close(self): ...

        def recv(self, timeout):
            return json.dumps({"action": "auth", "params": TOKENS["first"]})

        def __iter__(self):
            client = hub.clients["first"]
            client.ready = True
            hub.leave(client)
            for symbol in ("AAPL", "MSFT"):
                read.append(symbol)
                yield json.dumps({"action": "subscribe", "params": f"Q.{symbol}"})

    FeedServer(cfg, hub, TOKENS).stream(Crossing())
    assert read == ["AAPL"]  # the first one ends the connection
    assert "before it was logged in" not in caplog.text


def test_a_refusal_of_massive_reaches_the_bots_in_its_words(feed, massive):
    port, _, _ = feed
    bot = ready(port, "first")
    massive.send({"ev": "status", "status": "max_connections", "message": "too many"})
    assert bot.closed.wait(5)
    assert bot.statuses("max_connections") == ["too many"]


def test_a_second_connection_of_a_bot_ends_the_older(feed):
    port, _, _ = feed
    older, other = ready(port, "first"), ready(port, "second")
    newer = ready(port, "first")
    assert older.closed.wait(5)
    assert older.statuses("max_connections")
    assert not newer.closed.is_set() and not other.closed.is_set()


@pytest.mark.parametrize("token", ["", "c" * 64, KEY])
def test_an_unknown_token_is_refused(feed, token):
    port, hub, _ = feed
    bot = Bot(port, token)
    assert bot.closed.wait(5)
    assert bot.statuses("auth_failed") and hub.clients == {}


def test_the_whole_market_of_quotes_is_not_carried(feed, massive):
    port, _, _ = feed
    bot = ready(port, "first")
    bot.ask("subscribe", "Q.*")
    until(lambda: bot.statuses("error"))
    assert massive.asked("subscribe") == []


def test_a_bot_that_does_not_read_is_cut_and_the_other_goes_on(cfg):
    """The slow bot's socket blocks in `send`; the hub's thread never does."""
    small = dataclasses.replace(cfg, server=dataclasses.replace(cfg.server,
                                                                max_waiting_bytes=2000))
    gone = threading.Event()

    class Stuck:
        class socket:  # noqa: N801 - the attribute the hub shuts
            @staticmethod
            def shutdown(_how):
                gone.set()

        def send(self, _text):
            gone.wait(5)
            raise ConnectionError

        def close(self):
            pass

    class Reads(Stuck):
        def __init__(self):
            self.got = []

        def send(self, text):
            self.got.append(text)

    class Up:
        def send(self, _text):
            pass

    hub = Hub(small, connect=None)
    hub._connected(Up())
    slow, good = hub.join("first", Stuck()), hub.join("second", Reads())
    for client in (slow, good):
        hub.subscribe(client, ["Q.AAPL"])
    hub.handle(json.dumps([{"ev": "status", "status": "success",
                            "message": "subscribed to: Q.AAPL"}]))
    for i in range(100):
        hub.handle(json.dumps([quote("AAPL", i)]))
        until(lambda n=i: len(good.ws.got) == n + 3)  # after auth_success and the ack
    assert gone.is_set() and list(hub.clients) == ["second"]


def test_what_is_being_sent_still_counts_as_waiting():
    entered = threading.Event()
    free = threading.Event()

    class Ws:
        def send(self, _text):
            entered.set()
            free.wait(5)

        def close(self):
            pass

    client = Client("first", Ws(), 10)
    client.ws.socket = type("S", (), {"shutdown": staticmethod(lambda _how: None)})
    client.start()
    assert client.put("123456")
    assert entered.wait(5)
    assert not client.put("123456")
    free.set()


# --- REST ----------------------------------------------------------------------------------------


class Got:
    def __init__(self, body, status=200):
        self.status, self.body = status, body
        self.headers = {"Content-Type": "application/json"}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


def read(port, path, token=TOKENS["first"]):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                     headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=5) as got:
            return got.status, got.read()
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, exc.read()


def test_a_rest_read_goes_to_massive_with_its_key_and_pages_come_back_here(feed):
    port, _, feeder = feed
    asked = []

    def opener(request, _timeout):
        asked.append((request.full_url, request.get_header("Authorization")))
        return Got(b'{"next_url":"https://api.massive.com/v3/reference/tickers?cursor=x"}')

    feeder.opener = opener
    code, body = read(port, "/v3/reference/tickers?type=CS&limit=1000")
    assert code == 200
    assert asked == [("https://api.massive.com/v3/reference/tickers?type=CS&limit=1000",
                      f"Bearer {KEY}")]
    assert json.loads(body) == {
        "next_url": "https://feed.tickr.bot/v3/reference/tickers?cursor=x"}


def test_massives_error_status_is_passed_on_and_no_answer_is_a_502(feed):
    port, _, feeder = feed

    def limited(request, _timeout):
        raise urllib.error.HTTPError(request.full_url, 429, "slow down", {}, io.BytesIO(b"{}"))

    feeder.opener = limited
    assert read(port, "/v2/aggs/ticker/A")[0] == 429

    def lost(_request, _timeout):
        raise urllib.error.URLError("no route")

    feeder.opener = lost
    assert read(port, "/v2/aggs/ticker/A")[0] == 502


def test_a_redirect_is_passed_on_and_the_key_never_follows_it(feed):
    """Through the real opener: a second server, named by the Location, must see nothing."""
    port, _, feeder = feed
    seen = {"first": [], "second": []}

    def answering(name, code, headers):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - the name http.server calls
                seen[name].append(self.headers.get("Authorization"))
                self.send_response(code)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args):
                pass

        listening = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=listening.serve_forever, daemon=True).start()
        return listening

    second = answering("second", 200, {})
    first = answering("first", 302, {"Location": f"http://127.0.0.1:{second.server_port}/x"})

    def to_loopback(request, timeout):
        assert request.host == "api.massive.com"
        return feed_server._open(urllib.request.Request(
            f"http://127.0.0.1:{first.server_port}/", headers=dict(request.header_items())),
            timeout)

    feeder.opener = to_loopback
    try:
        assert read(port, "/v2/aggs/ticker/A")[0] == 302
    finally:
        for listening in (first, second):
            listening.shutdown()
            listening.server_close()
    assert seen == {"first": [f"Bearer {KEY}"], "second": []}


@pytest.mark.parametrize(("path", "token", "code"), [
    ("/v2/aggs/ticker/A", "wrong", 401), ("/v2/aggs/ticker/A", KEY, 401),
    ("/v1/account", TOKENS["first"], 404), ("/v2/aggs/../../v1/account", TOKENS["first"], 404),
    ("/v2/aggs/%2e%2e/%2e%2e/v1/account", TOKENS["first"], 404)])
def test_a_wrong_token_or_path_never_reaches_massive(feed, path, token, code):
    port, _, feeder = feed
    feeder.opener = lambda *_: pytest.fail("reached Massive")
    assert read(port, path, token)[0] == code


# --- configuration ------------------------------------------------------------------------------


def test_every_key_has_a_comment_and_the_feed_ships_off():
    lines = CONFIG.read_text("utf-8").splitlines()
    for i, line in enumerate(lines):
        if re.match(r"[a-z_]+ = ", line):
            assert lines[i - 1].startswith("# "), line
    assert config.load(CONFIG).server.enabled is False


@pytest.mark.parametrize(("section", "key", "value", "says"), [
    ("server", "listen_host", "192.0.2.1", "loopback"),
    ("server", "listen_host", "::", "loopback"),
    ("server", "listen_host", "localhost", "loopback"),
    ("server", "listen_port", True, "whole number"),
    ("server", "public_host", "api.massive.com", "itself"),
    ("server", "public_host", "feed.example:8443", "public_host.*without a port"),
    ("massive", "rest_paths", ["/"], "rest_paths"),
    ("massive", "refused_retry_max_seconds", 1, "refused_retry_max_seconds"),
    ("bots", "names", ["first", "first"], "repeats"),
    ("bots", "names", ["Second User"], "small letters")])
def test_a_wrong_setting_is_refused_by_name(section, key, value, says):
    raw = tomllib.loads(CONFIG.read_text("utf-8"))
    raw[section][key] = value
    with pytest.raises(config.ConfigError, match=says):
        config.parse(raw)


def test_it_may_bind_loopback_without_a_container():
    raw = tomllib.loads(CONFIG.read_text("utf-8"))
    raw["server"]["listen_host"] = "127.0.0.1"
    assert config.parse(raw).server.listen_host == "127.0.0.1"


def test_the_container_is_reachable_from_its_host_only(cfg):
    """The service binds every address, so its container must never be on the host's network."""
    text = (CONFIG.parents[1] / "ops" / "feedshare" / "compose.yaml").read_text("utf-8")
    code = [line.split("#")[0] for line in text.splitlines()]
    assert not any("network_mode" in line for line in code)
    port = cfg.server.listen_port
    at = next(i for i, line in enumerate(code) if line.strip() == "ports:")
    assert code[at + 1].strip() == f'- "127.0.0.1:{port}:{port}"'
    assert not code[at + 2].strip().startswith("-")


def test_tokens_must_be_there_long_and_different(cfg, monkeypatch):
    names = [cfg.bots.variable(n) for n in cfg.bots.names]
    assert names == ["TICKR_FEED_TOKEN_FIRST", "TICKR_FEED_TOKEN_SECOND"]
    monkeypatch.setenv(names[0], "a" * 64)
    monkeypatch.delenv(names[1], raising=False)
    for value, says in ((None, "not set"), ("b" * 63, "shorter"), ("a" * 64, "same token")):
        if value is not None:
            monkeypatch.setenv(names[1], value)
        with pytest.raises(config.ConfigError, match=says) as refused:
            config.tokens(cfg)
        assert names[1] in str(refused.value) and "aaaa" not in str(refused.value)


def test_serve_refuses_while_off_and_a_new_token_is_never_printed(tmp_path, capsys):
    assert command.main(["--config", str(CONFIG), "serve"]) == 2
    assert "is off" in capsys.readouterr().err
    out = tmp_path / "token"
    assert command.main(["--config", str(CONFIG), "new-token", "--out", str(out)]) == 0
    token = out.read_text().strip()
    assert len(token) == 64 and token not in capsys.readouterr().out
    assert out.stat().st_mode & 0o777 == 0o600
    for path in (out, tmp_path / "missing" / "token"):  # never overwritten, no folder made
        assert command.main(["--config", str(CONFIG), "new-token", "--out", str(path)]) == 2
        refused = capsys.readouterr()
        assert refused.err.startswith(f"tickr-feed: --out {path}: not written") and not refused.out
    assert out.read_text().strip() == token


# --- the bot's own stream through the feed -------------------------------------------------------


def test_the_bots_own_stream_runs_through_the_feed_unchanged(feed, massive, monkeypatch):
    """`SharedStream` with nothing but another host and key: it logs in, its symbols go live, an
    upstream drop opens its gap and the next login closes it."""
    from websockets.sync.client import connect

    from tickr import config as bot_config
    from tickr.model.stream import BARS_PARAM, SharedStream

    port, _, _ = feed
    loaded = bot_config.load(CONFIG.parent / "bot.toml")
    monkeypatch.setenv("TICKR_TEST_FEED_TOKEN", TOKENS["second"])
    cfg = dataclasses.replace(loaded, massive=dataclasses.replace(
        loaded.massive, stream_host="feed.test", api_key_variable="TICKR_TEST_FEED_TOKEN",
        stream_release_pause_seconds=1, stream_reconnect_seconds=1))
    told = []

    class Sink:
        def __getattr__(self, name):
            return lambda *args, **_: told.append((name, args[0]))

    def to_feed(url, max_size):
        assert url == "wss://feed.test/stocks"
        return connect(f"ws://127.0.0.1:{port}/stocks", max_size=max_size)

    stream = SharedStream(cfg, Sink(), Sink(), to_feed)
    stream.add("AAPL")
    stop = threading.Event()
    run = threading.Thread(target=stream.run, args=(stop,), daemon=True)
    run.start()
    until(lambda: ("subscribe", ["AAPL"]) in told)
    massive.send({"ev": "AM", "sym": "XYZ", "s": 1},
                 {"ev": "Q", "sym": "AAPL", "t": 1, "q": 1, "bp": 1, "ap": 2, "bs": 1, "as": 1,
                  "bx": 1, "ax": 1, "z": 1, "c": 0, "i": []})
    until(lambda: any(what == "add" and arg == "quotes" for what, arg in told))
    # The bar: bars and quotes have a consumer thread each, so either may be handed on first.
    until(lambda: any(what == "add" and isinstance(arg, dict) for what, arg in told))
    assert BARS_PARAM in stream.acks
    massive.connections[-1].close()
    until(lambda: ("down", ["AAPL"]) in told)
    until(lambda: any(what == "up" for what, _ in told), 10)  # both sides waited their pause
    assert stream.refused is None
    stop.set()
    run.join(5)
