"""The live socket of the apps and the site's Bot page: one WebSocket on the remote port,
`GET /live` (docs/api.md "Live socket").

The socket carries the API's own routes, not documents of its own. An app sends a `request`
frame (method, path with its query, optional Idempotency-Key, optional JSON body) and gets a
`reply` with the status and the JSON body the route would have answered over HTTP; it sends a
`watch` frame naming GET routes, and gets a `doc` with a route's answer whenever that answer
changed, or, when it asked for patches, a `patch` with only what changed in it. Each route runs
through the request handler's own code (api/server.py `_live_call`), so validation, idempotency
and documents have one implementation.

Authentication happens once, on the upgrade, through the handler's own checks. While the
socket is open, `authorize` (the same checks with the upgrade's headers) runs before every
command and every `[api] live_auth_recheck_seconds` while it only reads; a refusal closes the
socket. The socket closes with 4401 when the access token it was opened with expires: the app
renews over HTTP and opens a new one. No credential is ever read from a frame.
The tickr.bot site's page opens the same socket with its session cookie (api/websession.py); it is
served fewer routes and has no access token, so its session's end is found by that recheck.

Every watched route is built again at its pace whatever its files say, so an answer that depends
on the clock (a stale status) changes on time, and a failed build is sent too (a `doc` with the
error's status). Each `beat` names when every watch was last built, so the app can tell a watch
that stopped being built from one that did not change.

The frames are processed by the connection's own thread; reads run on a small pool of the
socket's own, so a long read never holds back a command.

The WebSocket framing is websockets' Sans-I/O protocol (`websockets.server.ServerProtocol`); this
module only moves bytes between it and the socket.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import select
import socket
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from websockets.datastructures import Headers
from websockets.extensions.permessage_deflate import ServerPerMessageDeflateFactory
from websockets.frames import Opcode
from websockets.http11 import Request
from websockets.protocol import State
from websockets.server import ServerProtocol

from tickr.api import contract, livepatch
from tickr.api.causes import safe_cause
from tickr.api.contract import ContractError, LiveMethod

ROUTE = "/live"
PROTOCOL = 1  # the frame protocol this server speaks (live-hello-v1 `protocol`)

# Close codes (RFC 6455 private range 4000-4999, plus the standard ones used).
CLOSE_GOING_AWAY = 1001  # the server stops
CLOSE_POLICY = 1008  # a frame that is not one of this protocol's
CLOSE_UNSUPPORTED = 1003  # a binary frame
ACCESS_EXPIRED = 4401
REVOKED = 4403
TOO_SLOW = 4408
REPLACED = 4409
APP_TOO_OLD = 4426
UNAVAILABLE = 4503  # the device could not be checked now (its list unreadable): try again later
TOO_MANY = 4429

# A frame id: as an Idempotency-Key (api/server.py IDEMPOTENCY_KEY), so an app may use one for both.
FRAME_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
WATCH_NAME = FRAME_ID
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
RECV_BYTES = 65536  # bytes read from the socket per read (a buffer size, not a limit)
MINUTE = 60.0  # seconds of the frame budget's window
BAD_REQUEST = 400  # the lowest HTTP status that is not a success (protocol constant)
SWITCHING_PROTOCOLS = 101  # HTTP status of an accepted upgrade (protocol constant)
DEFLATE = "permessage-deflate"  # RFC 7692 extension name (protocol constant)


@dataclass(frozen=True)
class LiveSettings:
    """`[api] live_*` in config/bot.toml (each key's comment there says what it is)."""

    max_sockets: int
    max_sockets_per_device: int
    beat_seconds: Decimal
    silent_seconds: Decimal
    auth_recheck_seconds: Decimal
    read_workers: int
    fast_read_workers: int
    max_frame_bytes: int
    max_watches: int
    frames_per_minute: int
    send_timeout_seconds: Decimal
    fast_watch_paths: tuple[str, ...]
    fast_watch_seconds: Decimal
    watch_seconds: Decimal

    def fast(self, path: str) -> bool:
        """Whether the watched route `path` (its query left out) is one of `fast_watch_paths`."""
        return path.split("?", 1)[0] in self.fast_watch_paths

    def pace(self, path: str) -> float:
        """Seconds between two builds of the watched route `path`."""
        return float(self.fast_watch_seconds if self.fast(path) else self.watch_seconds)


@dataclass(frozen=True)
class Answer:
    """What a route answered: its status, its JSON body, and the Retry-After it set (seconds)."""

    status: int
    body: bytes
    retry_after: int | None = None


@dataclass(frozen=True)
class Closing:
    """Why the socket closes: a close code and its reason (a cause, never a secret)."""

    code: int
    reason: str


@dataclass(frozen=True)
class Peer:
    """What the handler knows about the socket's device once the upgrade was authorized.

    `call(method, target, key, body)` runs one route as the handler would; `authorize()` runs
    the handler's checks again with the upgrade's headers (None: still allowed);
    `readable(target)` / `writable(method, path)` say whether the socket serves a route;
    `slow(path)`: a write that waits for another process, so it runs on a
    thread of its own, one at a time;
    `yields`: it gives its place to an app's socket when every place is taken (the site's page,
    which only reads, while an app commands the bot over its socket)."""

    device: str
    access_expires_at: datetime | None
    call: Callable[[str, str, str | None, bytes | None], Answer]
    authorize: Callable[[], Closing | None]
    readable: Callable[[str], bool]
    writable: Callable[[str, str], bool]
    yields: bool = False
    slow: Callable[[str], bool] = lambda _path: False


class Registry:
    """The open sockets of one listener, for the caps and for closing a device's sockets."""

    def __init__(self, settings: LiveSettings) -> None:
        self._settings = settings
        self._lock = threading.Lock()
        self._open: list[Connection] = []  # oldest first

    def admit(self, connection: Connection) -> str | None:
        """Count `connection` in (None), or the cause it is refused: every socket is in use.
        Over the per-device cap the device's oldest socket is closed (4409) to make room; with
        every place taken, the oldest socket that yields is, for one that does not."""
        with self._lock:
            mine = [c for c in self._open if c.device == connection.device]
            while mine and len(mine) >= self._settings.max_sockets_per_device:
                oldest = mine.pop(0)
                self._open.remove(oldest)
                oldest.close_soon(Closing(REPLACED, "replaced by a newer socket of this device"))
            if len(self._open) >= self._settings.max_sockets and not connection.peer.yields:
                page = next((c for c in self._open if c.peer.yields), None)
                if page is not None:
                    self._open.remove(page)
                    page.close_soon(Closing(REPLACED, "its place went to an app's socket"))
            if len(self._open) >= self._settings.max_sockets:
                return "every live socket is in use; try again later"
            self._open.append(connection)
            return None

    def remove(self, connection: Connection) -> None:
        with self._lock:
            if connection in self._open:
                self._open.remove(connection)

    def close_device(self, device: str, closing: Closing) -> None:
        """Close every socket of `device` at once (its sign-out)."""
        with self._lock:
            gone = [c for c in self._open if c.device == device]
            self._open = [c for c in self._open if c.device != device]
        for connection in gone:
            connection.close_soon(closing)

    def count(self) -> int:
        with self._lock:
            return len(self._open)


@dataclass
class _Watch:
    name: str
    path: str
    sha256: str | None = None  # of the last answer sent (or the app's `have`)
    sent: Answer | None = None  # the last answer sent, kept to patch it (only with patches on)
    rev: int = 0
    built_at: datetime | None = None  # end of the last completed build, whatever its status
    due: float = 0.0  # monotonic time of the next build
    running: bool = False


def _sha(answer: Answer) -> str:
    return hashlib.sha256(str(answer.status).encode() + b"\n" + answer.body).hexdigest()


def _change(old: Answer | None, new: Answer) -> bytes | None:
    """What changed from `old` to `new` (api/livepatch.py), or None when the whole answer is to
    be sent: no answer to change, another status, or a change no shorter than the answer."""
    if old is None or old.status != new.status:
        return None
    change = livepatch.difference(json.loads(old.body), json.loads(new.body))
    text = json.dumps(change, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return text if change is not None and len(text) < len(new.body) else None


def _frame(head: dict[str, Any], body: bytes | None = None, key: str = "body") -> str:
    """One JSON frame; `body`, a route's JSON answer, goes in as it is under `key`."""
    text = json.dumps(head, ensure_ascii=False, separators=(",", ":"))
    if body is None:
        return text
    return f'{text[:-1]},"{key}":{body.decode("utf-8")}}}'


class Connection:
    """One open socket, run by `run` on the handler's thread until it closes."""

    def __init__(self, sock: socket.socket, protocol: ServerProtocol, peer: Peer,
                 settings: LiveSettings, clock: Callable[[], datetime], epoch: str,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self.sock = sock
        self.protocol = protocol
        self.peer = peer
        self.device = peer.device
        self.settings = settings
        self.clock = clock
        self.epoch = epoch
        self.monotonic = monotonic
        self._write_lock = threading.Lock()  # the protocol object and the socket's writes
        self._state_lock = threading.Lock()  # the watches
        self._watches: dict[str, _Watch] = {}
        self._patches = False  # whether the last watch frame asked for patches
        self._closing: Closing | None = None
        self._closed = False
        self._ended: str | None = None  # why the socket ended, for its one log line
        self._sent_frames = 0
        self._sent_bytes = 0
        self._frames: deque[float] = deque()
        self._waker_read, self._waker_write = socket.socketpair()
        self._pool = ThreadPoolExecutor(max_workers=settings.read_workers,
                                        thread_name_prefix="api-live")
        # The fast watches' own threads: a read that takes long (a past day's first build waits
        # for the one build lock) never holds back the status and the quotes.
        self._fast_pool = ThreadPoolExecutor(max_workers=settings.fast_read_workers,
                                             thread_name_prefix="api-live-fast")
        # The slow writes' one thread (started by the first): they hold back no read and no watch.
        self._slow_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="api-live-slow")

    # ------------------------------------------------------------ writing

    def _flush(self) -> None:
        """Send what the protocol has queued. The caller holds the write lock."""
        data = b"".join(self.protocol.data_to_send())
        if data:
            self.sock.sendall(data)
            self._sent_frames += 1
            self._sent_bytes += len(data)

    def _end(self, cause: str) -> None:
        """Keep the first cause of the socket's end."""
        self._ended = self._ended or cause

    def send_text(self, text: str) -> None:
        """Send one text frame; a write that cannot finish in time closes the socket."""
        with self._write_lock:
            if self._closed or self.protocol.state is not State.OPEN:
                return
            try:
                self.protocol.send_text(text.encode("utf-8"))
                self._flush()
            except (TimeoutError, OSError) as exc:
                self._end(f"bot: a frame of {len(text)} characters not sent ({type(exc).__name__})")
                self._closed = True
                self._wake()

    def close_soon(self, closing: Closing) -> None:
        """Ask the connection's thread to close with `closing` (from any thread)."""
        self._closing = self._closing or closing
        self._wake()

    def _wake(self) -> None:
        try:
            self._waker_write.send(b"\0")
        except OSError:
            pass

    def _authorize(self) -> Closing | None:
        """The device checked again (None: still allowed). A check that ran while the server
        ended the socket's token (a refresh, a sign-out) sees that change only as a token that
        is no longer the device's; the close the server asked for names the actual cause, so
        it wins."""
        refused = self.peer.authorize()
        return None if refused is None else (self._closing or refused)

    def _close(self, closing: Closing) -> None:
        self._end(f"bot closed {closing.code}: {closing.reason}")
        with self._write_lock:
            if not self._closed and self.protocol.state is State.OPEN:
                try:
                    self.protocol.send_close(closing.code, closing.reason)
                    self._flush()
                except (TimeoutError, OSError):
                    pass
            self._closed = True

    # ------------------------------------------------------------ the loop

    def run(self) -> None:
        self.sock.settimeout(float(self.settings.send_timeout_seconds))
        now = self.monotonic()
        started = heard = now
        next_beat = now + float(self.settings.beat_seconds)
        next_check = now + float(self.settings.auth_recheck_seconds)
        self.send_text(_frame({
            "type": "hello", "protocol": PROTOCOL, "epoch": self.epoch,
            "server_now": contract.format_time(self.clock()),
            "access_expires_at": (None if self.peer.access_expires_at is None
                                  else contract.format_time(self.peer.access_expires_at)),
            "beat_seconds": format(self.settings.beat_seconds, "f"),
            "silent_seconds": format(self.settings.silent_seconds, "f"), "patches": True}))
        try:
            while not self._closed:
                if self._closing is not None:
                    self._close(self._closing)
                    break
                now = self.monotonic()
                expires = self.peer.access_expires_at
                if expires is not None and self.clock() >= expires:
                    self._close(Closing(ACCESS_EXPIRED, "the access token has expired; renew it "
                                        "and open a new socket"))
                    break
                if now - heard > float(self.settings.silent_seconds):
                    self._close(Closing(TOO_SLOW, "nothing heard from the app"))
                    break
                if now >= next_check:
                    next_check = now + float(self.settings.auth_recheck_seconds)
                    refused = self._authorize()
                    if refused is not None:
                        self._close(refused)
                        break
                if now >= next_beat:
                    next_beat = now + float(self.settings.beat_seconds)
                    self._beat()
                self._start_due_builds(now)
                wait = max(0.0, min([next_beat, next_check, self._next_due()]) - now)
                readable, _, _ = select.select([self.sock, self._waker_read], [], [], wait)
                if self._waker_read in readable:
                    self._waker_read.recv(RECV_BYTES)
                if self.sock in readable:
                    if not self._receive():
                        break
                    heard = self.monotonic()
        finally:
            self._closed = True
            opened = self.monotonic() - started
            deflate = any(e.name == DEFLATE for e in self.protocol.extensions)
            sys.stderr.write(f"api live: socket of {self.device!r} ended after {opened:.1f} s: "
                             f"{self._ended or 'unknown'}; deflate={deflate}, "
                             f"{self._sent_frames} writes, {self._sent_bytes} bytes sent\n")
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._fast_pool.shutdown(wait=False, cancel_futures=True)
            self._slow_pool.shutdown(wait=False, cancel_futures=True)
            self._waker_read.close()
            self._waker_write.close()

    def _receive(self) -> bool:
        """Read what arrived and handle each frame; False once the socket is done."""
        try:
            data = self.sock.recv(RECV_BYTES)
        except (TimeoutError, OSError) as exc:
            self._end(f"read failed ({type(exc).__name__})")
            return False
        with self._write_lock:
            if data:
                self.protocol.receive_data(data)
            else:
                self.protocol.receive_eof()
            events = self.protocol.events_received()
            try:
                self._flush()  # pongs and the close handshake the protocol answers by itself
            except (TimeoutError, OSError) as exc:
                self._end(f"bot: an answer to the app not sent ({type(exc).__name__})")
                return False
            if not data:
                self._end("app: connection ended without a close frame")
        for frame in events:
            if frame.opcode is Opcode.TEXT:
                closing = self._handle(frame.data)
                if closing is not None:
                    self._close(closing)
                    return False
            elif frame.opcode is Opcode.BINARY:
                self._close(Closing(CLOSE_UNSUPPORTED, "only text frames are read"))
                return False
        received = self.protocol.close_rcvd
        if self.protocol.state is not State.OPEN and received is not None:
            self._end(f"app closed {received.code}: {received.reason}")
        return self.protocol.state is State.OPEN

    # ------------------------------------------------------------ frames from the app

    def _handle(self, data: bytes) -> Closing | None:
        """One text frame from the app; a Closing when the socket must close."""
        now = self.monotonic()
        self._frames.append(now)
        while self._frames and now - self._frames[0] >= MINUTE:
            self._frames.popleft()
        if len(self._frames) > self.settings.frames_per_minute:
            return Closing(TOO_MANY, "more frames than this socket may send per minute")
        try:
            raw = contract.parse_json(data)
        except ContractError as exc:
            return Closing(CLOSE_POLICY, safe_cause(exc))
        if not isinstance(raw, dict) or not isinstance(raw.get("type"), str):
            return Closing(CLOSE_POLICY, "a frame is a JSON object with a string type")
        frame_id = raw.get("id")
        if not isinstance(frame_id, str) or not FRAME_ID.match(frame_id):
            return Closing(CLOSE_POLICY, "a frame needs an id of 1-128 characters from "
                           "A-Z a-z 0-9 . _ : -")
        kind = raw["type"]
        try:
            if kind == "request":
                return self._request(contract.from_jsonable(contract.LiveRequestV1, raw))
            if kind == "watch":
                self._watch(contract.from_jsonable(contract.LiveWatchV1, raw))
                return None
        except ContractError as exc:
            self._reply(frame_id, Answer(400, _error("bad_request", safe_cause(exc))))
            return None
        self._reply(frame_id, Answer(400, _error("bad_request", f"unknown frame type {kind!r}")))
        return None

    def _failed(self, what: str, path: str, answer: Answer) -> None:
        """Log an answer that is not a success, which the app shows as a card that could not
        update: its route, status and error code (the error's cause is the route's own text)."""
        if answer.status < BAD_REQUEST:
            return
        try:
            error = json.loads(answer.body)
            code = f"{error.get('error')}: {error.get('cause')}"
        except (ValueError, AttributeError):
            code = "no error body"
        sys.stderr.write(f"api live: {what} {path} of {self.device!r} answered "
                         f"{answer.status} ({code})\n")

    def _reply(self, frame_id: str, answer: Answer) -> None:
        self.send_text(_frame({"type": "reply", "id": frame_id, "status": answer.status,
                               "retry_after_seconds": answer.retry_after}, answer.body))

    def _request(self, request: contract.LiveRequestV1) -> Closing | None:
        body = (None if request.body is None
                else json.dumps(request.body.value, ensure_ascii=False).encode("utf-8"))
        if request.method is LiveMethod.GET:
            if body is not None or not self.peer.readable(request.path):
                self._reply(request.id, Answer(404, _error(
                    "not_found", f"GET {request.path} is not served on the live socket")))
                return None
            self._pool.submit(self._read, request.id, request.path, request.key)
            return None
        route = request.path.split("?", 1)[0]
        if not self.peer.writable(request.method.value, route):
            self._reply(request.id, Answer(404, _error(
                "not_found", f"{request.method.value} {route} is not served on the live socket")))
            return None
        refused = self._authorize()  # every command is checked at the moment it arrives
        if refused is not None:
            return refused
        if self.peer.slow(route):
            self._slow_pool.submit(self._write_slowly, request, body)
        else:
            self._write(request, body)
        return None

    def _write(self, request: contract.LiveRequestV1, body: bytes | None) -> None:
        self._reply(request.id, self.peer.call(request.method.value, request.path, request.key,
                                               b"{}" if body is None else body))

    def _write_slowly(self, request: contract.LiveRequestV1, body: bytes | None) -> None:
        try:
            self._write(request, body)
        except Exception as exc:  # noqa: BLE001 - the page hears of it, never silent
            answer = Answer(500, _error("internal", type(exc).__name__))
            self._failed("write", request.path, answer)
            self._reply(request.id, answer)

    def _read(self, frame_id: str, path: str, key: str | None) -> None:
        answer = self.peer.call(LiveMethod.GET.value, path, key, None)
        self._failed("read", path, answer)
        self._reply(frame_id, answer)

    def _watch(self, frame: contract.LiveWatchV1) -> None:
        names = [w.watch for w in frame.watches]
        cause = None
        if len(frame.watches) > self.settings.max_watches:
            cause = f"at most {self.settings.max_watches} watches"
        elif len(set(names)) != len(names):
            cause = "a watch name is used twice"
        else:
            for item in frame.watches:
                if not WATCH_NAME.match(item.watch):
                    cause = f"watch name {item.watch!r} is not 1-128 of A-Z a-z 0-9 . _ : -"
                elif not self.peer.readable(item.path):
                    cause = f"GET {item.path} cannot be watched"
                elif item.have is not None and not SHA256_HEX.match(item.have.sha256):
                    cause = "have.sha256 must be 64 lowercase hex digits"
                if cause is not None:
                    break
        if cause is not None:
            self._reply(frame.id, Answer(400, _error("bad_request", cause)))
            return
        now = self.monotonic()
        with self._state_lock:
            kept: dict[str, _Watch] = {}
            for item in frame.watches:
                old = self._watches.get(item.watch)
                if old is not None and old.path == item.path:
                    kept[item.watch] = old
                    continue
                watch = _Watch(item.watch, item.path, due=now)
                if item.have is not None and item.have.epoch == self.epoch:
                    watch.sha256 = item.have.sha256
                kept[item.watch] = watch
            self._watches = kept
            self._patches = frame.patches
            if not frame.patches:
                for watch in kept.values():
                    watch.sent = None  # nothing is patched, so no answer is kept
        self._reply(frame.id, Answer(200, b"{}"))
        self._wake()

    # ------------------------------------------------------------ watches and beats

    def _next_due(self) -> float:
        with self._state_lock:
            dues = [w.due for w in self._watches.values() if not w.running]
        return min(dues, default=self.monotonic() + float(self.settings.beat_seconds))

    def _start_due_builds(self, now: float) -> None:
        with self._state_lock:
            due = [w for w in self._watches.values() if not w.running and w.due <= now]
            for watch in due:
                watch.running = True
        for watch in due:
            pool = self._fast_pool if self.settings.fast(watch.path) else self._pool
            pool.submit(self._build, watch)

    def _build(self, watch: _Watch) -> None:
        try:
            answer = self.peer.call(LiveMethod.GET.value, watch.path, None, None)
        except Exception as exc:  # noqa: BLE001 - a failed build is sent, never silent
            answer = Answer(500, _error("internal", type(exc).__name__))
        digest = _sha(answer)
        with self._state_lock:
            watch.built_at = self.clock()
            watch.due = self.monotonic() + self.settings.pace(watch.path)
            if self._watches.get(watch.name) is not watch:
                return  # dropped from the watch set while it was being built
            changed = digest != watch.sha256
            base, before = watch.sha256, watch.sent  # `sent` is None while patches are off
            if changed:
                watch.sha256 = digest
                watch.sent = answer if self._patches else None
                watch.rev += 1
            head = {"type": "doc", "watch": watch.name, "rev": watch.rev,
                    "status": answer.status, "built_at": contract.format_time(watch.built_at),
                    "sha256": digest}
        if changed:
            self._failed("build", watch.path, answer)
            change = _change(before, answer)
            if change is None:
                self.send_text(_frame(head, answer.body))
            else:
                self.send_text(_frame({**head, "type": "patch", "base": base}, change, "change"))
        with self._state_lock:
            watch.running = False  # only now: the next answer is sent after this one, its base
        self._wake()  # the loop's next wait depends on this watch's new due time

    def _beat(self) -> None:
        with self._state_lock:
            fresh = [{"watch": w.name, "built_at": contract.format_time(w.built_at)}
                     for w in self._watches.values() if w.built_at is not None]
        self.send_text(_frame({"type": "beat", "server_now": contract.format_time(self.clock()),
                               "fresh": fresh}))
        with self._write_lock:
            if not self._closed and self.protocol.state is State.OPEN:
                try:
                    self.protocol.send_ping(secrets.token_bytes(4))
                    self._flush()
                except (TimeoutError, OSError) as exc:
                    self._end(f"bot: a ping not sent ({type(exc).__name__})")
                    self._closed = True


def _error(error: str, cause: str) -> bytes:
    return contract.dumps(contract.ErrorV1(error, cause)).encode("utf-8")


def handshake(path: str, headers: list[tuple[str, str]],
              max_frame_bytes: int) -> tuple[bytes, ServerProtocol] | None:
    """The 101 answer to a WebSocket upgrade request (`path` and its headers, already read by the
    HTTP handler) and the protocol object that frames the socket from then on; None when the
    request is not a valid upgrade (RFC 6455). One protocol object checks the request and writes
    the 101 (its parser expects an HTTP request); a second, open from the start, frames the
    socket with the extensions the first agreed.

    permessage-deflate (RFC 7692) is agreed when the app offers it (Apple's URLSession
    WebSocket does): a whole day's documents are JSON of a few MB that deflates about tenfold,
    and sent raw over a slow link one took longer than `send_timeout_seconds`, so the socket
    closed under the app's reads."""
    checker = ServerProtocol(extensions=[ServerPerMessageDeflateFactory()])
    response = checker.accept(Request(path, Headers(headers)))
    if response.status_code != SWITCHING_PROTOCOLS:
        return None
    checker.send_response(response)
    framer = ServerProtocol(state=State.OPEN, max_size=max_frame_bytes)
    framer.extensions = checker.extensions
    return b"".join(checker.data_to_send()), framer


def new_epoch() -> str:
    """A fresh id for one API process: clients learn from it that every rev restarted."""
    return secrets.token_hex(8)
