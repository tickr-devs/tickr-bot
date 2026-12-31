"""The bots' side of tickr-feed on one loopback port: Massive's stream protocol on `[massive]
stream_path`, and its REST reads passed through on every path `[massive] rest_paths` names.

A bot proves itself with its own token where it would give Massive's key: in the stream's `auth`
message, in the REST `Authorization` header. The token goes no further, and Massive's key goes
only to Massive.
"""

from __future__ import annotations

import hmac
import http
import json
import logging
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response
from websockets.sync.server import Server, ServerConnection, serve

from tickr.feedshare.config import FeedConfig, secret
from tickr.feedshare.hub import Client, Hub, frame, status

BEARER = "Bearer "
Opener = Callable[[urllib.request.Request, int], Any]

log = logging.getLogger(__name__)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 3xx answer is passed on, never followed: urllib would resend the key to whatever host
    the Location names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


def _open(request: urllib.request.Request, timeout: int) -> Any:
    return _OPENER.open(request, timeout=timeout)


def _answer(code: int, body: bytes, content_type: str = "application/json") -> Response:
    headers = Headers([("Content-Type", content_type), ("Content-Length", str(len(body))),
                       ("Connection", "close")])
    try:
        reason = http.HTTPStatus(code).phrase
    except ValueError:
        reason = "Unknown"
    return Response(code, reason, headers, body)


def _error(code: http.HTTPStatus, cause: str) -> Response:
    return _answer(code, json.dumps({"status": "ERROR", "error": cause}).encode())


class FeedServer:
    """Checks tokens, runs the stream connections and passes REST reads through."""

    def __init__(self, cfg: FeedConfig, hub: Hub, tokens: Mapping[str, str],
                 opener: Opener = _open) -> None:
        self.cfg = cfg
        self.hub = hub
        self.tokens = dict(tokens)
        self.opener = opener
        self._rest = threading.BoundedSemaphore(cfg.massive.max_concurrent_rest)

    def bind(self, port: int | None = None) -> Server:
        """The listening server. No compression: the proxy is on this host, and compressing the
        market once per bot would cost processor time the bot needs."""
        s = self.cfg.server
        return serve(self.stream, s.listen_host, s.listen_port if port is None else port,
                     process_request=self.request, compression=None, server_header=None,
                     max_size=s.max_request_bytes, open_timeout=s.auth_timeout_seconds)

    def bot(self, token: Any) -> str | None:
        """The bot a token belongs to; every token is compared, whichever matches."""
        given = token.encode() if isinstance(token, str) else b""
        found = None
        for name, value in self.tokens.items():
            if hmac.compare_digest(given, value.encode()):
                found = name
        return found

    # --- REST ----------------------------------------------------------------------------------

    def request(self, ws: ServerConnection, request: Request) -> Response | None:
        """Answers a REST read; None lets a stream connection open."""
        if "Upgrade" in request.headers:
            if request.path == self.cfg.massive.stream_path:
                return None
            return _error(http.HTTPStatus.NOT_FOUND, "no such stream")
        given = request.headers.get_all("Authorization")
        name = self.bot(given[0].removeprefix(BEARER)) if len(given) == 1 \
            and given[0].startswith(BEARER) else None
        if name is None:
            return _error(http.HTTPStatus.UNAUTHORIZED, "unknown token")
        path = urllib.parse.unquote(request.path.partition("?")[0])
        if not path.startswith(self.cfg.massive.rest_paths) or ".." in path or "//" in path:
            return _error(http.HTTPStatus.NOT_FOUND, "not carried by the shared feed")
        with self._rest:
            return self._pass_through(name, request.path)

    def _pass_through(self, name: str, target: str) -> Response:
        m = self.cfg.massive
        read = urllib.request.Request(
            f"https://{m.api_host}{target}", method="GET",
            headers={"Authorization": BEARER + secret(m.api_key_variable)})
        try:
            try:
                with self.opener(read, m.rest_timeout_seconds) as got:
                    code, body, kind = got.status, got.read(), got.headers.get("Content-Type")
            except urllib.error.HTTPError as exc:
                with exc:
                    code, body, kind = exc.code, exc.read(), exc.headers.get("Content-Type")
        except OSError as exc:  # URLError and timeouts are OSErrors
            log.warning("feed: a REST read for %s failed (%s)", name, type(exc).__name__)
            return _error(http.HTTPStatus.BAD_GATEWAY, "Massive did not answer")
        # A next-page link names Massive's host; the bot follows one only to its own api_host.
        body = body.replace(f"https://{m.api_host}/".encode(),
                            f"https://{self.cfg.server.public_host}/".encode())
        return _answer(code, body, kind or "application/json")

    # --- the stream ----------------------------------------------------------------------------

    def stream(self, ws: ServerConnection) -> None:
        client: Client | None = None
        try:
            ws.send(frame([status("connected", "Connected Successfully")]))
            asked = self._message(ws.recv(timeout=self.cfg.server.auth_timeout_seconds))
            name = self.bot(asked[1]) if asked is not None and asked[0] == "auth" else None
            if name is None:
                ws.send(frame([status("auth_failed", "authentication failed")]))
                return
            client = self.hub.join(name, ws)
            for raw in ws:
                asked = self._message(raw)
                if asked is None or asked[0] not in ("subscribe", "unsubscribe"):
                    log.warning("feed: %s sent an unreadable request", name)
                    return
                params = [p.strip() for p in asked[1].split(",") if p.strip()]
                if asked[0] == "subscribe":
                    if not self.hub.subscribe(client, params):
                        log.warning("feed: %s subscribed before it was logged in", name)
                        return
                else:
                    self.hub.unsubscribe(client, params)
        except (TimeoutError, ConnectionClosed):
            pass  # no token in time, or the bot is gone
        finally:
            if client is not None:
                self.hub.leave(client)

    @staticmethod
    def _message(raw: str | bytes) -> tuple[str, str] | None:
        """(action, params) of one request, None when it is not one."""
        try:
            message = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(message, dict):
            return None
        action, params = message.get("action"), message.get("params")
        return (action, params) if isinstance(action, str) and isinstance(params, str) else None
