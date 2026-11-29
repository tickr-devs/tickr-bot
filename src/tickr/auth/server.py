"""tickr-auth's HTTP service: loopback only, behind the same HTTPS proxy as the bot API, at
`[server] path_prefix` of api.tickr.bot. stdlib http.server, JSON in and out.

Routes (POST, `Content-Type: application/json`, body at most `[server] max_body_bytes`):
- `<prefix>/passkey/challenge` `{}` -> `{challenge, rp_id, timeout_ms, user_verification}`
- `<prefix>/passkey/sign-in` `{credential, client}` -> `{grant, expires_in, email}`: the
  60-second grant the app trades at the bot's POST /session.
Both answer 404 while `[passkey] enabled` is false.

Refusals are `{"error": code}` with one public code: `passkey_refused` (401) for every failed
check, `rate_limited` (429, Retry-After), `busy` (503), `bad_request` (400), `misdirected` (421),
`too_large` (413), `not_found` (404). The cause is journaled in the store, never sent.

Bounds: at most `[server] max_concurrent_requests` at once (one more gets 503 at once), a
per-request socket timeout, a body cap, and three sliding-window budgets: failed sign-ins per
client address and per account, and challenges per address (tickr.api.authlimit, the client
address from the trusted proxy's X-Forwarded-For).
"""

from __future__ import annotations

import json
import sys
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from tickr.api import authlimit
from tickr.auth import passkey
from tickr.auth.config import AuthConfig
from tickr.auth.grant import Signer
from tickr.auth.store import Refusal, Store

JSON = "application/json"
STATUS = {passkey.REFUSED: HTTPStatus.UNAUTHORIZED, passkey.LIMITED: HTTPStatus.TOO_MANY_REQUESTS,
          passkey.BUSY: HTTPStatus.SERVICE_UNAVAILABLE}


@dataclass
class Service:
    cfg: AuthConfig
    store: Store
    signer: Signer
    address_failures: authlimit.AuthLimiter
    account_failures: authlimit.AuthLimiter
    address_challenges: authlimit.AuthLimiter
    slots: threading.BoundedSemaphore

    @classmethod
    def build(cls, cfg: AuthConfig, store: Store, signer: Signer) -> Service:
        lim = cfg.limits

        def limiter(count: int) -> authlimit.AuthLimiter:
            return authlimit.AuthLimiter(count, lim.window_seconds, lim.max_tracked)

        return cls(cfg, store, signer, limiter(lim.failures_per_address),
                   limiter(lim.failures_per_account), limiter(lim.challenges_per_address),
                   threading.BoundedSemaphore(cfg.server.max_concurrent_requests))


class Answer(Exception):
    def __init__(self, status: HTTPStatus, body: dict[str, Any],
                 retry_after: int | None = None) -> None:
        super().__init__(body.get("error", ""))
        self.status, self.body, self.retry_after = status, body, retry_after


def handler(service: Service) -> type[BaseHTTPRequestHandler]:
    cfg = service.cfg
    prefix = cfg.server.path_prefix

    class Handler(BaseHTTPRequestHandler):
        server_version = "tickr-auth"
        sys_version = ""
        timeout = cfg.server.request_timeout_seconds

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # no request lines (they hold addresses); events go to the journal

        def do_GET(self) -> None:  # noqa: N802
            self._answer(Answer(HTTPStatus.NOT_FOUND, {"error": "not_found"}))

        def do_POST(self) -> None:  # noqa: N802
            if not service.slots.acquire(blocking=False):
                self._answer(Answer(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "busy"}))
                return
            try:
                self._answer(self._route())
            finally:
                service.slots.release()

        def _route(self) -> Answer:
            try:
                return self._handle()
            except Answer as answer:
                return answer

        def _handle(self) -> Answer:
            if self.headers.get("Host") not in cfg.server.hosts:
                raise Answer(HTTPStatus.MISDIRECTED_REQUEST, {"error": "misdirected"})
            routes = {f"{prefix}/passkey/challenge": self._challenge,
                      f"{prefix}/passkey/sign-in": self._sign_in}
            route = routes.get(self.path)
            if route is None or not cfg.passkey.enabled:
                raise Answer(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            body = self._body()
            try:
                address = authlimit.client_key(
                    self.client_address[0], self.headers.get_all(authlimit.FORWARDED_FOR) or [],
                    cfg.server.trusted_proxy, cfg.limits.ipv6_prefix_length)
            except (authlimit.BadForwardedFor, ValueError):
                raise Answer(HTTPStatus.BAD_REQUEST, {"error": "bad_request"}) from None
            return route(body, address)

        def _body(self) -> dict[str, Any]:
            if self.headers.get_content_type() != JSON:
                raise Answer(HTTPStatus.BAD_REQUEST, {"error": "bad_request"})
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                raise Answer(HTTPStatus.LENGTH_REQUIRED, {"error": "bad_request"}) from None
            if length < 0 or length > cfg.server.max_body_bytes:
                raise Answer(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "too_large"})
            try:
                value = json.loads(self.rfile.read(length))
            except (ValueError, UnicodeDecodeError):
                raise Answer(HTTPStatus.BAD_REQUEST, {"error": "bad_request"}) from None
            if not isinstance(value, dict):
                raise Answer(HTTPStatus.BAD_REQUEST, {"error": "bad_request"})
            return value

        def _challenge(self, body: dict[str, Any], address: str) -> Answer:
            if body:
                raise Answer(HTTPStatus.BAD_REQUEST, {"error": "bad_request"})
            held = service.address_challenges.acquire(address)
            if held is not None:
                raise Answer(HTTPStatus.TOO_MANY_REQUESTS, {"error": passkey.LIMITED},
                             held.retry_after)
            service.address_challenges.release(address, failed=True)  # every one counts
            try:
                return Answer(HTTPStatus.OK, passkey.challenge(service.store, cfg.passkey))
            except Refusal as refusal:
                raise Answer(STATUS[refusal.code], {"error": refusal.code}) from None

        def _sign_in(self, body: dict[str, Any], address: str) -> Answer:
            if set(body) != {"credential", "client"} \
                    or body["client"] not in cfg.grant.clients:
                raise Answer(HTTPStatus.BAD_REQUEST, {"error": "bad_request"})
            held = service.address_failures.acquire(address)
            if held is not None:
                raise Answer(HTTPStatus.TOO_MANY_REQUESTS, {"error": passkey.LIMITED},
                             held.retry_after)
            failed = True
            try:
                signed = passkey.sign_in(service.store, cfg.passkey, body["credential"],
                                         account_allowed=self._account_budget)
                grant, lifetime = service.signer.grant(signed.account.id, body["client"],
                                                      datetime.now(UTC))
                failed = False
            except Refusal as refusal:
                if refusal.account_id is not None and refusal.code == passkey.REFUSED:
                    self._account_failed(refusal.account_id)
                raise Answer(STATUS[refusal.code], {"error": refusal.code}) from None
            finally:
                service.address_failures.release(address, failed)
            return Answer(HTTPStatus.OK, {"grant": grant, "expires_in": lifetime,
                                          "email": signed.account.email})

        def _account_budget(self, account_id: str) -> bool:
            held = service.account_failures.acquire(account_id)
            if held is not None:
                return False
            service.account_failures.release(account_id, failed=False)
            return True

        def _account_failed(self, account_id: str) -> None:
            if service.account_failures.acquire(account_id) is None:
                service.account_failures.release(account_id, failed=True)

        def _answer(self, answer: Answer) -> None:
            data = json.dumps(answer.body, separators=(",", ":")).encode("utf-8")
            self.send_response(answer.status)
            self.send_header("Content-Type", JSON)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if answer.retry_after is not None:
                self.send_header("Retry-After", str(answer.retry_after))
            self.end_headers()
            self.wfile.write(data)

    return Handler


def serve(service: Service) -> None:
    httpd = ThreadingHTTPServer((service.cfg.server.listen_host, service.cfg.server.listen_port),
                                handler(service))
    httpd.daemon_threads = True
    where = f"{service.cfg.server.listen_host}:{service.cfg.server.listen_port}"
    print(f"tickr-auth listening on {where}", file=sys.stderr)
    httpd.serve_forever()
