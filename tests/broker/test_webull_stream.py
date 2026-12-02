"""L1 stream: StreamSession (SDK-free) and SdkQuoteStream wiring.

Frames are shaped like the SDK 3.0.3 QuoteResult (basic{symbol, timestamp}, bids[], asks[] with
Decimal price and string size); no real frame has been recorded yet.
"""

from __future__ import annotations

import ast
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest

from tickr.broker.base import RateLimited
from tickr.broker.budget import RequestBudget, RouteLimit
from tickr.broker.webull import (
    STREAM_SUBSCRIBE_PATH,
    STREAM_TOO_MANY_SYMBOLS,
    AdapterConfigError,
    MalformedResponse,
    StreamSession,
    StreamSettings,
    WebullMarketData,
    notice_from_stream,
    quote_from_stream,
    subscribe_error,
    trade_from_stream,
)
from tickr.data.base import MarketDataError, StreamNotice, SubscriptionLimit
from tickr.data.health import StreamHealth, StreamState

NOW = datetime(2026, 11, 13, 15, 0, tzinfo=UTC)
MS = int(NOW.timestamp() * 1000)


def frame(symbol="AAA", bid="10.00", ask="10.02", ts=MS, bids=None, asks=None):
    side = lambda price, size: SimpleNamespace(price=None if price is None else D(price),  # noqa: E731
                                               size=size)
    return SimpleNamespace(
        basic=SimpleNamespace(symbol=symbol, instrument_id="1", timestamp=ts,
                              trading_session="CORE"),
        bids=[side(bid, "300")] if bids is None else bids,
        asks=[side(ask, "200")] if asks is None else asks,
    )


class Recorder:
    def __init__(self) -> None:
        self.quotes: list = []
        self.transport: list = []
        self.notices: list = []
        self.trades: list = []
        self.refused: list = []

    def on_quote(self, q):
        self.quotes.append(q)

    def on_notice(self, n):
        self.notices.append(n)

    def on_transport(self, up, at, detail):
        self.transport.append((up, detail))

    def on_trade(self, t):
        self.trades.append(t)

    def on_trade_refused(self, error):
        self.refused.append(type(error).__name__)


def session(limit=30, max_symbols=100):
    errors: list = []
    budget = RequestBudget(RouteLimit(limit, 60, 60), clock=lambda: 0.0)
    s = StreamSession(budget, lambda: NOW, lambda where, exc: errors.append((where, exc)),
                      max_symbols=max_symbols)
    sent: list = []
    s.bind(lambda syms: sent.append(("sub", syms)), lambda syms: sent.append(("unsub", syms)),
           lambda: sent.append(("reconnect", [])))
    return s, sent, errors, budget


def test_quote_from_stream():
    q = quote_from_stream(frame(), NOW)
    assert (q.symbol, q.bid, q.ask, q.bid_size, q.ask_size) == ("AAA", D("10.00"), D("10.02"),
                                                                 D(300), D(200))
    assert q.provider_time == NOW and q.receipt_time == NOW
    assert quote_from_stream(frame(bids=[]), NOW) is None
    assert quote_from_stream(frame(ask=None), NOW) is None
    with pytest.raises(MalformedResponse):
        quote_from_stream(frame(symbol=""), NOW)
    with pytest.raises(MalformedResponse):
        quote_from_stream(frame(ts=0), NOW)


def test_every_connect_resubscribes_the_full_set_before_up():
    s, sent, _, _ = session()
    rec = Recorder()
    s.subscribe(["BBB", "AAA"], rec)  # not connected: nothing sent yet
    assert sent == [] and not s.up
    s.on_connected()
    assert sent == [("sub", ["AAA", "BBB"])] and s.up
    s.subscribe(["CCC", "AAA"], rec)  # connected: only the new symbol
    s.on_disconnected("disconnected (rc=7)")
    assert not s.up
    s.on_connected()
    assert sent[-1] == ("sub", ["AAA", "BBB", "CCC"])
    assert rec.transport == [(True, "connected, 2 symbol(s) subscribed"),
                             (False, "disconnected (rc=7)"),
                             (True, "connected, 3 symbol(s) subscribed")]
    assert sent[1] == ("sub", ["CCC"])


def test_unsubscribe_while_connected():
    s, sent, _, _ = session()
    s.subscribe(["AAA", "BBB"], Recorder())
    s.on_connected()
    s.unsubscribe(["BBB", "ZZZ"])
    assert sent[-1] == ("unsub", ["BBB"]) and s.symbols == {"AAA"}


def test_resubscribe_failure_reports_down_and_reconnects_without_raising():
    s, sent, errors, budget = session(limit=1)
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    budget.take(STREAM_SUBSCRIBE_PATH)
    s.on_connected()  # must not raise into the provider thread
    assert sent == [("reconnect", [])] and not s.up
    assert rec.transport == [(False, "resubscribe failed (BudgetExhausted); reconnecting")]
    assert [(w, type(e).__name__) for w, e in errors] == [("subscribe", "BudgetExhausted")]
    assert isinstance(errors[0][1], RateLimited)


def test_sdk_http_failure_while_resubscribing_is_caught():
    s, _, errors, _ = session()

    def boom(symbols):
        raise RuntimeError("HTTP 500")

    s.bind(boom, lambda syms: None, lambda: errors.append(("reconnect", None)))
    s.subscribe(["AAA"], Recorder())
    s.on_connected()
    assert not s.up and [w for w, _ in errors] == ["subscribe", "reconnect"]


def test_subscribe_racing_with_connect_is_sent_before_up():
    s, sent, _, _ = session()
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    raced = {"done": False}

    def send(symbols):
        sent.append(("sub", symbols))
        if not raced["done"]:  # the bot subscribes while the connect is resubscribing
            raced["done"] = True
            s.subscribe(["BBB"], rec)
            s.unsubscribe(["AAA"])

    s.bind(send, lambda syms: sent.append(("unsub", syms)), lambda: None)
    s.on_connected()
    assert sent == [("sub", ["AAA"]), ("unsub", ["AAA"]), ("sub", ["BBB"])]  # freed slot first
    assert s.up and rec.transport == [(True, "connected, 1 symbol(s) subscribed")]


def test_messages_reach_the_listener_only_for_wanted_symbols_and_notices():
    s, _, errors, _ = session()
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    s.on_connected()
    s.on_message("quote", frame("AAA"))
    s.on_message("quote", frame("ZZZ"))
    s.on_message("quote", frame("AAA", bids=[]))
    s.on_message("notice", {"type": "1001", "drop": 0, "rtt": 43, "sent": 0})
    s.on_message("snapshot", object())
    assert [q.symbol for q in rec.quotes] == ["AAA"]
    assert rec.notices == [StreamNotice(NOW, 0, 43, 0)]
    s.on_message("notice", {"type": "1002", "content": "preempted"})
    assert rec.transport[-1] == (False, "entitlement taken by another device (notice 1002)")
    assert not s.up and errors == []


def test_bad_frames_and_listener_errors_never_raise_into_the_provider_thread():
    s, _, errors, _ = session()

    class Broken(Recorder):
        def on_quote(self, q):
            raise OSError("disk full")

    s.subscribe(["AAA"], Broken())
    s.on_connected()
    s.on_message("quote", frame("AAA"))
    s.on_message("quote", frame(""))
    assert [w for w, _ in errors] == ["quote", "quote"]


def test_notice_counters_from_the_recorded_probe_payloads():
    events = json.loads((FIXTURES / "streaming_subscribe_capacity_ramp.json").read_text())
    payloads = [ast.literal_eval(e["payload"]) for e in events["events"]
                if e.get("topic") == "notice"]
    assert [notice_from_stream(p, NOW) for p in payloads] == [StreamNotice(NOW, 0, 43, 0),
                                                              StreamNotice(NOW, 0, 42, 0)]
    assert notice_from_stream({"drop": "2", "rtt": 7, "sent": 9}, NOW) == StreamNotice(
        NOW, 2, 7, 9)


@pytest.mark.parametrize("payload", [
    {"rtt": 5, "sent": 0},
    {"drop": None, "rtt": 5, "sent": 0},
    {"drop": 0, "rtt": 5.0, "sent": 0},
    {"drop": 0, "rtt": True, "sent": 0},
    {"drop": 0, "rtt": "fast", "sent": 0},
    {"drop": -1, "rtt": 5, "sent": 0},
    {"drop": 0, "rtt": "4.5", "sent": 0},
])
def test_malformed_notice_is_recorded_and_the_stream_carries_on(payload):
    with pytest.raises(MalformedResponse):
        notice_from_stream(payload, NOW)
    s, _, errors, _ = session()
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    s.on_connected()
    s.on_message("notice", {"type": "1001", **payload})
    s.on_message("quote", frame("AAA"))
    assert [(w, type(e)) for w, e in errors] == [("notice", MalformedResponse)]
    assert rec.notices == [] and [q.symbol for q in rec.quotes] == ["AAA"] and s.up


def test_one_listener_per_session():
    s, _, _, _ = session()
    s.subscribe(["A"], Recorder())
    with pytest.raises(MarketDataError, match="FanOut"):
        s.subscribe(["B"], Recorder())


def test_drives_stream_health_end_to_end():
    s, _, _, _ = session()
    health = StreamHealth(quiet_after=timedelta(seconds=5))
    health.track(["AAA"])
    s.subscribe(["AAA"], health)
    assert health.state("AAA", NOW) is StreamState.LOST
    s.on_connected()
    assert health.state("AAA", NOW) is StreamState.QUIET
    s.on_message("quote", frame("AAA"))
    assert health.state("AAA", NOW) is StreamState.FRESH
    s.on_message("notice", {"type": "1002"})
    assert health.state("AAA", NOW) is StreamState.LOST


def test_market_data_delegates_to_stream_or_refuses():
    budget = RequestBudget(RouteLimit(30, 60, 60), clock=lambda: 0.0)
    plain = WebullMarketData(None, budget, "US_STOCK", "DAY_1", "VOLUME", 100,  # type: ignore
                             utc_now=lambda: NOW)
    with pytest.raises(MarketDataError):
        plain.subscribe(["A"], Recorder())
    s, _, _, _ = session()
    md = WebullMarketData(None, budget, "US_STOCK", "DAY_1", "VOLUME", 100,  # type: ignore
                          utc_now=lambda: NOW, stream=s)
    md.subscribe(["A"], Recorder())
    md.unsubscribe(["A"])
    assert s.symbols == frozenset()


# ---------------------------------------------------------------- SDK wiring (optional dep)


def _settings(tmp_path, mqtt="data-api.sandbox.webull.com"):
    allowed = frozenset({"api.sandbox.webull.com", "data-api.sandbox.webull.com"})
    return StreamSettings(mqtt_host=mqtt, mqtt_port=1883, http_host="api.sandbox.webull.com",
                          allowed_hosts=allowed, region_id="us",
                          token_dir=str(tmp_path / "token"), app_key_env="T_APP_KEY",
                          app_secret_env="T_APP_SECRET", category="US_STOCK",
                          reconnect_delay_seconds=0.0, max_symbols=100)


def test_sdk_stream_refuses_host_outside_allowlist(tmp_path):
    from tickr.broker.webull import SdkQuoteStream
    s, _, _, _ = session()
    with pytest.raises(AdapterConfigError, match="allowlist"):
        SdkQuoteStream(_settings(tmp_path, mqtt="evil.example.com"), s)


def test_sdk_stream_wires_callbacks(tmp_path, monkeypatch, capsys):
    pytest.importorskip("webull")
    from tickr.broker.webull import SdkQuoteStream
    monkeypatch.setenv("T_APP_KEY", "CANARY-KEY")
    monkeypatch.setenv("T_APP_SECRET", "CANARY-SECRET")
    monkeypatch.chdir(tmp_path)
    s = StreamSession(RequestBudget(RouteLimit(30, 60, 60), clock=lambda: 0.0), lambda: NOW,
                      lambda w, e: None, max_symbols=100)
    stream = SdkQuoteStream(_settings(tmp_path), s)
    client = stream._client
    calls: list = []
    monkeypatch.setattr(client, "subscribe",
                        lambda symbols, category, types: calls.append((symbols, category, types)))
    rec = Recorder()
    stream.subscribe(["AAA"], rec)
    client.on_connect_success(client, None, "sid")
    assert calls == [(["AAA"], "US_STOCK", ["QUOTE"])] and s.up
    client.on_quotes_message(client, "quote", frame("AAA"))
    assert stream.set_ticks(["AAA"], 0) == (["AAA"], [])
    assert calls[-1] == (["AAA"], "US_STOCK", ["TICK"])
    client.on_quotes_message(client, "tick", tick("AAA"))
    assert [t.symbol for t in rec.trades] == ["AAA"]
    client.on_disconnect(client, None, 7)
    assert [q.symbol for q in rec.quotes] == ["AAA"]
    assert rec.transport[-1] == (False, "disconnected (rc=7)")
    out = capsys.readouterr()
    assert "CANARY" not in out.out + out.err
    assert not list(tmp_path.glob("*.log"))


def test_sdk_stream_reconnects_after_the_loop_ends(tmp_path, monkeypatch):
    pytest.importorskip("webull")
    from tickr.broker.webull import SdkQuoteStream
    monkeypatch.setenv("T_APP_KEY", "k")
    monkeypatch.setenv("T_APP_SECRET", "s")
    monkeypatch.chdir(tmp_path)
    s = StreamSession(RequestBudget(RouteLimit(30, 60, 60), clock=lambda: 0.0), lambda: NOW,
                      lambda w, e: None, max_symbols=100)
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    stream = SdkQuoteStream(_settings(tmp_path), s)
    runs: list = []

    def loop(logger_enable=True):
        runs.append(logger_enable)
        if len(runs) == 1:
            raise RuntimeError("gave up")
        stream._stopping.set()  # second run: stop() from the bot

    monkeypatch.setattr(stream._client, "connect_and_loop_forever", loop)
    stream._run()
    assert runs == [False, False]
    assert [d for _, d in rec.transport] == ["stream loop stopped (RuntimeError)",
                                             "stream loop exited"]


def test_subscribe_failure_while_up_marks_down_reconnects_and_raises():
    s, sent, errors, budget = session(limit=1)
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    s.on_connected()  # uses the only subscribe slot
    with pytest.raises(RateLimited):
        s.subscribe(["BBB"], rec)
    assert not s.up and sent[-1] == ("reconnect", [])
    assert rec.transport[-1] == (False, "resubscribe failed (BudgetExhausted); reconnecting")
    assert [w for w, _ in errors] == ["subscribe"]
    # Rolled back: the next connect resubscribes only what was in sync, so a refused symbol
    # can never keep the stream down; the caller (runtime.market) asks for BBB again.
    assert s.symbols == {"AAA"}


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "webull" / "market_data"


class ProviderLimit(Exception):
    """Shaped like the SDK's ServerException for the M3 refusal."""

    error_code = STREAM_TOO_MANY_SYMBOLS
    http_status = 417


def test_m3_recorded_limit_is_100_cumulative_and_refusal_is_417():
    events = json.loads((FIXTURES / "streaming_subscribe_capacity_ramp.json").read_text("utf-8"))
    subs = [e for e in events["events"] if e["kind"] == "subscribe"]
    assert max(e["accepted_total"] for e in subs if e["ok"]) == 100
    refused = [e for e in subs if not e["ok"]]
    assert len(refused) == 1 and refused[0]["http_status"] == 417
    assert refused[0]["error"]["code"] == STREAM_TOO_MANY_SYMBOLS
    assert refused[0]["sent"] < 100  # a small request is refused: the limit is cumulative


def test_subscribe_past_the_configured_limit_is_refused_before_sending():
    s, sent, errors, _ = session(max_symbols=3)
    rec = Recorder()
    s.subscribe(["A", "B"], rec)
    s.on_connected()
    with pytest.raises(SubscriptionLimit) as caught:
        s.subscribe(["C", "D"], rec)
    assert caught.value.symbols == ("C", "D") and not caught.value.by_provider
    assert s.symbols == {"A", "B"} and s.up
    assert sent == [("sub", ["A", "B"])]
    s.subscribe(["B", "C"], rec)  # B already counted: exactly at the limit is fine
    assert s.symbols == {"A", "B", "C"}


def test_provider_limit_under_our_cap_reconnects_and_raises():
    s, sent, errors, _ = session()
    rec = Recorder()

    def refuse_second(symbols):
        sent.append(("sub", symbols))
        if "B" in symbols:
            raise subscribe_error(ProviderLimit(), symbols, 100)

    s.bind(refuse_second, lambda symbols: None, lambda: sent.append(("reconnect", [])))
    s.subscribe(["A"], rec)
    s.on_connected()
    with pytest.raises(SubscriptionLimit) as caught:
        s.subscribe(["B"], rec)  # 2 symbols, far under the local cap of 100
    assert caught.value.by_provider and caught.value.symbols == ("B",)
    assert not s.up and s.symbols == {"A"}  # B rolled back; a fresh connection resets the count
    assert sent[-1] == ("reconnect", [])
    assert rec.transport[-1][0] is False and "SubscriptionLimit" in rec.transport[-1][1]
    assert [where for where, _ in errors] == ["subscribe"]
    s.on_connected()  # the reconnect resubscribes A only
    assert s.up and sent[-1] == ("sub", ["A"])


def test_subscribe_error_maps_only_the_limit_code():
    other = RuntimeError("HTTP 500")
    assert subscribe_error(other, ["A"], 100) is other
    mapped = subscribe_error(ProviderLimit(), ["A"], 100)
    assert isinstance(mapped, SubscriptionLimit) and mapped.limit == 100


def test_sdk_stream_maps_417_to_subscription_limit(tmp_path, monkeypatch):
    pytest.importorskip("webull")
    from tickr.broker.webull import SdkQuoteStream
    monkeypatch.setenv("T_APP_KEY", "k")
    monkeypatch.setenv("T_APP_SECRET", "s")
    monkeypatch.chdir(tmp_path)
    s = StreamSession(RequestBudget(RouteLimit(30, 60, 60), clock=lambda: 0.0), lambda: NOW,
                      lambda w, e: None, max_symbols=100)
    stream = SdkQuoteStream(_settings(tmp_path), s)
    client = stream._client
    calls: list = []

    def subscribe(symbols, category, types):
        calls.append(symbols)
        if len(calls) > 1:
            raise ProviderLimit()

    monkeypatch.setattr(client, "subscribe", subscribe)
    listener = Recorder()
    stream.subscribe(["AAA"], listener)
    client.on_connect_success(client, None, "sid")
    with pytest.raises(SubscriptionLimit):
        stream.subscribe(["BBB"], listener)
    assert not s.up and s.symbols == {"AAA"}


class CappedProvider:
    """Counts the current subscribed set like Webull (probes M3/M3b) and refuses past `cap`."""

    def __init__(self, cap: int) -> None:
        self.cap = cap
        self.live: set[str] = set()
        self.calls: list = []

    def subscribe(self, symbols):
        self.calls.append(("sub", list(symbols)))
        if len(self.live | set(symbols)) > self.cap:
            raise subscribe_error(ProviderLimit(), symbols, self.cap)
        self.live.update(symbols)

    def unsubscribe(self, symbols):
        self.calls.append(("unsub", list(symbols)))
        self.live.difference_update(symbols)


def test_m3b_recorded_unsubscribe_frees_slots():
    events = json.loads((FIXTURES / "streaming_subscribe_slot_reuse.json").read_text("utf-8"))
    steps = {e["label"]: e for e in events["events"] if e["kind"] == "step"}
    assert all(e["ok"] and e["http_status"] == 200 for e in steps.values())
    assert steps["1-subscribe-100"]["count"] == 100
    assert steps["3-subscribe-20-new-after-explicit-unsubscribe"]["ok"]
    assert steps["5-subscribe-100-new-after-unsubscribe-all"]["count"] == 100


def test_rotation_at_the_cap_unsubscribes_before_subscribing():
    s, _, errors, _ = session(max_symbols=3)
    provider = CappedProvider(3)
    s.bind(provider.subscribe, provider.unsubscribe, lambda: None)
    rec = Recorder()
    s.subscribe(["A", "B", "C"], rec)
    s.on_connected()
    s.unsubscribe(["A"])
    s.subscribe(["D"], rec)  # rotation within one connection, full all the time
    assert provider.live == {"B", "C", "D"} and s.up and errors == []
    # Both directions in one sync (e.g. a resync after a race): the freed slot comes first.
    with s._lock:
        s._symbols = {"C", "D", "E"}
    assert s._sync()
    assert provider.calls[-2:] == [("unsub", ["B"]), ("sub", ["E"])]
    assert provider.live == {"C", "D", "E"}


def test_optional_subscribe_sends_only_its_symbols_and_joins_the_resubscribe():
    s, sent, _, _ = session()
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    with pytest.raises(MarketDataError):
        s.subscribe_optional(["OBS"], rec, 0)  # not connected: refused, nothing queued
    s.on_connected()
    s.subscribe_optional(["OBS", "AAA"], rec, 0)
    assert sent == [("sub", ["AAA"]), ("sub", ["OBS"])] and s.symbols == {"AAA", "OBS"}
    s.on_disconnected("blip")
    s.on_connected()
    assert sent[-1] == ("sub", ["AAA", "OBS"])


def test_a_failed_optional_subscribe_never_reconnects():
    s, sent, errors, _ = session()
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    s.on_connected()

    def refuse(symbols):
        raise RuntimeError("HTTP 500")

    s._send_subscribe = refuse
    with pytest.raises(MarketDataError):
        s.subscribe_optional(["OBS"], rec, 0)
    assert s.up and s.symbols == {"AAA"} and ("reconnect", []) not in sent
    assert [where for where, _ in errors] == ["subscribe-optional"]
    assert rec.transport == [(True, "connected, 1 symbol(s) subscribed")]


def test_optional_requests_leave_the_budget_reserve_free():
    s, sent, _, budget = session(limit=3)
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    s.on_connected()  # 1 of 3 subscribe requests used
    with pytest.raises(MarketDataError):
        s.subscribe_optional(["OBS"], rec, 2)  # would leave fewer than 2 free
    s.subscribe_optional(["OBS"], rec, 1)
    assert sent == [("sub", ["AAA"]), ("sub", ["OBS"])] and s.up


def test_optional_subscribe_respects_the_symbol_limit():
    s, sent, _, _ = session(max_symbols=1)
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    s.on_connected()
    with pytest.raises(SubscriptionLimit):
        s.subscribe_optional(["OBS"], rec, 0)
    assert sent == [("sub", ["AAA"])]


def test_a_failed_optional_unsubscribe_drops_the_symbols_without_reconnecting():
    s, sent, errors, _ = session()
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    s.on_connected()
    s.subscribe_optional(["OBS"], rec, 0)

    def refuse(symbols):
        raise RuntimeError("HTTP 500")

    s._send_unsubscribe = refuse
    with pytest.raises(MarketDataError):
        s.unsubscribe_optional(["OBS"], 0)
    assert s.up and s.symbols == {"AAA"} and ("reconnect", []) not in sent
    s.on_disconnected("blip")
    s.on_connected()
    assert sent[-1] == ("sub", ["AAA"])


def test_after_a_failed_optional_send_the_next_optional_subscribe_cleans_up_first():
    s, sent, _, _ = session()
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    s.on_connected()
    good = s._send_subscribe

    def lost(symbols):
        raise RuntimeError("timeout: answer lost")

    s._send_subscribe = lost
    with pytest.raises(MarketDataError):
        s.subscribe_optional(["OBS"], rec, 0)
    s._send_subscribe = good
    s.subscribe_optional(["OB2"], rec, 0)  # unsubscribes the maybe-held OBS first
    assert sent[-2:] == [("unsub", ["OBS"]), ("sub", ["OB2"])] and s.up
    assert s.symbols == {"AAA", "OB2"} and ("reconnect", []) not in sent


def test_a_required_sync_never_sends_maybe_held_symbols():
    s, sent, _, _ = session()
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    s.on_connected()

    def lost(symbols):
        raise RuntimeError("timeout: answer lost")

    good, s._send_subscribe = s._send_subscribe, lost
    with pytest.raises(MarketDataError):
        s.subscribe_optional(["OBS"], rec, 0)
    s._send_subscribe = good
    s.subscribe(["BBB"], rec)  # a failure here would reconnect: it must not carry OBS
    assert sent[-1] == ("sub", ["BBB"]) and ("unsub", ["OBS"]) not in sent and s.up
    s.on_disconnected("blip")
    s.on_connected()  # a new connection forgets maybe-held symbols
    s.subscribe_optional(["OB2"], rec, 0)
    assert sent[-1] == ("sub", ["OB2"])


def test_a_failed_cleanup_refuses_the_optional_subscribe_without_reconnecting():
    s, sent, _, _ = session()
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    s.on_connected()
    s.subscribe_optional(["OBS"], rec, 0)

    def refuse(symbols):
        raise RuntimeError("HTTP 500")

    s._send_unsubscribe = refuse
    with pytest.raises(MarketDataError):
        s.unsubscribe_optional(["OBS"], 0)
    with pytest.raises(MarketDataError):  # cleanup of OBS fails again: nothing new is sent
        s.subscribe_optional(["OB2"], rec, 0)
    assert ("sub", ["OB2"]) not in sent and s.up and ("reconnect", []) not in sent


def test_a_refused_optional_unsubscribe_stays_counted_until_removed():
    s, sent, _, _ = session(limit=3, max_symbols=2)
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    s.on_connected()
    s.subscribe_optional(["OBS"], rec, 0)
    with pytest.raises(MarketDataError):
        s.unsubscribe_optional(["OBS"], 5)  # refused for the reserve: nothing sent
    assert ("unsub", ["OBS"]) not in sent and s.symbols == {"AAA"}
    with pytest.raises(MarketDataError):  # the cleanup is refused for the reserve too
        s.subscribe_optional(["OB2"], rec, 5)


def test_a_required_subscribe_clears_maybe_held_symbols_that_would_pass_the_cap():
    s, sent, _, _ = session(max_symbols=2)
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    s.on_connected()

    def lost(symbols):
        raise RuntimeError("timeout: answer lost")

    good, s._send_subscribe = s._send_subscribe, lost
    with pytest.raises(MarketDataError):
        s.subscribe_optional(["OBS"], rec, 0)
    s._send_subscribe = good
    s.subscribe(["BBB"], rec)  # AAA + BBB + maybe-held OBS > 2: OBS is unsubscribed first
    assert sent[-2:] == [("unsub", ["OBS"]), ("sub", ["BBB"])] and s.up


def test_a_maybe_held_symbol_sent_by_a_required_subscribe_is_no_longer_maybe_held():
    s, sent, _, _ = session()
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    s.on_connected()

    def lost(symbols):
        raise RuntimeError("timeout: answer lost")

    good, s._send_subscribe = s._send_subscribe, lost
    with pytest.raises(MarketDataError):
        s.subscribe_optional(["OBS"], rec, 0)
    s._send_subscribe = good
    s.subscribe(["OBS"], rec)  # the position now needs it
    s.unsubscribe(["OBS"])
    s.subscribe_optional(["OB2"], rec, 0)  # no redundant cleanup of OBS
    assert sent[-1] == ("sub", ["OB2"]) and sent.count(("unsub", ["OBS"])) == 1


# -- TICK (stream trades) ---------------------------------------------------------------------


def tick(symbol="AAA", price="10.01", volume="40", ts=MS, session_label="RTH", side="N",
         clock="10:00:00"):
    """Shaped like the SDK 3.0.3 TickResult (probe K, docs/webull-facts.md)."""
    return SimpleNamespace(
        basic=SimpleNamespace(symbol=symbol, instrument_id="1", timestamp=ts,
                              trading_session=session_label),
        time=clock, price=None if price is None else D(price), volume=volume, side=side)


def ticks_session(**kw):
    s, sent, errors, budget = session(**kw)
    s.bind_ticks(lambda subscribe, syms: sent.append(("tick-sub" if subscribe else "tick-unsub",
                                                      syms)))
    return s, sent, errors, budget


def test_trade_from_stream_keeps_the_message_as_received():
    t = trade_from_stream(tick(price="2.843"), NOW)
    assert (t.symbol, t.price, t.volume, t.side, t.session, t.clock_time) == (
        "AAA", D("2.843"), D(40), "N", "RTH", "10:00:00")
    assert t.provider_time == NOW and t.receipt_time == NOW


@pytest.mark.parametrize("bad", [dict(price=None), dict(price="0"), dict(volume="-1"),
                                 dict(ts=None), dict(symbol="")])
def test_a_malformed_trade_is_refused(bad):
    with pytest.raises(MalformedResponse):
        trade_from_stream(tick(**bad), NOW)


def test_ticks_are_held_only_for_quote_symbols_on_a_live_stream():
    s, sent, errors, _ = ticks_session()
    rec = Recorder()
    s.subscribe(["AAA", "BBB"], rec)
    with pytest.raises(MarketDataError):
        s.set_ticks(["AAA"], 0)  # not connected
    s.on_connected()
    assert s.set_ticks(["AAA", "ZZZ"], 0) == (["AAA"], [])  # ZZZ has no quote subscription
    assert s.set_ticks(["BBB"], 0) == (["BBB"], ["AAA"])
    assert sent[-2:] == [("tick-unsub", ["AAA"]), ("tick-sub", ["BBB"])]  # unsubscribe first
    s.on_message("tick", tick("BBB"))
    s.on_message("tick", tick("AAA"))  # no longer held for trades
    assert [t.symbol for t in rec.trades] == ["BBB"] and errors == []


def test_a_failed_tick_request_never_touches_the_quotes_or_the_connection():
    s, sent, errors, _ = session()
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    s.on_connected()

    def refuse(subscribe, syms):
        raise RuntimeError("HTTP 417")

    s.bind_ticks(refuse)
    with pytest.raises(MarketDataError):
        s.set_ticks(["AAA"], 0)
    assert s.up and ("reconnect", []) not in sent and rec.transport[-1][0]
    assert [w for w, _ in errors] == ["ticks-subscribe"]
    s.on_message("tick", tick("AAA"))  # not acknowledged: not delivered
    s.on_message("quote", frame("AAA"))
    assert rec.trades == [] and [q.symbol for q in rec.quotes] == ["AAA"]


def test_tick_requests_leave_the_budget_reserve_free():
    s, sent, _, budget = ticks_session(limit=3)
    s.subscribe(["AAA"], Recorder())
    s.on_connected()  # one subscribe request of three
    with pytest.raises(MarketDataError):
        s.set_ticks(["AAA"], 2)
    assert sent == [("sub", ["AAA"])]


def test_a_new_connection_holds_no_ticks_until_asked_again():
    s, sent, _, _ = ticks_session()
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    s.on_connected()
    s.set_ticks(["AAA"], 0)
    s.on_disconnected("disconnected (rc=7)")
    s.on_connected()
    assert sent[-1] == ("sub", ["AAA"])  # the quotes come back by themselves, TICK does not
    s.on_message("tick", tick("AAA"))
    assert rec.trades == []
    assert s.set_ticks(["AAA"], 0) == (["AAA"], [])


def test_bad_ticks_are_counted_by_the_listener_never_one_error_each():
    s, _, errors, _ = ticks_session()
    rec = Recorder()
    s.subscribe(["AAA"], rec)
    s.on_connected()
    s.set_ticks(["AAA"], 0)
    for _ in range(500):
        s.on_message("tick", tick(price=None))
    s.on_message("tick", tick())
    assert errors == [] and len(rec.refused) == 500 and len(rec.trades) == 1 and s.up


def test_held_ticks_count_against_the_symbol_cap():
    s, _, _, _ = ticks_session(max_symbols=2)
    rec = Recorder()
    s.subscribe(["AAA", "BBB"], rec)
    s.on_connected()
    s.set_ticks(["AAA"], 0)
    s.unsubscribe_optional(["AAA"], 0)  # the quote goes; TICK is still held until set_ticks
    with pytest.raises(SubscriptionLimit):
        s.subscribe_optional(["CCC"], rec, 0)


def test_a_trade_without_its_evidence_fields_is_kept_as_received():
    t = trade_from_stream(tick(session_label=None, side=None, clock=None), NOW)
    assert (t.session, t.side, t.clock_time, t.price) == ("", "", "", D("10.01"))


def test_a_failed_tick_unsubscribe_stays_held():
    s, sent, _, _ = ticks_session()
    s.subscribe(["AAA"], Recorder())
    s.on_connected()
    s.set_ticks(["AAA"], 0)

    def refuse(subscribe, syms):
        raise RuntimeError("HTTP 500")

    s.bind_ticks(refuse)
    with pytest.raises(MarketDataError):
        s.set_ticks([], 0)
    assert s.held_ticks == {"AAA"}


def test_a_failed_tick_subscribe_is_maybe_held_until_a_later_call_releases_it():
    s, sent, _, _ = ticks_session(max_symbols=2)
    rec = Recorder()
    s.subscribe(["AAA", "BBB"], rec)
    s.on_connected()
    ok = s._send_ticks

    def lost(subscribe, syms):
        raise RuntimeError("timeout")  # the provider may have applied it

    s.bind_ticks(lost)
    with pytest.raises(MarketDataError):
        s.set_ticks(["AAA"], 0)
    s.on_message("tick", tick("AAA"))
    assert rec.trades == [] and s.held_ticks == frozenset()  # never delivered
    s.unsubscribe_optional(["AAA"], 0)  # its quote goes; the TICK slot may still be taken
    with pytest.raises(SubscriptionLimit):
        s.subscribe_optional(["CCC"], rec, 0)
    s.bind_ticks(ok)
    assert s.set_ticks([], 0) == ([], ["AAA"])  # released although never acknowledged
    assert sent[-1] == ("tick-unsub", ["AAA"])
    s.subscribe_optional(["CCC"], rec, 0)


def test_a_tick_subscribe_that_raced_a_reconnect_is_maybe_held_on_the_new_connection():
    s, sent, _, _ = ticks_session(max_symbols=2)
    rec = Recorder()
    s.subscribe(["AAA", "BBB"], rec)
    s.on_connected()
    ok = s._send_ticks

    def reconnect_meanwhile(subscribe, syms):
        s.on_disconnected("disconnected (rc=7)")
        s.on_connected()
        ok(subscribe, syms)

    s.bind_ticks(reconnect_meanwhile)
    with pytest.raises(MarketDataError, match="raced"):
        s.set_ticks(["AAA"], 0)
    s.bind_ticks(ok)
    assert s.set_ticks([], 0) == ([], ["AAA"]) and sent[-1] == ("tick-unsub", ["AAA"])


def test_a_tick_subscribe_refused_by_the_budget_leaves_nothing_counted():
    s, sent, _, _ = ticks_session(limit=3, max_symbols=2)
    rec = Recorder()
    s.subscribe(["AAA", "BBB"], rec)
    s.on_connected()  # one subscribe request of three
    with pytest.raises(MarketDataError, match="budget"):
        s.set_ticks(["AAA"], 2)  # nothing sent: it cannot be held
    assert s.tick_slots == frozenset()
    s.unsubscribe_optional(["AAA"], 0)
    s.subscribe_optional(["CCC"], rec, 0)  # the slot was never taken
    assert not [x for x in sent if x[0] == "tick-unsub"]
