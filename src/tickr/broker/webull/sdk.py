"""The SDK transport: the only code that touches the Webull SDK (imported lazily)."""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from tickr.broker.webull.wire import (
    ACCOUNT_DENIED_CODE,
    ACCOUNT_FREE_ROUTES,
    LOGGING_OFF,
    ORDER_INSTRUMENT_TYPE,
    ORDER_MARKET,
    SDK_API_VERSION,
    SDK_LOGGER_PREFIX,
    TRADED_ACCOUNT_CLASS,
    AdapterConfigError,
    MalformedResponse,
    Route,
    TransportFailure,
    WireResponse,
    parse_json,
)

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------------------------
# SDK transport (the only code touching the Webull SDK; imported lazily)
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class WebullSettings:
    """Everything the SDK transport needs. Built by config from the active environment's
    section of config/bot.toml; no field has a default here."""

    trading_host: str
    http_port: int
    allowed_hosts: frozenset[str]
    region_id: str
    connect_timeout_seconds: int
    read_timeout_seconds: int
    token_dir: str
    token_check_duration_seconds: int
    token_check_interval_seconds: int
    app_key_env: str
    app_secret_env: str
    account_id_env: str
    account_relist_seconds: int


def silence_sdk_loggers() -> None:
    """KD-4: the SDK attaches stdout/file handlers and logs request bodies, tokens and
    signatures. Strip every handler from every `webull*` logger and stop propagation."""
    manager = logging.Logger.manager
    names = [n for n in list(manager.loggerDict) if n.split(".")[0] == SDK_LOGGER_PREFIX]
    for name in [SDK_LOGGER_PREFIX, *names]:
        sdk_logger = logging.getLogger(name)
        for handler in list(sdk_logger.handlers):
            sdk_logger.removeHandler(handler)
        sdk_logger.addHandler(logging.NullHandler())
        sdk_logger.propagate = False
        sdk_logger.setLevel(LOGGING_OFF)


def _read_credential(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise AdapterConfigError(f"credential variable {name} is not set")
    return value


# The SDK's token state that waits for the owner in the Webull app (docs/webull-facts.md).
TOKEN_PENDING = "PENDING"
# SDK 3.0.3 error codes of token initialisation and what they mean. The SDK's own message is
# never passed on (it carries a masked token).
_TOKEN_CAUSES = {
    "ERROR_CHECK_TOKEN_ENABLE": "token config read failed",
    "ERROR_CREATE_TOKEN": "token create failed",
    "ERROR_CHECK_TOKEN": "token check failed or token INVALID/EXPIRED",
    "ERROR_INIT_TOKEN": "token not confirmed in the Webull app in time",
    "ERROR_LOAD_TOKEN": "token file unreadable",
    "ERROR_SAVE_TOKEN": "token file not writable",
}


def _init_token(client: Any, on_token_pending: Callable[[], None]) -> None:
    """`ClientInitializer.initializer` of SDK 3.0.3 with one addition: when the token the SDK
    creates is PENDING, `on_token_pending()` runs before the SDK waits (up to
    token_check_duration_seconds) for the owner to confirm it in the Webull app."""
    from webull.core.http.initializer.client_initializer import ClientInitializer
    from webull.core.http.initializer.token.token_manager import TokenManager

    class _TokenManager(TokenManager):  # type: ignore[misc]
        def create_token(self, token_operation: Any, local_token: Any) -> Any:
            created = TokenManager.create_token(token_operation, local_token)
            if created.get("status") == TOKEN_PENDING:
                try:
                    on_token_pending()
                except Exception as exc:  # a failed alert never stops token creation
                    print(f"token-pending alert failed ({type(exc).__name__})", file=sys.stderr)
            return created

    silence_sdk_loggers()
    if ClientInitializer._check_token_enable(client):
        _TokenManager(client.get_token_dir()).init_token(client)


def _no_token_hook() -> None:
    return None


def listed_accounts(body: Any) -> list[tuple[str, str]]:
    """(account id, account class) of every row of an account-list body. A row without an id
    is malformed; a row without a class keeps an empty class (never chosen by class)."""
    rows = body if isinstance(body, list) else (
        body.get("data") if isinstance(body, Mapping) else None)
    if not isinstance(rows, list):
        raise MalformedResponse("accounts: expected a list or an object with list 'data'")
    listed = []
    for row in rows:
        if not isinstance(row, Mapping) or not row.get("account_id"):
            raise MalformedResponse("accounts: a row without account_id")
        listed.append((str(row["account_id"]), str(row.get("account_class") or "")))
    return listed


def choose_account(listed: Sequence[tuple[str, str]], preferred: Sequence[str]) -> str | None:
    """The account this App Key trades: the first of `preferred` (the account in use, then the
    configured one) that the broker lists, else the one listed account of the traded class.
    None when neither exists, or when several accounts of that class are listed: refused,
    never guessed. A paper account's reset gives it a new id, which this follows."""
    ids = [account_id for account_id, _ in listed]
    for account_id in preferred:
        if account_id in ids:
            return account_id
    of_class = [account_id for account_id, kind in listed if kind == TRADED_ACCOUNT_CLASS]
    return of_class[0] if len(of_class) == 1 else None


class SdkTransport:
    """`Transport` over webull-openapi-python-sdk 3.0.3. `on_token_pending` runs at most once,
    during construction, when the token waits for the owner's confirmation in the Webull app.

    `send` is called from several threads at once (the trading loop, the discovery thread, the
    account display reads) and takes no lock, so no request ever waits behind another
    thread's. Thread safety read from SDK 3.0.3's source: every send builds its own
    `ApiRequest` (its own header, query and body dicts); after construction
    `ApiClient.get_response` only reads the client (signer and credential fixed, a fresh uuid
    nonce per call, the token set once by the token initialisation here and never refreshed
    later); `webull.core.http.response.Response.get_response_object` opens a new
    `requests.Session` for each request, so no connection pool or cookie jar is shared; the
    SDK's per-request context (`RequestContextHolder`, used only by its own order helpers,
    not here) is thread-local. The request budget has its own lock (broker/budget.py)."""

    def __init__(self, settings: WebullSettings,
                 on_token_pending: Callable[[], None] = _no_token_hook) -> None:
        if settings.trading_host not in settings.allowed_hosts:
            raise AdapterConfigError("trading_host is not on the host allowlist")
        self._host = settings.trading_host
        self._allowed = settings.allowed_hosts
        app_key = _read_credential(settings.app_key_env)
        app_secret = _read_credential(settings.app_secret_env)
        self._configured_account = _read_credential(settings.account_id_env)
        self._account_id = self._configured_account
        self._known_accounts = [self._configured_account]  # every id ever used, for scrubbing
        self._relist_seconds = float(settings.account_relist_seconds)
        self._relist_lock = threading.Lock()
        self._relist_at: float | None = None  # None: no re-list until resolve_account ran

        silence_sdk_loggers()  # SDK modules attach handlers at import time
        from webull.core.client import ApiClient
        from webull.core.common.api_type import DEFAULT as API_TYPE_HTTP
        from webull.core.exception.exceptions import ClientException

        silence_sdk_loggers()
        client = ApiClient(
            app_key,
            app_secret,
            settings.region_id,
            port=settings.http_port,
            connect_timeout=settings.connect_timeout_seconds,
            timeout=settings.read_timeout_seconds,
            auto_retry=False,  # never retry: one send per decision, and budget accounting
            token_check_duration_seconds=settings.token_check_duration_seconds,
            token_check_interval_seconds=settings.token_check_interval_seconds,
        )
        # Keep TradeClient/DataClient-style initialisers from attaching handlers (KD-4).
        client._stream_logger_set = True
        client._file_logger_set = True
        client.set_logger(logging.getLogger(f"{SDK_LOGGER_PREFIX}.core.client"))
        # Token and config calls made by the SDK itself resolve the endpoint by region.
        client.add_endpoint(settings.region_id, self._host, API_TYPE_HTTP)
        client.set_token_dir(settings.token_dir)
        silence_sdk_loggers()
        self._client = client
        self._check_resolved_host()
        try:
            _init_token(client, on_token_pending)  # may wait for app confirmation
        except ClientException as exc:
            code = str(exc.get_error_code())
            cause = _TOKEN_CAUSES.get(code, "SDK client error")
            raise AdapterConfigError(f"token initialisation failed: {cause} ({code})") \
                from None
        except Exception as exc:  # noqa: BLE001 - anything else: no usable token
            raise AdapterConfigError(f"token initialisation failed ({type(exc).__name__})") \
                from None
        silence_sdk_loggers()

    def _check_resolved_host(self) -> None:
        from webull.core.endpoint.resolver_endpoint_request import ResolveEndpointRequest

        resolved = self._client._endpoint_resolver.resolve(
            ResolveEndpointRequest(self._client.get_region_id())
        )
        if resolved not in self._allowed:
            raise AdapterConfigError("SDK resolves to a host outside the allowlist")

    def is_own_account(self, account_id: str) -> bool:
        return account_id == self._account_id

    def _scrub(self, text: str) -> str:
        if not text:
            return text
        for account_id in self._known_accounts:
            text = text.replace(account_id, "<account>")
        return text

    @property
    def account_id(self) -> str:
        """The account every account-scoped request names now. Never logged or stored."""
        return self._account_id

    def resolve_account(self) -> None:
        """Read the App Key's account list once and trade the account `choose_account` picks;
        afterwards a request refused as ACCOUNT_DENIED_CODE re-reads the list at most once per
        `account_relist_seconds`. A list that cannot be read keeps the account in use. A list
        that names no account to trade is refused (AdapterConfigError)."""
        self._relist_at = time.monotonic() + self._relist_seconds
        try:
            chosen = self._relist()
        except TransportFailure as failure:
            log.warning("account list read failed (%s); keeping the account in use", failure)
            return
        if chosen is False:
            raise AdapterConfigError(
                "no account to trade: the configured account is not listed for this App Key "
                f"and it lists not exactly one {TRADED_ACCOUNT_CLASS} account")

    def _relist(self) -> bool | None:
        """Read the account list and switch to the chosen account. True: an account is
        chosen; False: the list names none to trade (the account in use is kept); None: the
        list could not be read (kept too)."""
        response = self._send(Route.ACCOUNTS, {})
        if not response.ok:
            log.warning("account list read failed: http %s %s; keeping the account in use",
                        response.status, response.error_code or "")
            return None
        try:
            listed = listed_accounts(response.body)
        except MalformedResponse as exc:
            log.warning("account list unreadable (%s); keeping the account in use", exc)
            return None
        chosen = choose_account(listed, [self._account_id, self._configured_account])
        if chosen is None:
            log.warning("account list names %d accounts and none to trade; keeping the "
                        "account in use", len(listed))
            return False
        if chosen != self._account_id:
            if chosen not in self._known_accounts:
                self._known_accounts.append(chosen)
            self._account_id = chosen
            log.warning("the account in use is not listed for this App Key; trading its one "
                        "%s account instead", TRADED_ACCOUNT_CLASS)
        return True

    def _relist_if_due(self) -> None:
        """After a request refused as ACCOUNT_DENIED_CODE: re-read the account list unless
        one was read within `account_relist_seconds` or another thread is reading it."""
        if self._relist_at is None or time.monotonic() < self._relist_at:
            return
        if not self._relist_lock.acquire(blocking=False):
            return
        try:
            self._relist_at = time.monotonic() + self._relist_seconds
            try:
                self._relist()
            except TransportFailure as failure:
                log.warning("account list read failed (%s); keeping the account in use",
                            failure)
        finally:
            self._relist_lock.release()

    def send(self, route: Route, params: Mapping[str, Any]) -> WireResponse:
        response = self._send(route, params)
        if (response.error_code == ACCOUNT_DENIED_CODE and route not in ACCOUNT_FREE_ROUTES
                and not route.mutating):
            # The next read names the account chosen here; this one is never resent.
            self._relist_if_due()
        return response

    def _send(self, route: Route, params: Mapping[str, Any]) -> WireResponse:
        from webull.core.exception.exceptions import ClientException, ServerException
        from webull.core.request import ApiRequest

        query: dict[str, Any] = {}
        body: dict[str, Any] | None = None
        scoped = {} if route in ACCOUNT_FREE_ROUTES else {"account_id": self._account_id}
        if route.method == "GET":
            query = {**scoped, **params}
        else:
            body = {**scoped, **params}
        request = ApiRequest(
            route.path,
            version=SDK_API_VERSION,
            method=route.method,
            query_params=query,
            body_params=body,
        )
        if route is Route.PLACE:
            request.add_header("category", f"{ORDER_MARKET}_{ORDER_INSTRUMENT_TYPE}")
        if self._host not in self._allowed:  # invariant, checked on every send
            raise AdapterConfigError("trading_host is not on the host allowlist")
        request.set_endpoint(self._host)
        try:
            raw = self._client.get_response(request)
        except ServerException as exc:
            return WireResponse(
                int(exc.get_http_status() or 0),
                {
                    "error_code": exc.get_error_code(),
                    "message": self._scrub(str(exc.get_error_msg() or "")),
                },
            )
        except ClientException as exc:
            raise TransportFailure(self._scrub(str(exc.get_error_code()))) from None
        except Exception as exc:  # noqa: BLE001 - anything else: no usable response
            raise TransportFailure(type(exc).__name__) from None
        try:
            parsed = parse_json(raw.content) if raw.content else None
        except ValueError:
            return WireResponse(raw.status_code, {"error_code": "UNPARSEABLE_BODY"})
        if isinstance(parsed, Mapping) and "message" in parsed:
            # Hard rule 4: a body's message reaches refusals, journals and probe evidence;
            # the SDK raises on every non-2xx (scrubbed above), but a 2xx body can carry an
            # error envelope (tests/broker/test_bug_cancel_success_with_error_envelope.py).
            parsed = {**parsed, "message": self._scrub(str(parsed["message"] or ""))}
        return WireResponse(raw.status_code, parsed)
