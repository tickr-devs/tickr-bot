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

from tickr.broker.enrollment import TokenState  # noqa: E402
from tickr.broker.webull import (  # noqa: E402
    AdapterConfigError,
    Route,
    SdkTransport,
    TransportFailure,
    WebullSettings,
)
from tickr.broker.webull.keycheck import (  # noqa: E402
    CheckUnavailable,
    KeyRefused,
    WebullKeyCheck,
)
from tickr.broker.webull.sdk import CandidateSession  # noqa: E402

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
        token_env="T_TOKEN",
        generation_env="T_GENERATION",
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


def test_the_token_that_came_with_an_entered_key_is_the_one_webull_is_asked_about(
        env, monkeypatch, sdk_clock):
    monkeypatch.setenv("T_GENERATION", "3")
    monkeypatch.setenv("T_TOKEN", TOKEN)
    (env / "token").mkdir()
    wire = install_token(monkeypatch, "NORMAL", [])
    SdkTransport(settings(env), lambda: pytest.fail("this token is confirmed already"))
    [create] = [c for c in wire.calls if urlsplit(c.url).path == CREATE]
    assert json.loads(create.body)["token"] == TOKEN


def test_a_token_folder_that_cannot_be_written_refuses_the_start(env, monkeypatch):
    monkeypatch.setenv("T_GENERATION", "3")
    monkeypatch.setenv("T_TOKEN", TOKEN)
    wire = install(monkeypatch, {})
    (env / "token").write_text("a file, not a folder")
    with pytest.raises(AdapterConfigError) as refused:
        SdkTransport(settings(env))
    assert TOKEN not in str(refused.value) and wire.calls == []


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


# --- A key that is only being checked ------------------------------------------------------

ACCOUNTS = "/trading/accounts/list"
LISTED = [{"account_id": ACCOUNT, "account_number": "5XA14821", "account_label": "Margin",
           "account_class": "INDIVIDUAL_MARGIN"}]


def candidate(tmp_path, **changes) -> CandidateSession:
    return CandidateSession(settings(tmp_path, **changes), KEY, SECRET)


def test_a_candidate_key_is_checked_without_waiting_and_leaves_nothing_on_disk(
        env, monkeypatch, capsys):
    for name in ("T_APP_KEY", "T_APP_SECRET", "T_ACCOUNT"):
        monkeypatch.delenv(name)  # the key comes from the owner, never from the environment
    wire = install_token(monkeypatch, "PENDING", ["PENDING", "NORMAL"])
    wire.routes[ACCOUNTS] = [(200, LISTED)]
    check = WebullKeyCheck(candidate(env))
    assert check.begin() is TokenState.PENDING
    assert check.poll() is TokenState.PENDING
    assert check.poll() is TokenState.APPROVED
    assert [a.account_id for a in check.accounts()] == [ACCOUNT]
    assert [urlsplit(c.url).path for c in wire.calls] \
        == ["/openapi/config", CREATE, CHECK, CHECK, ACCOUNTS]
    assert wire.hosts() == {HOST}
    assert wire.calls[-1].headers["x-access-token"] == TOKEN
    assert list(env.iterdir()) == []
    out = capsys.readouterr()
    assert not any(secret in out.out + out.err for secret in (KEY, SECRET, TOKEN, ACCOUNT))


@pytest.mark.parametrize(("answer", "raised"), [
    ((401, {"error_code": "UNAUTHORIZED", "message": TOKEN}), KeyRefused),
    ((403, {"error_code": "FORBIDDEN"}), KeyRefused),
    ((429, {"error_code": "TOO_MANY_REQUESTS"}), CheckUnavailable),
    ((500, {"error_code": "INTERNAL_ERROR"}), CheckUnavailable),
    ((200, ["not a token"]), CheckUnavailable),
    ((200, {"token": "", "status": "NORMAL"}), CheckUnavailable),
    (requests.ConnectionError(TOKEN), CheckUnavailable)])
def test_an_answer_that_is_no_token_is_one_of_two_causes(env, monkeypatch, answer, raised):
    wire = install(monkeypatch, {CREATE: [answer]})
    with pytest.raises(raised) as refused:
        candidate(env).create_token()
    assert len(wire.calls) == 1  # never retried
    assert TOKEN not in str(refused.value) and refused.value.__context__ is None


@pytest.mark.parametrize(("body", "needed"), [
    ({"token_check_enabled": False}, False), ({"token_check_enabled": True}, True),
    ({}, None), ({"error_code": "X"}, None), ({"token_check_enabled": "false"}, None),
    ({"token_check_enabled": None}, None), ({"token_check_enabled": 0}, None)])
def test_only_a_plain_yes_or_no_says_whether_a_token_is_needed(env, monkeypatch, body, needed):
    wire = install(monkeypatch, {"/openapi/config": [(200, body)]})
    if needed is None:
        with pytest.raises(CheckUnavailable):
            candidate(env).token_needed()
    else:
        assert candidate(env).token_needed() is needed
    assert len(wire.calls) == 1


def test_a_candidate_never_goes_to_another_host(env, monkeypatch):
    wire = install(monkeypatch, {})
    with pytest.raises(AdapterConfigError):
        candidate(env, host="api.webull.com")
    assert wire.calls == []


# --- The traded account (chosen by the adapter) ---------------------------------------------

NEW = "CANARY-NEW-4410"


def test_a_used_account_is_named_and_every_id_ever_used_stays_scrubbed(env, monkeypatch):
    wire = install(monkeypatch, {"/trading/assets/positions/list": [
        (400, {"error_code": "X", "message": f"old {ACCOUNT} new {NEW}"})] * 2})
    transport = SdkTransport(settings(env))
    assert transport.account_id == transport.configured_account == ACCOUNT
    transport.use_account(NEW)
    answer = transport.send(Route.POSITIONS, {})
    assert parse_qs(urlsplit(wire.calls[-1].url).query)["account_id"] == [NEW]
    assert answer.body["message"] == "old <account> new <account>"
    assert transport.is_own_account(NEW) and not transport.is_own_account(ACCOUNT)
    assert transport.configured_account == ACCOUNT


def test_the_events_subscribe_the_account_the_adapter_names_now(env):
    from types import SimpleNamespace

    from tickr.broker.webull.adapter import WebullBroker
    from tickr.broker.webull.events import (
        SdkTradeEventsSource,
        TradeEventsSettings,
        trade_events_source_from_config,
    )

    events = TradeEventsSettings("events.example", 443, frozenset({"events.example"}),
                                 "T_APP_KEY", "T_APP_SECRET", "T_ACCOUNT")
    chosen: list[str | None] = [None]
    source = SdkTradeEventsSource(events, lambda: chosen[0])
    assert source._subscribed_account() == ACCOUNT  # no answer: the configured account
    chosen[0] = NEW
    assert source._subscribed_account() == NEW
    assert source._scrub(f"{ACCOUNT} and {NEW}") == "<account> and <account>"
    assert SdkTradeEventsSource(events)._subscribed_account() == ACCOUNT

    connection = SimpleNamespace(events_host="events.example", events_port=443,
                                 hosts=frozenset({"events.example"}),
                                 app_key_variable="T_APP_KEY",
                                 app_secret_variable="T_APP_SECRET", account_variable="T_ACCOUNT")
    run_broker = WebullBroker.__new__(WebullBroker)
    run_broker.traded_account = lambda: NEW  # type: ignore[method-assign]
    config = SimpleNamespace(connection=connection)
    assert trade_events_source_from_config(config, run_broker)._subscribed_account() == NEW
    assert trade_events_source_from_config(config)._subscribed_account() == ACCOUNT
