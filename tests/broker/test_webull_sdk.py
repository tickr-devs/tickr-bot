"""SdkTransport against the real SDK with the network replaced at requests.Session.send.

Skipped when the optional `webull` dependency group is not installed.
"""

from __future__ import annotations

import json
import logging
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("webull")

import requests  # noqa: E402  (installed with the SDK)

from tickr.broker.webull import (  # noqa: E402
    AdapterConfigError,
    MalformedResponse,
    Route,
    SdkTransport,
    TransportFailure,
    WebullSettings,
)
from tickr.broker.webull.sdk import choose_account, listed_accounts  # noqa: E402

HOST = "api.sandbox.webull.com"
ACCOUNT = "CANARY-ACCOUNT-7731"
SECRET = "CANARY-SECRET-5512"
KEY = "CANARY-KEY-9083"


def settings(tmp_path, host=HOST, allowed=frozenset({HOST})) -> WebullSettings:
    return WebullSettings(
        trading_host=host,
        http_port=443,
        allowed_hosts=allowed,
        region_id="us",
        connect_timeout_seconds=5,
        read_timeout_seconds=10,
        token_dir=str(tmp_path / "token"),
        token_check_duration_seconds=1,
        token_check_interval_seconds=1,
        app_key_env="T_APP_KEY",
        app_secret_env="T_APP_SECRET",
        account_id_env="T_ACCOUNT",
        account_relist_seconds=60,
    )


class Wire:
    """Replaces the network. `routes` maps path -> list of (status, body) answered in order."""

    def __init__(self, routes):
        self.routes = {k: list(v) for k, v in routes.items()}
        self.calls: list[requests.PreparedRequest] = []

    def send(self, session, prepared, **kwargs):
        self.calls.append(prepared)
        path = urlsplit(prepared.url).path
        answer = self.routes[path].pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode()
        response.headers["Content-Type"] = "application/json"
        response.url = prepared.url
        return response

    def hosts(self):
        return {urlsplit(c.url).hostname for c in self.calls}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("T_APP_KEY", KEY)
    monkeypatch.setenv("T_APP_SECRET", SECRET)
    monkeypatch.setenv("T_ACCOUNT", ACCOUNT)
    monkeypatch.chdir(tmp_path)  # the SDK's default log file would land here
    return tmp_path


def install(monkeypatch, routes) -> Wire:
    wire = Wire({"/openapi/config": [(200, {"token_check_enabled": False})], **routes})
    monkeypatch.setattr(requests.Session, "send", lambda s, p, **kw: wire.send(s, p, **kw))
    return wire


def test_host_not_on_allowlist_is_refused_before_any_request(env, monkeypatch):
    wire = install(monkeypatch, {})
    with pytest.raises(AdapterConfigError):
        SdkTransport(settings(env, host="api.webull.com"))
    assert wire.calls == []


def test_missing_credential_names_the_variable_only(env, monkeypatch):
    monkeypatch.delenv("T_ACCOUNT")
    with pytest.raises(AdapterConfigError, match="T_ACCOUNT"):
        SdkTransport(settings(env))


def test_requests_go_only_to_the_configured_host(env, monkeypatch):
    wire = install(monkeypatch, {
        "/trading/orders/get": [(200, {"client_order_id": "ap-1", "price": 1.25})],
        "/trading/orders/place": [(200, {"client_order_id": "ap-1"})],
    })
    transport = SdkTransport(settings(env))
    detail = transport.send(Route.ORDER_DETAIL, {"client_order_id": "ap-1"})
    assert detail.status == 200 and detail.body["price"] == Decimal("1.25")
    transport.send(Route.PLACE, {"new_orders": [{"client_order_id": "ap-1"}]})
    assert wire.hosts() == {HOST}
    get, post = wire.calls[-2:]
    assert parse_qs(urlsplit(get.url).query)["account_id"] == [ACCOUNT]
    assert json.loads(post.body)["account_id"] == ACCOUNT


def test_no_sdk_retries_on_get_or_post(env, monkeypatch):
    wire = install(monkeypatch, {
        "/trading/orders/get": [(500, {"error_code": "INTERNAL_ERROR"})] * 4,
        "/trading/orders/place": [requests.ConnectionError("boom")] * 4,
    })
    transport = SdkTransport(settings(env))
    resp = transport.send(Route.ORDER_DETAIL, {"client_order_id": "ap-1"})
    assert (resp.status, resp.error_code) == (500, "INTERNAL_ERROR")
    with pytest.raises(TransportFailure):
        transport.send(Route.PLACE, {"new_orders": []})
    paths = [urlsplit(c.url).path for c in wire.calls]
    assert paths.count("/trading/orders/get") == 1
    assert paths.count("/trading/orders/place") == 1


def test_error_message_never_carries_the_account_id(env, monkeypatch):
    install(monkeypatch, {
        "/trading/orders/cancel": [(417, {"error_code": "OPENAPI_PARAM_ERR",
                                          "message": f"account {ACCOUNT} order not present"})],
    })
    resp = SdkTransport(settings(env)).send(Route.CANCEL, {"client_order_id": "ap-1"})
    assert resp.status == 417 and ACCOUNT not in resp.message


def test_a_2xx_error_envelope_message_never_carries_the_account_id(env, monkeypatch):
    install(monkeypatch, {
        "/trading/orders/historical-orders/list": [
            (200, {"error_code": "OPENAPI_PARAM_ERR", "message": f"account {ACCOUNT} bad time"})],
    })
    resp = SdkTransport(settings(env)).send(Route.HISTORY, {"start_time": "x"})
    assert resp.error_code == "OPENAPI_PARAM_ERR" and ACCOUNT not in resp.message
    assert "<account>" in resp.message and ACCOUNT not in json.dumps(resp.body, default=str)


def test_sdk_writes_no_logs_stdout_or_files(env, monkeypatch, capsys, caplog):
    monkeypatch.setenv("WEBULL_API_DEBUG", "sdk")  # SDK's own header dump switch
    install(monkeypatch, {
        "/trading/orders/get": [(417, {"error_code": "OPENAPI_PARAM_ERR",
                                       "message": "Order not present"})],
    })
    caplog.set_level(logging.DEBUG)
    transport = SdkTransport(settings(env))
    transport.send(Route.ORDER_DETAIL, {"client_order_id": "ap-1"})
    out = capsys.readouterr()
    text = out.out + out.err + caplog.text
    for canary in (ACCOUNT, SECRET, KEY):
        assert canary not in text
    assert not [r for r in caplog.records if r.name.startswith("webull")]
    assert not list(env.glob("*.log"))


def test_instrument_reads_never_carry_the_account_id(env, monkeypatch):
    wire = install(monkeypatch, {
        "/trading/instruments/stocks/profiles/list": [(200, {"data": []})],
        "/trade/instrument": [(200, {"trade_policy": "ALL"})],
    })
    transport = SdkTransport(settings(env))
    transport.send(Route.PROFILES, {"symbols": "AAA", "category": "US_STOCK"})
    transport.send(Route.TRADE_INSTRUMENT, {"instrument_id": "913"})
    for call in wire.calls[-2:]:
        query = parse_qs(urlsplit(call.url).query)
        assert "account_id" not in query and ACCOUNT not in call.url
    assert parse_qs(urlsplit(wire.calls[-2].url).query)["symbols"] == ["AAA"]


def test_replace_goes_once_to_the_host_with_the_account(env, monkeypatch):
    wire = install(monkeypatch, {
        "/trading/orders/replace": [requests.Timeout("read timed out after send")] * 2,
    })
    transport = SdkTransport(settings(env))
    body = {"modify_orders": [{"client_order_id": "ap-1", "quantity": "1", "stop_price": "9.9"}]}
    with pytest.raises(TransportFailure):
        transport.send(Route.REPLACE, body)
    (post,) = [c for c in wire.calls if urlsplit(c.url).path == "/trading/orders/replace"]
    assert urlsplit(post.url).hostname == HOST and post.method == "POST"
    sent = json.loads(post.body)
    assert sent["account_id"] == ACCOUNT and sent["modify_orders"] == body["modify_orders"]


TOKEN = "CANARY-TOKEN-4417"
CREATE, CHECK = "/auth/tokens/create", "/auth/tokens/check"


def token_answer(status: str) -> tuple[int, dict]:
    return 200, {"token": TOKEN, "expires": 1893456000000, "status": status}


def install_token(monkeypatch, create, checks) -> Wire:
    """Token checking enabled (Production); `create` answers the create call, `checks` the
    polls of the SDK's wait loop, in order."""
    wire = install(monkeypatch, {CREATE: [token_answer(create)],
                                 CHECK: [token_answer(s) for s in checks]})
    wire.routes["/openapi/config"] = [(200, {"token_check_enabled": True})]
    return wire


@pytest.fixture
def sdk_clock(monkeypatch):
    """The SDK's token wait loop runs on a fake clock: no real sleeping in tests."""
    from webull.core.http.initializer.token import token_manager

    class Clock:
        now = 0.0

        def time(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    monkeypatch.setattr(token_manager, "time", Clock())


def test_pending_token_calls_the_hook_once_before_waiting(env, monkeypatch, sdk_clock, capsys):
    wire = install_token(monkeypatch, "PENDING", ["PENDING", "NORMAL"])
    seen_at: list[int] = []
    SdkTransport(settings(env), lambda: seen_at.append(len(wire.calls)))
    paths = [urlsplit(c.url).path for c in wire.calls]
    assert paths.count(CHECK) == 2
    assert seen_at == [paths.index(CREATE) + 1]  # right after create, before the first check
    out = capsys.readouterr()
    assert TOKEN not in out.out + out.err


def test_normal_or_disabled_token_does_not_call_the_hook(env, monkeypatch, sdk_clock):
    calls: list[str] = []
    install_token(monkeypatch, "NORMAL", [])
    SdkTransport(settings(env), lambda: calls.append("x"))
    install(monkeypatch, {})  # token checking disabled (Sandbox)
    SdkTransport(settings(env), lambda: calls.append("x"))
    assert calls == []


@pytest.mark.parametrize("state", ["INVALID", "EXPIRED"])
def test_invalid_or_expired_token_is_a_typed_refusal(env, monkeypatch, sdk_clock, state):
    install_token(monkeypatch, "PENDING", [state])
    with pytest.raises(AdapterConfigError, match="INVALID/EXPIRED") as refused:
        SdkTransport(settings(env), lambda: None)
    assert TOKEN not in str(refused.value)


def test_token_not_confirmed_in_time_is_a_typed_refusal(env, monkeypatch, sdk_clock):
    calls: list[str] = []
    install_token(monkeypatch, "PENDING", ["PENDING"] * 3)
    with pytest.raises(AdapterConfigError, match="not confirmed in the Webull app in time"):
        SdkTransport(settings(env), lambda: calls.append("x"))
    assert calls == ["x"]


def test_a_failing_hook_never_stops_token_creation(env, monkeypatch, sdk_clock, capsys):
    install_token(monkeypatch, "PENDING", ["PENDING", "NORMAL"])

    def hook():
        raise OSError("notifier down")

    SdkTransport(settings(env), hook)  # no exception: the token still becomes usable
    assert "token-pending alert failed (OSError)" in capsys.readouterr().err


# --- The traded account (a paper account's reset gives it a new id) ---------------------------

NEW = "CANARY-NEW-4410"
DENIED = (403, {"error_code": "ACCOUNT_ACCESS_DENIED",
                "message": "Invalid account or insufficient permissions."})


def account_list(*rows):
    return (200, [{"account_id": a, "account_class": c} for a, c in rows])


AFTER_RESET = account_list(("CANARY-CASH-1", "INDIVIDUAL_CASH"), ("CANARY-FUT-2", "FUTURES"),
                           (NEW, "INDIVIDUAL_MARGIN"), ("CANARY-CRYPTO-3", "CRYPTO"))


def named_account(call):
    return parse_qs(urlsplit(call.url).query).get("account_id")


def test_choose_prefers_the_account_in_use_then_the_configured_then_the_one_of_its_class():
    listed = [("A", "INDIVIDUAL_CASH"), ("B", "INDIVIDUAL_MARGIN"), ("C", "FUTURES")]
    assert choose_account(listed, ["C", "A"]) == "C"
    assert choose_account(listed, ["X", "A"]) == "A"
    assert choose_account(listed, ["X", "Y"]) == "B"
    assert choose_account([("A", "INDIVIDUAL_CASH")], ["X"]) is None
    assert choose_account([("B", "INDIVIDUAL_MARGIN"), ("D", "INDIVIDUAL_MARGIN")], ["X"]) is None


def test_an_account_row_without_an_id_is_malformed():
    assert listed_accounts({"data": [{"account_id": "A"}]}) == [("A", "")]
    with pytest.raises(MalformedResponse):
        listed_accounts([{"account_class": "INDIVIDUAL_MARGIN"}])


def test_a_listed_configured_account_stays(env, monkeypatch):
    wire = install(monkeypatch, {
        "/trading/accounts/list": [account_list((ACCOUNT, "INDIVIDUAL_MARGIN"),
                                                (NEW, "INDIVIDUAL_MARGIN"))],
        "/trading/assets/positions/list": [(200, [])]})
    transport = SdkTransport(settings(env))
    transport.resolve_account()
    transport.send(Route.POSITIONS, {})
    assert named_account(wire.calls[-1]) == [ACCOUNT]
    assert transport.is_own_account(ACCOUNT) and not transport.is_own_account(NEW)


def test_after_a_reset_the_one_margin_account_is_traded_and_never_printed(env, monkeypatch,
                                                                          caplog):
    caplog.set_level(logging.DEBUG)
    wire = install(monkeypatch, {
        "/trading/accounts/list": [AFTER_RESET],
        "/trading/assets/positions/list": [(400, {"error_code": "X", "message": f"bad {NEW}"})]})
    transport = SdkTransport(settings(env))
    transport.resolve_account()
    answer = transport.send(Route.POSITIONS, {})
    assert named_account(wire.calls[-1]) == [NEW]
    assert transport.account_id == NEW and transport.is_own_account(NEW)
    assert NEW not in answer.body["message"]
    assert NEW not in caplog.text and ACCOUNT not in caplog.text
    assert "INDIVIDUAL_MARGIN" in caplog.text


def test_no_single_margin_account_refuses_the_start(env, monkeypatch):
    install(monkeypatch, {"/trading/accounts/list": [account_list(
        (NEW, "INDIVIDUAL_MARGIN"), ("CANARY-OTHER-5", "INDIVIDUAL_MARGIN"))]})
    with pytest.raises(AdapterConfigError, match="no account to trade"):
        SdkTransport(settings(env)).resolve_account()


@pytest.mark.parametrize("answer", [(500, {"error_code": "INTERNAL_ERROR"}),
                                    (200, {"data": "nothing"})])
def test_an_unreadable_list_keeps_the_configured_account(env, monkeypatch, answer):
    wire = install(monkeypatch, {"/trading/accounts/list": [answer],
                                 "/trading/assets/positions/list": [(200, [])]})
    transport = SdkTransport(settings(env))
    transport.resolve_account()
    transport.send(Route.POSITIONS, {})
    assert named_account(wire.calls[-1]) == [ACCOUNT]


def test_a_denied_read_during_the_run_re_reads_the_list_at_most_once_per_bound(env, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("tickr.broker.webull.sdk.time.monotonic", lambda: clock[0])
    wire = install(monkeypatch, {
        "/trading/accounts/list": [account_list((ACCOUNT, "INDIVIDUAL_MARGIN")), AFTER_RESET,
                                   AFTER_RESET],
        "/trading/assets/positions/list": [DENIED, DENIED, (200, []), DENIED, DENIED],
        "/trading/orders/place": [DENIED]})
    transport = SdkTransport(settings(env))
    transport.resolve_account()
    lists = lambda: sum(urlsplit(c.url).path == "/trading/accounts/list" for c in wire.calls)  # noqa: E731
    assert transport.send(Route.POSITIONS, {}).status == 403  # within the bound: no re-read
    assert lists() == 1 and transport.account_id == ACCOUNT
    clock[0] += 60
    assert transport.send(Route.POSITIONS, {}).status == 403  # never resent
    assert lists() == 2 and transport.account_id == NEW
    transport.send(Route.POSITIONS, {})
    assert named_account(wire.calls[-1]) == [NEW]
    clock[0] += 60
    transport.send(Route.PLACE, {"new_orders": []})  # a trading request never re-reads
    assert lists() == 2
    transport.send(Route.POSITIONS, {})
    assert lists() == 3 and transport.account_id == NEW  # listed, in use: kept


def test_a_denied_read_before_the_account_was_resolved_reads_no_list(env, monkeypatch):
    wire = install(monkeypatch, {"/trading/assets/positions/list": [DENIED]})
    transport = SdkTransport(settings(env))
    transport.send(Route.POSITIONS, {})
    assert [urlsplit(c.url).path for c in wire.calls][-1] == "/trading/assets/positions/list"
