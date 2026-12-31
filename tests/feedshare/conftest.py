"""The feed in front of the stand-in Massive of feedfakes."""

from __future__ import annotations

import dataclasses
import threading

import pytest
from feedfakes import CONFIG, KEY, TOKENS, WAIT, Massive
from websockets.sync.client import connect

from tickr.feedshare import config
from tickr.feedshare.hub import Hub
from tickr.feedshare.server import FeedServer


@pytest.fixture
def cfg():
    loaded = config.load(CONFIG)
    # loopback: a test run never opens the feed to the network of the machine it runs on;
    # short pauses: the tests reconnect without the real waits
    return dataclasses.replace(loaded, server=dataclasses.replace(
        loaded.server, listen_host="127.0.0.1"), massive=dataclasses.replace(
        loaded.massive, release_pause_seconds=1, refused_retry_seconds=1,
        refused_retry_max_seconds=1, read_wait_seconds=1))


@pytest.fixture
def massive():
    fake = Massive()
    yield fake
    fake.server.shutdown()


@pytest.fixture
def feed(cfg, massive, monkeypatch):
    """(port, hub, server object) of a running feed connected to the stand-in."""
    monkeypatch.setenv(cfg.massive.api_key_variable, KEY)
    seen = []

    def to_fake(url, max_size):
        seen.append(url)
        return connect(f"ws://127.0.0.1:{massive.port}/", max_size=max_size)

    hub = Hub(cfg, to_fake)
    feeder = FeedServer(cfg, hub, TOKENS)
    server = feeder.bind(0)
    stop = threading.Event()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    run = threading.Thread(target=hub.run, args=(stop,), daemon=True)
    run.start()
    feeder.urls = seen
    yield server.socket.getsockname()[1], hub, feeder
    stop.set()
    server.shutdown()
    run.join(WAIT)
