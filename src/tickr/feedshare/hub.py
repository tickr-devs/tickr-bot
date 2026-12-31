"""One upstream Massive connection fanned out to the bots.

A bot must be able to trust this feed exactly as it trusts Massive's, so the hub keeps the rules
the bot's stream (`tickr.model.stream`) relies on:

- **An acknowledgment is Massive's.** A bot's subscribe is answered only once Massive has
  acknowledged that parameter on the present connection: at once when it already has for another
  bot, else when it does. No event of a parameter reaches a bot before its acknowledgment.
- **A drop is a drop.** When the upstream connection ends, every bot's connection is closed, so
  each opens its gap. A bot that logs in while there is no upstream connection hears nothing until
  there is one; `auth_success` therefore always means that Massive is connected.
- **A refusal is passed on.** Massive's `auth_failed`, `max_connections` or `error` goes to every
  bot in Massive's words, then their connections close.
- **One slow bot harms only itself.** Each bot has its own queue and sender thread; past
  `[server] max_waiting_bytes` its connection is cut, as Massive does with a slow reader.

A parameter is subscribed upstream while at least one bot wants it. Massive answers requests in
order, so a parameter dropped and wanted again counts as acknowledged only at the answer to its
latest request (`_asked`).
"""

from __future__ import annotations

import collections
import json
import logging
import socket
import threading
from collections.abc import Callable, Iterable
from typing import Any

from tickr.feedshare.config import FeedConfig, secret

ACK_PREFIX = "subscribed to: "  # protocol constants of Massive's stream
UNACK_PREFIX = "unsubscribed to: "
REFUSALS = ("auth_failed", "max_connections", "error")
BARS = "AM"
BARS_PARAM = "AM.*"
SYMBOL_CHANNELS = ("T", "Q")
MARKET = "*"

log = logging.getLogger(__name__)


def status(name: str, message: str) -> str:
    """One status event in Massive's form."""
    return json.dumps({"ev": "status", "status": name, "message": message})


def frame(events: Iterable[str]) -> str:
    return "[" + ",".join(events) + "]"


def carried(param: str) -> bool:
    """Whether the hub carries `param`: the market's minute bars, or one symbol's trades or
    quotes. Every symbol's trades or quotes (`T.*`) are not."""
    channel, dot, key = param.partition(".")
    return param == BARS_PARAM or bool(
        channel in SYMBOL_CHANNELS and dot and key and key != MARKET)


class Client:
    """One bot's stream connection: what it wants, what it was acknowledged, and its queue."""

    def __init__(self, name: str, ws: Any, max_waiting: int) -> None:
        self.name = name
        self.ws = ws
        self.max_waiting = max_waiting
        self.ready = False  # told `auth_success`
        self.wanted: set[str] = set()
        self.live: set[str] = set()  # acknowledged to this bot
        self.most_waiting = 0  # the most characters that ever waited
        self._items: collections.deque[str] = collections.deque()
        self._waiting = 0
        self._ending = False
        self._cond = threading.Condition()
        self._thread = threading.Thread(target=self._run, name=f"feed-{name}", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def put(self, text: str) -> bool:
        """Queue one frame; False when the bot reads too slowly and was cut off."""
        with self._cond:
            if self._ending:
                return True
            self._items.append(text)
            self._waiting += len(text)
            self.most_waiting = max(self.most_waiting, self._waiting)
            if self._waiting <= self.max_waiting:
                self._cond.notify()
                return True
        self.cut()
        return False

    def end(self) -> None:
        """Close once what waits is sent."""
        with self._cond:
            self._ending = True
            self._cond.notify()

    def cut(self) -> None:
        """End the connection now. The socket is shut, not closed politely: a polite close waits
        behind a send that a stalled reader blocks."""
        with self._cond:
            self._ending = True
            self._items.clear()
            self._cond.notify()
        try:
            self.ws.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # already gone

    def _run(self) -> None:
        try:
            while True:
                with self._cond:
                    self._cond.wait_for(lambda: self._items or self._ending)
                    if not self._items:
                        break
                    text = self._items.popleft()
                self.ws.send(text)
                with self._cond:
                    self._waiting -= len(text)  # what is being sent still counts as waiting
        except Exception as exc:  # noqa: BLE001 - any transport end; the reader side leaves
            log.info("feed: sending to %s ended (%s)", self.name, type(exc).__name__)
        try:
            self.ws.close()
        except Exception:  # noqa: BLE001 - already closing
            pass


class Hub:
    """The bots, what they want, and the upstream connection (module text). `connect` is
    `websockets.sync.client.connect` (a stand-in in the tests)."""

    def __init__(self, cfg: FeedConfig, connect: Callable[..., Any]) -> None:
        self.m = cfg.massive
        self.max_waiting = cfg.server.max_waiting_bytes
        self.connect = connect
        self.clients: dict[str, Client] = {}
        self._lock = threading.RLock()
        self._up: Any = None  # the upstream socket once logged in
        self._asked: collections.Counter[str] = collections.Counter()  # param -> answers awaited
        self._acked: set[str] = set()
        self._refused: str | None = None  # the refusal that ended the present connection

    # --- the bots' side ------------------------------------------------------------------------

    def join(self, name: str, ws: Any) -> Client:
        """A bot that proved its token. An older connection of the same name ends as Massive ends
        the older of two."""
        client = Client(name, ws, self.max_waiting)
        client.start()
        with self._lock:
            older = self.clients.get(name)
            if older is not None:
                older.put(frame([status("max_connections", "a newer connection took over")]))
                self._drop(older)
            self.clients[name] = client
            if self._up is not None:
                self._welcome(client)
        log.info("feed: %s connected", name)
        return client

    def leave(self, client: Client) -> None:
        """The bot's connection ended."""
        with self._lock:
            self._drop(client)
        log.info("feed: %s left; at most %d characters waited for it", client.name,
                 client.most_waiting)

    def subscribe(self, client: Client, params: Iterable[str]) -> bool:
        """False when the bot cannot be served: it asked before `auth_success`, or its
        connection is no longer the current one. The caller then ends the connection."""
        with self._lock:
            if self.clients.get(client.name) is not client:
                return False  # already ending: an ordinary crossing on the wire
            if not client.ready:
                log.warning("feed: %s subscribed before it was logged in", client.name)
                return False
            answers, ask = [], []
            for param in dict.fromkeys(params):
                if not carried(param):
                    answers.append(status("error", "not carried by the shared feed"))
                    continue
                if not self._wants(param):
                    ask.append(param)
                client.wanted.add(param)
                if param in self._acked:
                    client.live.add(param)
                    answers.append(status("success", ACK_PREFIX + param))
            if answers:
                self._give(client, frame(answers))
            self._ask(ask)
            return True

    def unsubscribe(self, client: Client, params: Iterable[str]) -> None:
        with self._lock:
            left = [p for p in dict.fromkeys(params) if p in client.wanted]
            client.wanted.difference_update(left)
            client.live.difference_update(left)
            if left:
                self._give(client, frame([status("success", UNACK_PREFIX + p) for p in left]))
            self._release(left)

    def _wants(self, param: str) -> bool:
        return any(param in c.wanted for c in self.clients.values())

    def _welcome(self, client: Client) -> None:
        client.ready = True
        self._give(client, frame([status("auth_success", "authenticated")]))

    def _give(self, client: Client, text: str) -> None:
        if not client.put(text):
            log.warning("feed: %s reads too slowly and was cut off", client.name)
            self._drop(client)

    def _drop(self, client: Client) -> None:
        if self.clients.get(client.name) is client:
            del self.clients[client.name]
        client.end()
        left, client.wanted, client.live = sorted(client.wanted), set(), set()
        self._release(left)

    # --- the upstream side ---------------------------------------------------------------------

    def _ask(self, params: list[str]) -> None:
        if params and self._up is not None:
            self._asked.update(params)
            self._send({"action": "subscribe", "params": ",".join(params)})

    def _release(self, params: Iterable[str]) -> None:
        """Unsubscribe upstream what no bot wants any more."""
        left = [p for p in params if not self._wants(p)]
        self._acked.difference_update(left)
        if left and self._up is not None:
            self._send({"action": "unsubscribe", "params": ",".join(left)})

    def _send(self, request: dict[str, str]) -> None:
        try:
            self._up.send(json.dumps(request))
        except Exception as exc:  # noqa: BLE001 - the reader sees the same end and drops all
            log.warning("feed: a request to Massive failed (%s)", type(exc).__name__)

    def handle(self, raw: str) -> None:
        """One frame of the upstream connection, its events in their order. An unreadable frame
        raises: the connection ends, and every bot sees a drop."""
        batch = json.loads(raw)
        events = batch if isinstance(batch, list) else [batch]
        keys = [None if e.get("ev") == "status" else self._param(e) for e in events]
        with self._lock:
            out: dict[Client, list[int | str]] = {c: [] for c in self.clients.values()}
            for i, (event, key) in enumerate(zip(events, keys, strict=True)):
                if key is None:
                    self._status(event, out)
                    continue
                for client, parts in out.items():
                    if key in client.live:
                        parts.append(i)
            texts: dict[int, str] = {}
            everything = list(range(len(events)))
            for client, parts in out.items():
                if not parts or self.clients.get(client.name) is not client:
                    continue
                if parts == everything and isinstance(batch, list):
                    self._give(client, raw)  # all of it is this bot's: the text as Massive sent it
                    continue
                for part in parts:
                    if isinstance(part, int) and part not in texts:
                        texts[part] = json.dumps(events[part])
                self._give(client, frame(texts[p] if isinstance(p, int) else p for p in parts))

    @staticmethod
    def _param(event: dict[str, Any]) -> str:
        channel = event.get("ev")
        return BARS_PARAM if channel == BARS else f"{channel}.{event.get('sym')}"

    def _status(self, event: dict[str, Any], out: dict[Client, list[int | str]]) -> None:
        name, message = str(event.get("status")), str(event.get("message"))
        if name in REFUSALS:
            log.error("feed: Massive refused the connection: %s (%s)", name, message)
            self._refused = status(name, message)
        elif name == "success" and message.startswith(ACK_PREFIX):
            param = message[len(ACK_PREFIX):]
            if self._asked[param] == 0:
                return
            self._asked[param] -= 1
            if self._asked[param] or not self._wants(param):
                return  # the answer to an older request
            self._acked.add(param)
            for client, parts in out.items():
                if param in client.wanted and param not in client.live:
                    client.live.add(param)
                    parts.append(status("success", message))

    def _connected(self, ws: Any) -> None:
        with self._lock:
            self._up = ws
            for client in list(self.clients.values()):
                self._welcome(client)
        log.info("feed: connected to Massive")

    def _ended(self) -> None:
        """The upstream connection is gone: every bot that was told it is there, or that waits
        while Massive refuses, is closed."""
        with self._lock:
            self._up = None
            self._asked.clear()
            self._acked.clear()
            for client in list(self.clients.values()):
                if self._refused is not None:
                    client.put(frame([self._refused]))
                if client.ready or self._refused is not None:
                    self._drop(client)

    def session(self, stop: threading.Event) -> bool:
        """One upstream connection until it closes, is refused or `stop`; whether it logged in."""
        authed = False
        self._refused = None
        url = f"wss://{self.m.stream_host}{self.m.stream_path}"
        try:
            with self.connect(url, max_size=self.m.max_message_bytes) as ws:
                ws.send(json.dumps({"action": "auth", "params": secret(self.m.api_key_variable)}))
                while not stop.is_set() and self._refused is None:
                    try:
                        raw = ws.recv(timeout=self.m.read_wait_seconds)
                    except TimeoutError:
                        continue
                    if not authed and self._refused is None:
                        authed = self._authenticated(raw)
                        if authed:
                            self._connected(ws)
                            continue
                    self.handle(raw)
        except Exception as exc:  # noqa: BLE001 - any transport end or unreadable frame is a drop
            log.warning("feed: the connection to Massive ended (%s)", type(exc).__name__)
        finally:
            self._ended()
        return authed

    @staticmethod
    def _authenticated(raw: str) -> bool:
        batch = json.loads(raw)
        return any(e.get("status") == "auth_success"
                   for e in (batch if isinstance(batch, list) else [batch]))

    def run(self, stop: threading.Event) -> None:
        """Connect, and again after a drop or a refusal, until `stop`."""
        refused_in_row = 0
        while not stop.is_set():
            authed = self.session(stop)
            pause = self.m.release_pause_seconds
            if self._refused is not None:
                pause = max(pause, min(self.m.refused_retry_seconds * 2 ** refused_in_row,
                                       self.m.refused_retry_max_seconds))
                refused_in_row += 1
            elif authed:  # only a connection that logged in and was not refused ends the row
                refused_in_row = 0
            stop.wait(pause)
