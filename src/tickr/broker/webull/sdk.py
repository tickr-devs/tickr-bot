"""The SDK transport: the only code that touches the Webull SDK (imported lazily)."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tickr.broker.webull import keytoken
from tickr.broker.webull.keycheck import CheckUnavailable, KeyRefused, Token
from tickr.broker.webull.wire import (
    ACCOUNT_FREE_ROUTES,
    LOGGING_OFF,
    ORDER_INSTRUMENT_TYPE,
    ORDER_MARKET,
    SDK_API_VERSION,
    SDK_LOGGER_PREFIX,
    AdapterConfigError,
    Route,
    TransportFailure,
    WireResponse,
    parse_json,
)
from tickr.config import Config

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
    token_env: str  # the token that came with a key entered on the site (keytoken.py)
    generation_env: str  # and that key's generation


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


# HTTP: the key pair itself is not accepted (docs/webull-facts.md "A key that is not accepted",
# UNPROVEN).
KEY_REFUSED_STATUSES = frozenset({401, 403})
KEY_ENDING = 4  # characters of an app key a client may see (broker-v1 `key_last4`)


def _read_credential(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise AdapterConfigError(f"credential variable {name} is not set")
    return value


def app_key_endings(config: Config) -> dict[str, str | None]:
    """The last four characters of every Webull environment's app key, the only part of a
    credential that leaves this process; null where its credential variables are not all set."""
    endings: dict[str, str | None] = {}
    for name, env in config.webull_connections.items():
        held = all(os.environ.get(variable) for variable in (
            env.app_key_variable, env.app_secret_variable, env.account_variable))
        endings[name] = (_read_credential(env.app_key_variable)[-KEY_ENDING:] if held else None)
    return endings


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


def _new_client(settings: WebullSettings, app_key: str, app_secret: str) -> Any:
    """An SDK client for this key that talks to `settings.trading_host` only and never retries.
    Asks the broker nothing."""
    if settings.trading_host not in settings.allowed_hosts:
        raise AdapterConfigError("trading_host is not on the host allowlist")
    silence_sdk_loggers()  # SDK modules attach handlers at import time
    from webull.core.client import ApiClient
    from webull.core.common.api_type import DEFAULT as API_TYPE_HTTP
    from webull.core.endpoint.resolver_endpoint_request import ResolveEndpointRequest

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
    client.add_endpoint(settings.region_id, settings.trading_host, API_TYPE_HTTP)
    silence_sdk_loggers()
    resolved = client._endpoint_resolver.resolve(ResolveEndpointRequest(client.get_region_id()))
    if resolved not in settings.allowed_hosts:
        raise AdapterConfigError("SDK resolves to a host outside the allowlist")
    return client


class CandidateSession:
    """`keycheck.Session` over the SDK: the calls of its token initialisation one at a time,
    without its waiting loop and without its token file, so nothing of a key that is only being
    checked reaches a disk. It has no way to send anything but these four reads."""

    def __init__(self, settings: WebullSettings, app_key: str, app_secret: str) -> None:
        self._host = settings.trading_host
        self._client = _new_client(settings, app_key, app_secret)

    def token_needed(self) -> bool:
        from webull.core.http.initializer.config.config_operation import ConfigOperation

        body = self._ask(lambda: ConfigOperation(self._client).get_config())
        needed = body.get("token_check_enabled")
        if not isinstance(needed, bool):
            raise CheckUnavailable("the config answer does not say whether a token is needed")
        return needed

    def create_token(self) -> Token:
        return self._token(lambda operation: operation.create_token(None))

    def check_token(self, value: str) -> Token:
        return self._token(lambda operation: operation.check_token(value))

    def use_token(self, value: str) -> None:
        self._client.set_token(value)

    def account_list(self) -> Any:
        from webull.core.request import ApiRequest

        request = ApiRequest(Route.ACCOUNTS.path, version=SDK_API_VERSION,
                             method=Route.ACCOUNTS.method, query_params={}, body_params=None)
        request.set_endpoint(self._host)
        return self._ask(lambda: self._client.get_response(request), whole=True)

    def _token(self, call: Callable[[Any], Any]) -> Token:
        from webull.core.http.initializer.token.token_operation import TokenOperation

        body = self._ask(lambda: call(TokenOperation(self._client)))
        value, status = body.get("token"), body.get("status")
        if not isinstance(value, str) or not value or not isinstance(status, str):
            raise CheckUnavailable("the token answer is incomplete")
        return Token(value, status)

    def _ask(self, call: Callable[[], Any], *, whole: bool = False) -> Any:
        """One call. Whatever the SDK raises is told as one of two typed causes; its own text may
        carry a masked token and is dropped."""
        from webull.core.exception.exceptions import ServerException

        status, body = None, None
        try:
            answer = call()
            status, body = answer.status_code, parse_json(answer.content)
        except ServerException as exc:
            status = int(exc.get_http_status() or 0)
        except Exception:  # noqa: BLE001, S110 - no usable answer: told below, outside its context
            pass
        silence_sdk_loggers()
        if status in KEY_REFUSED_STATUSES:
            raise KeyRefused("the broker refused the key")
        if body is None or not (whole or isinstance(body, Mapping)):
            raise CheckUnavailable("the broker gave no usable answer")
        return body


def _no_token_hook() -> None:
    return None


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
        # Every id ever used, for scrubbing; replaced whole (never mutated) so a reader on
        # another thread always iterates a complete tuple.
        self._known_accounts: tuple[str, ...] = (self._configured_account,)

        client = _new_client(settings, app_key, app_secret)
        client.set_token_dir(settings.token_dir)
        try:
            keytoken.place(Path(settings.token_dir), os.environ.get(settings.generation_env),
                           os.environ.get(settings.token_env))
        except OSError as exc:
            raise AdapterConfigError(f"token folder not writable ({type(exc).__name__})") \
                from None
        self._client = client
        from webull.core.exception.exceptions import ClientException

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

    @property
    def configured_account(self) -> str:
        """The account named by the configured credential variable."""
        return self._configured_account

    def use_account(self, account_id: str) -> None:
        """Name `account_id` in every account-scoped request from now on (chosen by the
        adapter from the App Key's account list). Every id ever used stays scrubbed."""
        if account_id not in self._known_accounts:
            self._known_accounts = (*self._known_accounts, account_id)
        self._account_id = account_id

    def send(self, route: Route, params: Mapping[str, Any]) -> WireResponse:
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
