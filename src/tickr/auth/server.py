"""tickr-auth's HTTP service: loopback only, behind the same HTTPS proxy as the bot API, at
`[server] path_prefix` of api.tickr.bot. stdlib http.server, JSON in and out.

Routes (POST, `Content-Type: application/json`, body at most `[server] max_body_bytes`):
`config.ROUTES`, listed with their bodies in docs/auth.md. A request with the site's Origin may
call only `[server] site_routes` and ask only for `[server] site_purposes` (default deny).

Refusals are `{"error": code}` with one public code: `passkey_refused` (401) for every failed
check, `rate_limited` (429, Retry-After), `busy` (503), `bad_request` (400), `misdirected` (421),
`too_large` (413), `not_found` (404), `forbidden_origin` (403). The cause is journaled in the
store, never sent.

Bounds: at most `[server] max_concurrent_requests` at once (one more gets 503 at once), a
per-request socket timeout, a body cap, and three sliding-window budgets: failed sign-ins per
client address and per account, and challenges per address (tickr.api.authlimit, the client
address from the trusted proxy's X-Forwarded-For).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from tickr.api import authlimit, useragent
from tickr.auth import (
    accountsetup,
    flows,
    grant,
    invite,
    keygrant,
    mail,
    mailtext,
    ownfactors,
    passkey,
    recovery,
    recoverycodes,
    removal,
    reset,
    selfrecovery,
)
from tickr.auth.config import POSTED, AuthConfig
from tickr.auth.grant import Signer
from tickr.auth.notices import Notifier
from tickr.auth.passkey import ADMIN
from tickr.auth.password import HashBusy
from tickr.auth.revoker import Revoker, as_sent
from tickr.auth.store import SECONDS_PER_DAY, Account, Ceremony, Refusal, Store

JSON = "application/json"
BEARER = "Bearer "  # the scheme of the token a bot fetches its events with
# A grant is refused while a revoke of its account waits to reach the trading API.
REVOCATION_PENDING = "revocation_pending"
# A right sign-in of an account that has not set up all its factors yet (store.setup_required).
SETUP_REQUIRED = "setup_required"
NO_BOT = "no_bot"  # the credentials are right, and the account has no bot to sign in to
STATUS = {passkey.REFUSED: HTTPStatus.UNAUTHORIZED,
          flows.PASSWORD_REFUSED: HTTPStatus.UNAUTHORIZED,
          flows.CODE_REFUSED: HTTPStatus.UNAUTHORIZED,
          passkey.LIMITED: HTTPStatus.TOO_MANY_REQUESTS,
          passkey.BUSY: HTTPStatus.SERVICE_UNAVAILABLE,
          REVOCATION_PENDING: HTTPStatus.SERVICE_UNAVAILABLE,
          SETUP_REQUIRED: HTTPStatus.FORBIDDEN,
          invite.INVITE_REFUSED: HTTPStatus.UNAUTHORIZED,
          accountsetup.SETUP_REFUSED: HTTPStatus.UNAUTHORIZED,
          reset.RESET_REFUSED: HTTPStatus.UNAUTHORIZED,
          selfrecovery.RECOVERY_REFUSED: HTTPStatus.UNAUTHORIZED,
          invite.ACCOUNT_EXISTS: HTTPStatus.CONFLICT,
          invite.NO_MEMBER: HTTPStatus.NOT_FOUND,
          invite.HAS_BOT: HTTPStatus.CONFLICT,
          removal.UNDER_WAY: HTTPStatus.CONFLICT,
          removal.WATCH_REFUSED: HTTPStatus.UNAUTHORIZED,
          ownfactors.READ_REFUSED: HTTPStatus.UNAUTHORIZED,
          ownfactors.NO_PASSKEY: HTTPStatus.NOT_FOUND,
          ownfactors.LAST_PASSKEY: HTTPStatus.CONFLICT,
          NO_BOT: HTTPStatus.FORBIDDEN}
# Each factor has its own per-account failure budget, so failures of one (wrong passwords sent
# with the owner's address) can never block another (the owner's passkey).
FACTORS = ("passkey", "password", "totp")
# Refusals that count as a failed credential check against the address and account budgets.
FAILED_CHECKS = frozenset({passkey.REFUSED, flows.PASSWORD_REFUSED, flows.CODE_REFUSED,
                           invite.INVITE_REFUSED, accountsetup.SETUP_REFUSED,
                           reset.RESET_REFUSED, selfrecovery.RECOVERY_REFUSED,
                           removal.WATCH_REFUSED})
BINDING_BYTES = 32  # a Live binding is base64url (no padding) of one SHA-256 digest


@dataclass
class Service:
    cfg: AuthConfig
    store: Store
    signer: Signer
    address_failures: authlimit.AuthLimiter
    account_failures: dict[str, authlimit.AuthLimiter]  # one budget per factor (FACTORS)
    address_challenges: authlimit.AuthLimiter
    slots: threading.BoundedSemaphore
    factors: flows.Factors | None = None
    notifier: Notifier | None = None  # tells the trading API of recoveries
    revoker: Revoker | None = None  # delivers revoke events; woken after a change made here
    mails: mail.Mails | None = None  # the outbox of link mails; None while [email] is off
    codes: recoverycodes.RecoveryCodes | None = None  # None while [recovery] is off
    pruned_at: float = 0.0
    prune_lock: threading.Lock = field(default_factory=threading.Lock)

    def wake_notifier(self) -> None:
        if self.notifier is not None:
            self.notifier.wake()

    def wake_revoker(self) -> None:
        if self.revoker is not None:
            self.revoker.wake()

    def maybe_prune(self) -> None:
        """Delete journal lines older than `[store] journal_days`, at most once a day."""
        now = time.time()
        with self.prune_lock:
            if now - self.pruned_at < SECONDS_PER_DAY:
                return
            self.pruned_at = now
        with self.store.ceremony() as work:
            work.prune_journal(datetime.now(UTC), self.cfg.store.journal_days)

    @classmethod
    def build(cls, cfg: AuthConfig, store: Store, signer: Signer,
              factors: flows.Factors | None = None) -> Service:
        lim = cfg.limits

        def limiter(count: int) -> authlimit.AuthLimiter:
            return authlimit.AuthLimiter(count, lim.window_seconds, lim.max_tracked)

        return cls(cfg, store, signer, limiter(lim.failures_per_address),
                   {factor: limiter(lim.failures_per_account) for factor in FACTORS},
                   limiter(lim.challenges_per_address),
                   threading.BoundedSemaphore(cfg.server.max_concurrent_requests), factors)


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

        _cors: dict[str, str] = {}  # noqa: RUF012 - replaced per request, never mutated
        _from_site = False  # the request carries the site's Origin (checked in _origin)

        def do_GET(self) -> None:  # noqa: N802
            self._cors = {}
            self._answer(Answer(HTTPStatus.NOT_FOUND, {"error": "not_found"}))

        def do_OPTIONS(self) -> None:  # noqa: N802
            """A CORS preflight from the site (while web sign-in is on) to a route here: 204,
            nothing read or changed. The ceremonies use no cookie, so no credentials are
            allowed. Anything else 404."""
            self._cors = {}
            if (cfg.grant.web_enabled and self.headers.get("Origin") == cfg.server.site_origin
                    and self.headers.get("Access-Control-Request-Method") == "POST"
                    and self.headers.get("Host") in cfg.server.hosts
                    and self._site_route()):
                self._cors = {"Access-Control-Allow-Origin": cfg.server.site_origin,
                              "Access-Control-Allow-Methods": "POST",
                              "Access-Control-Allow-Headers": "Content-Type",
                              "Access-Control-Max-Age": str(cfg.server.cors_max_age_seconds),
                              "Vary": "Origin"}
                self.send_response(HTTPStatus.NO_CONTENT)
                for name, value in self._cors.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._answer(Answer(HTTPStatus.NOT_FOUND, {"error": "not_found"}))

        def _origin(self) -> None:
            """A request with an Origin is the site's or refused: the apps send none."""
            self._cors, self._from_site = {}, False
            origin = self.headers.get("Origin")
            if origin is None:
                return
            if not (cfg.grant.web_enabled and origin == cfg.server.site_origin):
                raise Answer(HTTPStatus.FORBIDDEN, {"error": "forbidden_origin"})
            self._cors = {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}
            self._from_site = True

        def _site_route(self) -> bool:
            """Whether the path is one of `[server] site_routes` (default deny for the site)."""
            return (self.path.startswith(prefix)
                    and self.path[len(prefix):] in cfg.server.site_routes)

        def _client_ok(self, client: object) -> bool:
            """A sign-in from the site may name only a site client, one without an Origin only an
            app client. This does not prove which program asked (see docs/auth.md); it keeps an
            honest page and an honest app from starting each other's ceremony."""
            allowed = cfg.grant.web_clients if self._from_site else cfg.grant.clients
            return isinstance(client, str) and client in allowed

        def do_POST(self) -> None:  # noqa: N802
            # The body is read before a slot is taken, so connections that stall while sending
            # (each bounded by the socket timeout) never hold the slots that do the work.
            try:
                self._origin()
                self._payload = self._body()
            except Answer as answer:
                self._answer(answer)
                return
            if not service.slots.acquire(blocking=False):
                self._answer(Answer(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "busy"}))
                return
            try:
                service.maybe_prune()
                self._answer(self._route())
            finally:
                service.slots.release()

        def _route(self) -> Answer:
            try:
                return self._handle()
            except Answer as answer:
                return answer
            except Exception as exc:  # noqa: BLE001 - e.g. a store locked past its timeout
                print(f"tickr-auth: request failed ({type(exc).__name__})", file=sys.stderr)
                return Answer(HTTPStatus.SERVICE_UNAVAILABLE, {"error": passkey.BUSY})

        def _handle(self) -> Answer:
            if self.headers.get("Host") not in cfg.server.hosts:
                raise Answer(HTTPStatus.MISDIRECTED_REQUEST, {"error": "misdirected"})
            routes = self._routes()
            found = routes.get(self.path[len(prefix):]) if self.path.startswith(prefix) else None
            if found is None or not found[0]:
                raise Answer(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            if self._from_site and not self._site_route():
                raise Answer(HTTPStatus.FORBIDDEN, {"error": "forbidden_origin"})
            body = self._payload
            try:
                address = authlimit.client_key(
                    self.client_address[0], self.headers.get_all(authlimit.FORWARDED_FOR) or [],
                    cfg.server.trusted_proxy, cfg.limits.ipv6_prefix_length)
            except (authlimit.BadForwardedFor, ValueError):
                raise Answer(HTTPStatus.BAD_REQUEST, {"error": "bad_request"}) from None
            return found[1](body, address)

        def _routes(self) -> dict[str, tuple[bool, Callable[[dict[str, Any], str], Answer]]]:
            """The dispatch table: config.ROUTES, each with its switch and handler."""
            passwords_on = cfg.password.enabled and cfg.totp.enabled
            recovery_on = cfg.recovery.enabled and cfg.passkey.enabled \
                and service.factors is not None
            invite_on = cfg.invite.enabled and service.factors is not None
            setup_on = cfg.setup_enabled and service.factors is not None
            lost_on = cfg.self_recovery.enabled and service.factors is not None \
                and service.mails is not None
            reset_on = cfg.reset.enabled and passwords_on and service.mails is not None
            codes_on = recovery_on and service.codes is not None
            return {
                "/passkey/challenge": (cfg.passkey.enabled, self._challenge),
                "/passkey/sign-in": (cfg.passkey.enabled, self._passkey_sign_in),
                "/password/sign-in": (passwords_on, self._password_sign_in),
                "/totp/sign-in": (passwords_on, self._totp_sign_in),
                "/password/set": (cfg.password.enabled, self._set_password),
                "/totp/enroll": (cfg.totp.enabled, self._totp_enroll),
                "/totp/enroll/confirm": (cfg.totp.enabled, self._totp_confirm),
                "/passkey/register/start": (cfg.passkey.enabled and service.factors is not None,
                                            self._register_start),
                "/passkey/register/finish": (cfg.passkey.enabled
                                             and service.factors is not None,
                                             self._register_finish),
                "/passkey/remove": (cfg.passkey.enabled, self._passkey_remove),
                "/account/factors": (cfg.passkey.enabled and cfg.site.enabled,
                                     self._account_factors),
                "/live/proof": (cfg.passkey.enabled and cfg.live.enabled, self._live_proof),
                "/broker/grant": (cfg.passkey.enabled and cfg.broker.enabled,
                                  self._broker_grant),
                "/places/proof": (cfg.passkey.enabled and cfg.places.enabled,
                                  self._places_proof),
                "/recovery/register/start": (recovery_on, self._recovery_start),
                "/recovery/register/finish": (recovery_on, self._recovery_finish),
                "/recovery/codes": (codes_on, self._recovery_codes),
                "/recovery/request": (codes_on and cfg.password.enabled, self._recovery_request),
                "/invite/create": (invite_on, self._invite_create),
                "/invite/register/start": (invite_on, self._invite_start),
                "/invite/register/finish": (invite_on, self._invite_finish),
                "/setup/password": (setup_on, self._setup_password),
                "/setup/totp/enroll": (setup_on, self._setup_totp),
                "/invite/again": (invite_on, self._invite_again),
                "/member/remove": (invite_on, self._member_remove),
                "/member/removal": (invite_on, self._member_removal),
                "/password/reset/request": (reset_on, self._reset_request),
                "/password/reset/code": (reset_on, self._reset_code),
                "/password/reset/finish": (reset_on, self._reset_finish),
                "/password/reset/sign-in": (reset_on, self._reset_sign_in),
                "/recovery/link": (lost_on, self._lost_link),
                "/recovery/start": (lost_on, self._lost_start),
                "/recovery/status": (lost_on, self._lost_status),
                "/recovery/cancel": (lost_on, self._lost_cancel),
                "/recovery/setup/start": (lost_on, self._lost_setup_start),
                "/recovery/setup/finish": (lost_on, self._lost_setup_finish),
                "/methods": (True, self._methods),
                "/bot/events": (cfg.revoke.enabled, self._bot_events),
            }

        def _bot_events(self, body: dict[str, Any], address: str) -> Answer:
            """The revoke events of one bot on another server, which proves itself with its token.
            `delivered`: ids it has applied since it last asked. `newest`: also the newest event of
            each of its accounts, applied before or not (it asks so when it starts, so a bot
            restored from an older backup gets its floors back). The answer holds only events of
            the bot's own accounts, and an acknowledgment counts for those only. `recoveries`:
            whether a self-service recovery of each account is open (tickr.auth.notices). `keys`
            are its broker keys, left out when it cannot read them; `removals` are grants to
            remove them while its owner is being removed (tickr.auth.removal)."""
            header = self.headers.get("Authorization") or ""
            digest = hashlib.sha256(header.removeprefix(BEARER).encode("utf-8")).hexdigest()
            bot = next((b for b in cfg.bots.values() if header.startswith(BEARER)
                        and b.events_token_sha256 != POSTED
                        and hmac.compare_digest(b.events_token_sha256, digest)), None)
            if bot is None:
                raise Answer(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
            self._shape(body, {"delivered", "newest"} | ({"keys"} & set(body)))
            delivered, newest = body["delivered"], body["newest"]
            keys = removal.parse(body["keys"]) if "keys" in body else {}
            if not isinstance(newest, bool) or not isinstance(delivered, list) or keys is None \
                    or not all(isinstance(event_id, str) for event_id in delivered):
                raise Answer(HTTPStatus.BAD_REQUEST, {"error": "bad_request"})
            # First: the event of an account this closes goes out with the same answer.
            removals = removal.heard(service.store, cfg, service.signer, bot, keys,
                                     datetime.now(UTC)) if "keys" in body else []
            store = service.store.read()
            mine = [e for e in store.undelivered() if e.account in bot.accounts]
            if applied := [e for e in mine if e.event_id in delivered]:
                with service.store.ceremony() as work:
                    for event in applied:
                        work.delivered(event.event_id, datetime.now(UTC))
            due = [e for e in mine if e not in applied][:cfg.revoke.events_per_answer]
            if newest:
                due += [e for e in store.newest_events()
                        if e.account in bot.accounts and e not in due]
            told = [] if service.notifier is None else \
                service.notifier.said_to(bot.accounts, datetime.now(UTC))
            return Answer(HTTPStatus.OK, {"events": [as_sent(e) for e in due],
                                          "recoveries": told, "removals": removals})

        def _methods(self, body: dict[str, Any], address: str) -> Answer:
            """The sign-in methods this service serves now, by name, so an app shows the others
            as not available instead of offering a route that answers 404."""
            self._shape(body, set())
            served = self._routes()
            named = (("passkey", "/passkey/sign-in"), ("password", "/password/sign-in"),
                     ("password_reset", "/password/reset/request"),
                     ("account_recovery", "/recovery/link"))
            return Answer(HTTPStatus.OK, {"methods": [name for name, route in named
                                                      if served[route][0]]})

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
            named = body.get("purpose", "sign-in")
            purpose = passkey.PURPOSES.get(named) if isinstance(named, str) else None
            if self._from_site and named not in cfg.server.site_purposes:
                raise Answer(HTTPStatus.FORBIDDEN, {"error": "forbidden_origin"})
            client = body.get("client", "")
            binding = body.get("binding", "")
            if purpose == passkey.BROKER:
                # Only the site asks, for its own client and one well-formed request, which is
                # kept with the challenge and signed from there.
                if not cfg.broker.enabled:
                    raise Answer(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                binding = keygrant.bound(body.get("request"))
                wanted = (self._from_site and self._client_ok(client)
                          and set(body) == {"purpose", "client", "request"}
                          and binding is not None)
            elif purpose in (passkey.LIVE, passkey.PLACES):
                # Only the site asks, for its own client and one binding the bot issued; the
                # binding is checked again by the bot against the intent it holds.
                if not (cfg.live.enabled if purpose == passkey.LIVE else cfg.places.enabled):
                    raise Answer(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                wanted = (self._from_site and self._client_ok(client)
                          and set(body) == {"purpose", "client", "binding"}
                          and _binding_ok(binding))
            elif purpose == passkey.PURPOSE:
                # A sign-in names its app or site here, at the start; a factor proof names none.
                wanted = self._client_ok(client) and set(body) - {"purpose", "client"} == set()
            else:
                if purpose in passkey.MEMBER_PROOFS and not cfg.invite.enabled:
                    raise Answer(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                wanted = set(body) - {"purpose"} == set()
            if purpose is None or not wanted:
                raise Answer(HTTPStatus.BAD_REQUEST, {"error": "bad_request"})
            held = service.address_challenges.acquire(address)
            if held is not None:
                raise Answer(HTTPStatus.TOO_MANY_REQUESTS, {"error": passkey.LIMITED},
                             held.retry_after)
            service.address_challenges.release(address, failed=True)  # every one counts
            try:
                return Answer(HTTPStatus.OK, passkey.challenge(service.store, cfg.passkey,
                                                               purpose=purpose,
                                                               requester=address,
                                                               client=client,
                                                               binding=binding))
            except Refusal as refusal:
                raise Answer(STATUS[refusal.code], {"error": refusal.code},
                             refusal.retry_after) from None

        def _passkey_sign_in(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"credential"})
            return self._guarded(address, lambda: self._grant(passkey.sign_in(
                service.store, cfg.passkey, body["credential"],
                account_allowed=self._budget("passkey"))), "passkey")

        def _password_sign_in(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"email", "password", "client"})

            def run() -> Answer:
                token = service.factors.password_sign_in(body["email"], body["password"],
                                                         address_allowed=self._budget("password"),
                                                         client=body["client"])
                return Answer(HTTPStatus.OK, {"pending": token, "second_step": "totp",
                                              "expires_in": cfg.pending.seconds})
            return self._guarded(address, run, "password")

        def _totp_sign_in(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"pending", "code"})
            return self._guarded(address, lambda: self._grant(
                service.factors.totp_sign_in(body["pending"], body["code"],
                                             account_allowed=self._budget("totp"))), "totp")

        def _reset_request(self, body: dict[str, Any], address: str) -> Answer:
            """The same answer for every address; a link is mailed only when it can be used."""
            return self._mailed(body, cfg.reset.link_seconds, lambda: reset.request(
                service.factors, service.mails, body["email"], body["client"],
                body["language"], address))

        def _mailed(self, body: dict[str, Any], lasts: int, send: Callable[[], None]) -> Answer:
            """A site request for a link mail, answered alike for every address."""
            self._shape(body, {"email", "client", "language"})
            if not self._from_site or body["language"] not in mailtext.LANGUAGES:
                raise Answer(HTTPStatus.BAD_REQUEST, {"error": "bad_request"})
            try:
                send()
            except Refusal as refusal:
                raise Answer(STATUS[refusal.code], {"error": refusal.code},
                             refusal.retry_after) from None
            return Answer(HTTPStatus.OK, {"status": "received", "expires_in": lasts})

        def _reset_code(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"reset", "code"})
            return self._guarded(address, lambda: Answer(HTTPStatus.OK, reset.code(
                service.factors, body["reset"], body["code"],
                account_allowed=self._budget("totp"))), "totp")

        def _reset_finish(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"reset", "password"})

            def run() -> Answer:
                answer = reset.finish(service.factors, service.mails, body["reset"],
                                      body["password"])
                service.wake_revoker()
                return Answer(HTTPStatus.OK, answer)
            return self._guarded(address, run)

        def _reset_sign_in(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"sign_in"})
            return self._guarded(address, lambda: self._grant(
                reset.signed(service.factors, body["sign_in"]), body["sign_in"]))

        def _lost_link(self, body: dict[str, Any], address: str) -> Answer:
            return self._mailed(body, cfg.self_recovery.start_link_seconds,
                                lambda: selfrecovery.request(
                                    service.factors, service.mails, body["email"],
                                    body["language"], address))

        def _lost_start(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"recovery"})
            browser, system = useragent.browser_and_system(self.headers.get("User-Agent"))

            def run() -> Answer:
                answer = selfrecovery.start(service.factors, service.mails, body["recovery"],
                                            {"browser": browser, "system": system})
                service.wake_notifier()
                return Answer(HTTPStatus.OK, answer)
            return self._guarded(address, run)

        def _lost_status(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"recovery"})
            return self._guarded(address, lambda: Answer(
                HTTPStatus.OK, selfrecovery.status(service.factors, body["recovery"])))

        def _lost_cancel(self, body: dict[str, Any], address: str) -> Answer:
            """From the site or an app: the token alone cancels."""
            self._shape(body, {"cancel"})

            def run() -> Answer:
                selfrecovery.cancel(service.factors, body["cancel"])
                service.wake_notifier()
                return Answer(HTTPStatus.OK, {"status": "cancelled"})
            return self._guarded(address, run)

        def _lost_setup_start(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"setup"})
            return self._guarded(address, lambda: Answer(
                HTTPStatus.OK, selfrecovery.setup_start(service.factors, body["setup"])))

        def _lost_setup_finish(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"registration", "credential"})

            def run() -> Answer:
                answer = selfrecovery.setup_finish(service.factors, body["registration"],
                                                   body["credential"],
                                                   system=self._system())
                service.wake_revoker()
                service.wake_notifier()
                return Answer(HTTPStatus.OK, answer)
            return self._guarded(address, run)

        def _recovery_start(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"secret"})
            return self._guarded(address, lambda: Answer(
                HTTPStatus.OK, recovery.register_start(service.factors, body["secret"])))

        def _recovery_codes(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"proof"})

            def run() -> Answer:
                codes = service.codes.new_set(body["proof"])
                service.wake_revoker()
                return Answer(HTTPStatus.OK, {"codes": codes})
            return self._guarded(address, run)

        def _recovery_request(self, body: dict[str, Any], address: str) -> Answer:
            """The same answer for every refusal; an accepted request gives no grant."""
            self._shape(body, {"email", "password", "code"})

            def run() -> Answer:
                service.codes.open_request(body["email"], body["password"], body["code"],
                                           address_allowed=self._budget("password"))
                return Answer(HTTPStatus.OK, {"status": "received"})
            return self._guarded(address, run, "password")

        def _recovery_finish(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"registration", "credential"})

            def run() -> Answer:
                recovery.register_finish(service.factors, body["registration"],
                                         body["credential"], system=self._system())
                return Answer(HTTPStatus.OK, {"status": "ok"})
            return self._guarded(address, run)

        def _invite_create(self, body: dict[str, Any], address: str) -> Answer:
            """The invite's token is answered once, to the owner's page, which has the site mail
            the link."""
            self._shape(body, {"proof", "email"})
            return self._guarded(address, lambda: Answer(
                HTTPStatus.OK, self._receipted("invite", invite.create(
                    service.factors, body["proof"], body["email"]))))

        def _invite_again(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"proof", "email"})
            return self._guarded(address, lambda: Answer(
                HTTPStatus.OK, self._receipted("invite-again", invite.again(
                    service.factors, body["proof"], body["email"]))))

        def _member_remove(self, body: dict[str, Any], address: str) -> Answer:
            """`ok` with the receipt once the account is closed; `closing` with a token for
            `_member_removal` while its bot is emptied first."""
            self._shape(body, {"proof", "email"})

            def run() -> Answer:
                made = invite.remove(service.factors, body["proof"], body["email"])
                if "watch" in made:
                    return Answer(HTTPStatus.OK, {**removal.shown(made["closing"]),
                                                  "watch": made["watch"]})
                return Answer(HTTPStatus.OK, self._receipted("remove", made))
            return self._guarded(address, run)

        def _member_removal(self, body: dict[str, Any], address: str) -> Answer:
            """How far a removal is, by the token its start answered; its receipt at the end."""
            self._shape(body, {"watch"})

            def run() -> Answer:
                closing, member, owner = removal.status(service.store, body["watch"])
                if closing.state != removal.State.CLOSED:
                    return Answer(HTTPStatus.OK, removal.shown(closing))
                return Answer(HTTPStatus.OK, self._receipted("remove", {
                    "account": member.id, "email": member.email, "by": owner.email}))
            return self._guarded(address, run)

        def _receipted(self, change: str, made: dict[str, Any]) -> dict[str, Any]:
            """The change's answer with its receipt for the web app."""
            answer = {"status": "ok"} if change == "remove" else \
                {key: value for key, value in made.items() if key != "by"}
            return {**answer, "receipt": service.signer.member_receipt(
                cfg.site, change, made["account"], made["email"], made["by"],
                made.get("invite"), datetime.now(UTC))}

        def _invite_start(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"invite"})
            return self._guarded(address, lambda: Answer(
                HTTPStatus.OK, invite.register_start(service.factors, body["invite"])))

        def _invite_finish(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"registration", "credential"})

            return self._guarded(address, lambda: Answer(
                HTTPStatus.OK, invite.register_finish(
                    service.factors, body["registration"], body["credential"],
                    system=self._system())))

        def _setup_password(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"setup", "password"})
            return self._guarded(address, lambda: Answer(
                HTTPStatus.OK, {"missing": accountsetup.set_password(
                    service.factors, body["setup"], body["password"])}))

        def _setup_totp(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"setup"})
            return self._guarded(address, lambda: Answer(
                HTTPStatus.OK, accountsetup.totp_start(service.factors, body["setup"])))

        def _set_password(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"proof", "password"})

            def run() -> Answer:
                account_id = service.factors.set_password(body["proof"], body["password"])
                service.wake_revoker()
                return self._changed(account_id)
            return self._guarded(address, run)

        def _totp_enroll(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"proof"})
            return self._guarded(address, lambda: Answer(
                HTTPStatus.OK, service.factors.totp_enroll_start(body["proof"])))

        def _totp_confirm(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"enrollment", "code"})

            def run() -> Answer:
                account_id = service.factors.totp_enroll_confirm(body["enrollment"],
                                                                 body["code"])
                service.wake_revoker()
                return self._changed(account_id) if account_id else \
                    Answer(HTTPStatus.OK, {"status": "ok"})
            return self._guarded(address, run)

        def _register_start(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"proof"})
            return self._guarded(address, lambda: Answer(
                HTTPStatus.OK, flows.register_start(service.factors, body["proof"])))

        def _register_finish(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"registration", "credential"})

            def run() -> Answer:
                flows.register_finish(service.factors, body["registration"],
                                      body["credential"], system=self._system())
                return Answer(HTTPStatus.OK, {"status": "ok"})
            return self._guarded(address, run)

        def _system(self) -> str:
            """The system the request's browser runs on, for the list of passkeys; '' if unknown."""
            return useragent.browser_and_system(self.headers.get("User-Agent"))[1] or ""

        def _passkey_remove(self, body: dict[str, Any], address: str) -> Answer:
            self._shape(body, {"proof", "id"})

            def run() -> Answer:
                account_id = ownfactors.remove_passkey(service.store, cfg.passkey, body["proof"],
                                                       body["id"])
                service.wake_revoker()
                return self._changed(account_id)
            return self._guarded(address, run)

        def _account_factors(self, body: dict[str, Any], address: str) -> Answer:
            """What the account of an account read signs in with; a read changes nothing."""
            self._shape(body, {"read"})
            return self._guarded(address, lambda: Answer(HTTPStatus.OK, ownfactors.listed(
                service.store, service.signer, body["read"], datetime.now(UTC))))

        def _changed(self, account_id: str) -> Answer:
            """A factor change is done. The site also gets a new account read, since the change
            ended the one its page holds."""
            account = service.store.read().account(account_id)
            return Answer(HTTPStatus.OK, {"status": "ok"} | (
                self._read_of(account) if self._from_site and cfg.site.enabled else {}))

        def _read_of(self, account: Account) -> dict[str, Any]:
            token, seconds = service.signer.account_read(
                cfg.site, account.id, datetime.now(UTC), account.security_version)
            return {"account_read": token, "account_read_expires_in": seconds}

        def _live_proof(self, body: dict[str, Any], address: str) -> Answer:
            """A Live proof for the owner who just confirmed the bot's Live-on binding with a
            fresh user-verified passkey (the challenge of purpose live-on). Only the site
            asks; nothing here turns Live on: the bot checks the proof against its own intent."""
            self._shape(body, {"credential"})
            if not self._from_site:
                raise Answer(HTTPStatus.BAD_REQUEST, {"error": "bad_request"})
            return self._guarded(address, lambda: self._proof(passkey.sign_in(
                service.store, cfg.passkey, body["credential"], purpose=passkey.LIVE,
                account_allowed=self._budget("passkey"))))

        def _proof(self, signed: passkey.SignedIn) -> Answer:
            now = datetime.now(UTC)
            account = signed.account
            own = self._owner_confirmed(signed, "live_proof", now,
                                        well_formed=_binding_ok(signed.binding))
            proof, lifetime = service.signer.live_proof(own.live, account.id, signed.client,
                                                        signed.binding, now,
                                                        account.security_version)
            return Answer(HTTPStatus.OK, {"proof": proof, "expires_in": lifetime})

        def _places_proof(self, body: dict[str, Any], address: str) -> Answer:
            """A places proof for the owner who just confirmed, with a fresh user-verified
            passkey (the challenge of purpose device-places), one showing of the device
            addresses the bot bound to its binding. Only the site asks; the bot checks the proof
            against the binding it gave that browser session and spends it once."""
            self._shape(body, {"credential"})
            if not self._from_site:
                raise Answer(HTTPStatus.BAD_REQUEST, {"error": "bad_request"})

            def run() -> Answer:
                signed = passkey.sign_in(service.store, cfg.passkey, body["credential"],
                                         purpose=passkey.PLACES,
                                         account_allowed=self._budget("passkey"))
                now = datetime.now(UTC)
                own = self._owner_confirmed(signed, "places_proof", now,
                                            well_formed=_binding_ok(signed.binding))
                proof, lifetime = service.signer.places_proof(
                    own.places, signed.account.id, signed.client, signed.binding, now,
                    signed.account.security_version)
                return Answer(HTTPStatus.OK, {"proof": proof, "expires_in": lifetime})
            return self._guarded(address, run)

        def _broker_grant(self, body: dict[str, Any], address: str) -> Answer:
            """A broker grant for the one request the owner just confirmed with a fresh
            user-verified passkey, and a grant to watch what comes of it. Only the site asks;
            the credentials worker checks the grant against the key it holds."""
            self._shape(body, {"credential"})
            if not self._from_site:
                raise Answer(HTTPStatus.BAD_REQUEST, {"error": "bad_request"})
            return self._guarded(address, lambda: self._key_grants(passkey.sign_in(
                service.store, cfg.passkey, body["credential"], purpose=passkey.BROKER,
                account_allowed=self._budget("passkey"))))

        def _key_grants(self, signed: passkey.SignedIn) -> Answer:
            now = datetime.now(UTC)
            request = keygrant.unbound(signed.binding)
            own = self._owner_confirmed(signed, "broker_grant", now, request["action"])

            def sign(wanted: dict[str, Any]) -> tuple[str, int]:
                return service.signer.broker_grant(own.broker, signed.account.id, wanted, now)
            read, read_lifetime = sign({"action": keygrant.READ,
                                        "environment": request["environment"]})
            answer = {"read_grant": read, "read_expires_in": read_lifetime}
            if request["action"] != keygrant.READ:
                answer["grant"], answer["expires_in"] = sign(request)
            return Answer(HTTPStatus.OK, answer)

        def _owner_confirmed(self, signed: passkey.SignedIn, event: str, now: datetime,
                             note: str = "ok", well_formed: bool = True) -> AuthConfig:
            """Refuses unless the owner of a bot confirmed from the site, at its current security
            version and with no revoke waiting; either way it is in the journal. Returns the
            settings with the audiences of the account's own bot."""
            account = signed.account
            with service.store.ceremony() as work:
                # an account with no bot at all is told so below
                may = account.role != ADMIN and (cfg.owns_bot(account.id)
                                                 or account.id not in cfg.bot_accounts)
                if not may or signed.client not in cfg.grant.web_clients or not well_formed:
                    work.journal(now, f"{event}_refused", account.id, "not the owner's site")
                    raise Refusal(passkey.REFUSED, "not the owner's site", account.id)
                own = cfg.for_account(account.id)
                _may_sign(work, account, event, now, own is not None)
                if own is None:
                    work.journal(now, f"{event}_refused", account.id, "no bot")
                    raise Refusal(NO_BOT, "no bot")
                if removal.under_way(work, account.id):
                    work.journal(now, f"{event}_refused", account.id, "removal under way")
                    raise Refusal(removal.UNDER_WAY, "removal under way")
                work.journal(now, f"{event}_signed", account.id, note)
            return own[0]

        def _shape(self, body: dict[str, Any], keys: set[str]) -> None:
            if set(body) != keys or ("client" in keys and not self._client_ok(body["client"])):
                raise Answer(HTTPStatus.BAD_REQUEST, {"error": "bad_request"})

        def _grant(self, signed: passkey.SignedIn, once: str | None = None) -> Answer:
            """A grant for the account at its own bot (`bot`: where the client takes it), for the
            client the ceremony was started for (bound at its start, never taken from the
            finishing request). An account with no bot gets only the site's own grant, and while
            [site] is off, or in an app, a refusal. While [invite] or [self_recovery]
            is on, a passkey sign-in on the site of an account in setup, or without a password
            or TOTP, gets a setup token instead. An account in setup gets a refusal anywhere
            else. `once` is a sign-in token, spent only when the grant is signed."""
            now = datetime.now(UTC)
            account, client = signed.account, signed.client
            # The sign-in just ended the account's open recovery, whatever is answered here.
            service.wake_notifier()
            with service.store.ceremony() as work:
                if client not in cfg.grant.signing_clients():
                    work.journal(now, "grant_refused", account.id, "client not allowed")
                    raise Refusal(passkey.REFUSED, "client not allowed")
                if signed.credential_id and cfg.setup_enabled \
                        and client in cfg.grant.web_clients:
                    held = flows.current(work, account.id, account.security_version)
                    if held is not None and accountsetup.due(work, held):
                        return Answer(HTTPStatus.OK, accountsetup.begin(
                            service.factors, work, held, now))
                own = cfg.for_account(account.id)
                _may_sign(work, account, "grant", now, own is not None)
                to_site = cfg.site.enabled and client in cfg.grant.web_clients
                if own is None and not to_site:
                    work.journal(now, "grant_refused", account.id, "no bot")
                    raise Refusal(NO_BOT, "no bot")
                if once is not None:
                    if not work.end_pending(flows.token_of(once)):
                        work.journal(now, "grant_refused", account.id,
                                     "sign-in token already spent")
                        raise Refusal(reset.RESET_REFUSED, "sign-in token already spent")
                    work.journal(now, "reset_signed_in", account.id, "ok")
            answer: dict[str, Any] = {"email": account.email, "bot": None}
            if own is not None:
                mine, answer["bot"] = own
                answer["grant"], answer["expires_in"] = replace(
                    service.signer, rules=mine.grant).grant(account.id, client, now,
                                                            account.security_version)
            if to_site:
                # The same sign-in opens the web app's own session: a grant of its own type and
                # audience, which the bot accepts nowhere.
                answer["site_grant"], answer["site_expires_in"] = service.signer.site_grant(
                    cfg.site, account.id, account.email, client, now, account.security_version,
                    answer["bot"])
                answer |= self._read_of(account)
            return Answer(HTTPStatus.OK, answer)

        def _guarded(self, address: str, run: Callable[[], Answer],
                     factor: str = "passkey") -> Answer:
            """Run one credential check under the address's failure budget; a refusal that
            counts as a failed check is charged to the address and, when known, the account."""
            held = service.address_failures.acquire(address)
            if held is not None:
                raise Answer(HTTPStatus.TOO_MANY_REQUESTS, {"error": passkey.LIMITED},
                             held.retry_after)
            failed = True
            try:
                answer = run()
                failed = False
                return answer
            except Refusal as refusal:
                failed = refusal.code in FAILED_CHECKS
                if failed and refusal.account_id is not None:
                    self._account_failed(factor, refusal.account_id)
                raise Answer(STATUS.get(refusal.code, HTTPStatus.BAD_REQUEST),
                             {"error": refusal.code}, refusal.retry_after) from None
            except HashBusy:
                failed = False
                raise Answer(HTTPStatus.SERVICE_UNAVAILABLE, {"error": passkey.BUSY}) from None
            finally:
                service.address_failures.release(address, failed)

        def _budget(self, factor: str) -> Callable[[str], bool]:
            limiter = service.account_failures[factor]

            def allowed(key: str) -> bool:
                if limiter.acquire(key) is not None:
                    return False
                limiter.release(key, failed=False)
                return True
            return allowed

        def _account_failed(self, factor: str, key: str) -> None:
            limiter = service.account_failures[factor]
            if limiter.acquire(key) is None:
                limiter.release(key, failed=True)

        def _answer(self, answer: Answer) -> None:
            data = json.dumps(answer.body, separators=(",", ":")).encode("utf-8")
            self.send_response(answer.status)
            self.send_header("Content-Type", JSON)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for name, value in self._cors.items():
                self.send_header(name, value)
            if answer.retry_after is not None:
                self.send_header("Retry-After", str(answer.retry_after))
            self.end_headers()
            self.wfile.write(data)

    return Handler


def _may_sign(work: Ceremony, account: Account, event: str, now: datetime,
              has_bot: bool) -> None:
    """Refuses to sign anything (a grant or a proof, named by `event`) for an account
    that changed since it proved itself (its version must still be the one it proved
    at), that is still in setup, or whose revoke waits for its bot (`has_bot`: without one
    there is no sign-in to end, so nothing to wait for)."""
    held = flows.current(work, account.id, account.security_version)
    code, cause = None, ""
    if held is None:
        code, cause = passkey.REFUSED, "account changed"
    elif held.setup_required:
        code, cause = SETUP_REQUIRED, "setup not finished"
    elif has_bot and work.revoke_pending(account.id):
        code, cause = REVOCATION_PENDING, "revocation pending"
    if code is not None:
        work.journal(now, f"{event}_refused", account.id, cause)
        raise Refusal(code, cause)


def _binding_ok(value: object) -> bool:
    """Whether `value` is base64url without padding of exactly BINDING_BYTES."""
    if not isinstance(value, str) or "=" in value:
        return False
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, binascii.Error):
        return False
    return len(raw) == BINDING_BYTES and grant.b64(raw) == value


def serve(service: Service) -> None:
    httpd = ThreadingHTTPServer((service.cfg.server.listen_host, service.cfg.server.listen_port),
                                handler(service))
    httpd.daemon_threads = True
    where = f"{service.cfg.server.listen_host}:{service.cfg.server.listen_port}"
    print(f"tickr-auth listening on {where}", file=sys.stderr)
    httpd.serve_forever()
