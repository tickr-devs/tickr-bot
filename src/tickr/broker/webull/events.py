"""Webull gRPC trade events: probe M3 and the bot's Detail wake-ups (runtime/trade_events.py)."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from tickr.broker.webull.sdk import (
    SdkTransport,
    _read_credential,
    silence_sdk_loggers,
)
from tickr.broker.webull.wire import (
    AdapterConfigError,
)
from tickr.config import Config

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------------------------
# gRPC trade events (probe M3, and the bot's Detail wake-ups: runtime/trade_events.py)
# --------------------------------------------------------------------------------------------

# What SDK 3.0.3's TradeEventsClient subscribes to: ORDER_STATUS_CHANGED 1 | POSITION_STATUS_
# CHANGED 2 | OPTION_STATUS_CHANGED 4 (webull/trade/events/types.py), as its request sends.
TRADE_EVENTS_SUBSCRIBE_TYPE = 7
MILLISECONDS_PER_SECOND = 1000  # the subscribe request's timestamp is in milliseconds
# The gRPC status codes after which SDK 3.0.3's DefaultSubscribeRetryPolicy subscribes again
# (RetryOnGrpcStatusCondition); a stream the server simply closes is subscribed again too.
TRADE_EVENTS_RESUBSCRIBE_CODES = frozenset({"UNAVAILABLE", "INTERNAL", "UNKNOWN"})
TRADE_EVENTS_STREAM_CLOSED = "STREAM_CLOSED"
ACCOUNT_MARK = "<account>"


@dataclass(frozen=True)
class TradeEventsSettings:
    events_host: str
    events_port: int
    allowed_hosts: frozenset[str]
    app_key_env: str
    app_secret_env: str
    account_id_env: str


def trade_event_record(response: Any, event_names: Mapping[int, str],
                       scrub: Callable[[str], str]) -> dict[str, Any]:
    """One `SubscribeResponse` (SDK 3.0.3 events.proto: eventType, subscribeType, contentType,
    payload, requestId, timestamp) as a JSON-safe record, every field as received except that
    the account id is replaced by `<account>`. `event_name` is the SDK enum's name for the
    control types (SubscribeSuccess 0, Ping 1, AuthError 2, NumOfConnExceed 3,
    SubscribeExpired 4), None for any other type (the trade events themselves)."""
    event_type = int(response.eventType)
    return {"kind": "event", "event_type": event_type,
            "event_name": event_names.get(event_type),
            "subscribe_type": int(response.subscribeType),
            "content_type": scrub(str(response.contentType)),
            "payload": scrub(str(response.payload)),
            "request_id": scrub(str(response.requestId)),
            "timestamp": int(response.timestamp)}


class SdkTradeEventsSource:
    """Source of the account's gRPC trade events, for `tickr probe-trade-events` and, as
    wake-ups for Detail reads only, the bot (`runtime.trade_events`, `[orders]
    trade_event_wakes`).

    It does not construct the SDK's `TradeEventsClient`, which prints the request's signature
    and metadata (the App Key among them) to stdout (KD-3) and resubscribes forever on its own;
    it sends the same signed `Subscribe` request through the SDK's own stub and signer. The
    request is signed with the App Key and secret only (no token is read or written). Each
    `connect` opens one stream with a deadline and yields its messages as records until the
    stream ends, then one `ended` record: the gRPC code, the detail with the account id
    removed, and whether the SDK would subscribe again. It never subscribes again itself:
    its caller decides. It sends no order and reads nothing else."""

    def __init__(self, settings: TradeEventsSettings, account_id: str | None = None) -> None:
        """`account_id`: the account the HTTP transport chose (`SdkTransport.account_id`);
        None reads the configured one."""
        if settings.events_host not in settings.allowed_hosts:
            raise AdapterConfigError("events_host is not on the host allowlist")
        self._target = f"{settings.events_host}:{settings.events_port}"
        self._app_key = _read_credential(settings.app_key_env)
        self._app_secret = _read_credential(settings.app_secret_env)
        self._account_id = (_read_credential(settings.account_id_env) if account_id is None
                            else account_id)
        silence_sdk_loggers()
        import webull.trade.events.events_pb2 as pb

        silence_sdk_loggers()  # SDK modules attach handlers at import time
        self._event_names = {int(number): str(name) for name, number in pb.EventType.items()}
        self._lock = threading.Lock()
        self._call: Any = None
        self._closed = False

    def _scrub(self, text: str) -> str:
        return text.replace(self._account_id, ACCOUNT_MARK) if text else text

    def _ended(self, code: str | None, detail: str) -> dict[str, Any]:
        return {"kind": "ended", "code": code, "detail": self._scrub(detail),
                "resubscribe": code in TRADE_EVENTS_RESUBSCRIBE_CODES
                or code == TRADE_EVENTS_STREAM_CLOSED}

    def connect(self, seconds: float) -> Iterator[dict[str, Any]]:
        import grpc
        import webull.trade.events.events_pb2 as pb
        import webull.trade.events.events_pb2_grpc as pb_grpc
        from webull.core.auth.algorithm import sha_hmac256_new
        from webull.trade.events.signature_composer import calc_signature

        silence_sdk_loggers()
        request = pb.SubscribeRequest(subscribeType=TRADE_EVENTS_SUBSCRIBE_TYPE,
                                      timestamp=int(time.time() * MILLISECONDS_PER_SECOND),
                                      accounts=[self._account_id])
        _signature, metadata = calc_signature(self._app_key, self._app_secret, request,
                                              sha_hmac256_new)
        try:
            with grpc.secure_channel(self._target, grpc.ssl_channel_credentials()) as channel:
                call = pb_grpc.EventServiceStub(channel).Subscribe(
                    request=request, metadata=metadata, timeout=seconds)
                with self._lock:
                    if self._closed:
                        call.cancel()
                    self._call = call
                for response in call:
                    yield trade_event_record(response, self._event_names, self._scrub)
        except grpc.RpcError as exc:
            code = exc.code() if callable(getattr(exc, "code", None)) else None
            detail = exc.details() if callable(getattr(exc, "details", None)) else None
            yield self._ended(None if code is None else str(code.name), str(detail or ""))
            return
        except Exception as exc:  # noqa: BLE001 - anything else ends this stream
            yield self._ended(None, type(exc).__name__)
            return
        finally:
            with self._lock:
                self._call = None
        yield self._ended(TRADE_EVENTS_STREAM_CLOSED, "")

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._call is not None:
                self._call.cancel()


def trade_events_source_from_config(config: Config) -> SdkTradeEventsSource:
    """The events source of the account the HTTP transport trades: the App Key's account list
    is read once here (`SdkTransport.resolve_account`), so a paper account's new id after a
    reset is followed at each start. A switch during a run reaches the events on the next
    start; until then they are wake-ups only, and polling reads every order."""
    from tickr.broker.webull import settings_from_config

    env = config.connection
    transport = SdkTransport(settings_from_config(config))
    transport.resolve_account()
    return SdkTradeEventsSource(TradeEventsSettings(
        events_host=env.events_host, events_port=env.events_port, allowed_hosts=env.hosts,
        app_key_env=env.app_key_variable, app_secret_env=env.app_secret_variable,
        account_id_env=env.account_variable), transport.account_id)
