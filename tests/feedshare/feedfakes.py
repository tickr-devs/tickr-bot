"""A stand-in Massive (a real WebSocket server on loopback) and the feed in front of it."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from websockets.sync.client import connect
from websockets.sync.server import serve

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "config" / "feed-share.toml"
KEY = "massive-key"
TOKENS = {"first": "a" * 64, "second": "b" * 64}
WAIT = 5  # seconds a test waits for something that must happen


def until(check, seconds=WAIT):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.005)
    raise AssertionError("did not happen in time")


class Massive:
    """Answers `auth` with `greeting`, acknowledges subscribes while `acks`."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.greeting = {"ev": "status", "status": "auth_success", "message": "authenticated"}
        self.acks = True
        self.connections: list = []
        self.server = serve(self._serve, "127.0.0.1", 0)
        self.port = self.server.socket.getsockname()[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _serve(self, ws) -> None:
        ws.send(json.dumps([{"ev": "status", "status": "connected", "message": "hi"}]))
        for raw in ws:
            request = json.loads(raw)
            self.requests.append(request)
            if request["action"] == "auth":
                ws.send(json.dumps([self.greeting]))
                self.connections.append(ws)
            elif request["action"] == "subscribe" and self.acks:
                self.ack(*request["params"].split(","))

    def ack(self, *params: str) -> None:
        self.send(*({"ev": "status", "status": "success", "message": f"subscribed to: {p}"}
                    for p in params))

    def send(self, *events: dict) -> None:
        self.connections[-1].send(json.dumps(list(events)))

    def asked(self, action: str) -> list[str]:
        return [r["params"] for r in self.requests if r["action"] == action]


class Bot:
    """A bot's end of the stream: a reader thread that keeps every event."""

    def __init__(self, port: int, token: str, path: str = "/stocks") -> None:
        self.ws = connect(f"ws://127.0.0.1:{port}{path}")
        self.events: list[dict] = []
        self.frames: list[str] = []
        self.closed = threading.Event()
        threading.Thread(target=self._read, daemon=True).start()
        self.ask("auth", token)

    def _read(self) -> None:
        for raw in self.ws:  # ends quietly on a normal close
            self.frames.append(raw)
            self.events += json.loads(raw)
        self.closed.set()

    def ask(self, action: str, params: str) -> None:
        self.ws.send(json.dumps({"action": action, "params": params}))

    def statuses(self, name: str) -> list[str]:
        return [e["message"] for e in self.events if e.get("status") == name]

    def data(self) -> list[dict]:
        return [e for e in self.events if e["ev"] != "status"]
