"""Tradability reads (backlog T8): the Webull adapter's read-only trade instrument route, the
probe `tickr probe-tradability`, and its CLI.

Every body here is SYNTHETIC (shaped after the SDK's names: `trade_policy`, `forbid_reason`),
not a recorded Webull answer: no trade instrument answer has been recorded yet."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tickr import cli, config
from tickr.broker import webull
from tickr.broker.base import TradabilityReader
from tickr.broker.budget import RouteLimit
from tickr.broker.webull import (
    ACCOUNT_FREE_ROUTES,
    SOURCE_PROFILES,
    SOURCE_TRADE_INSTRUMENT,
    MalformedResponse,
    Route,
    WireResponse,
    read_trade_instrument,
    tradability_state,
)
from tickr.data.base import SourceRead
from tickr.engine.tradability_probe import READS_FILE, describe, run
from tickr.types import Tradability, TradabilityState

from .test_webull_broker import broker

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 16, 15, 0, tzinfo=UTC)


def ok(body) -> WireResponse:
    return WireResponse(200, body)


def profile(symbol: str, iid: str, status: str = "OC") -> dict:
    return {"symbol": symbol, "instrument_id": iid, "category": "US_STOCK", "status": status,
            "sub_category": "COMMON_STOCK"}


def with_category(*responses):
    b, transport, _ = broker(*responses)
    return b, transport


def test_route_is_read_only_and_account_free():
    assert Route.TRADE_INSTRUMENT.method == "GET" and not Route.TRADE_INSTRUMENT.mutating
    assert Route.TRADE_INSTRUMENT.path == "/trade/instrument"
    assert Route.TRADE_INSTRUMENT in ACCOUNT_FREE_ROUTES


def test_tradability_reads_the_profile_then_the_instrument_once_each():
    b, transport = with_category(ok({"data": [profile("ABC", "913")]}),
                                 ok({"instrument_id": "913", "trade_policy": "CLOSE_ONLY",
                                     "forbid_reason": "synthetic reason"}))
    assert isinstance(b, TradabilityReader)
    t = b.tradability("ABC")
    assert t == Tradability("ABC", TradabilityState.CLOSE_ONLY, "synthetic reason")
    assert transport.sent == [(Route.PROFILES, {"symbols": "ABC", "category": "US_STOCK"}),
                              (Route.TRADE_INSTRUMENT, {"instrument_id": "913"})]


def test_can_read_tradability_needs_both_routes_and_takes_nothing():
    b, transport, budget = broker(limit=RouteLimit(1, 60, 60))
    assert b.can_read_tradability()
    budget.take(Route.TRADE_INSTRUMENT.path)  # the instrument route is spent
    assert not b.can_read_tradability()
    assert transport.sent == []


def test_several_instruments_for_a_symbol_are_refused_before_the_instrument_read():
    b, transport = with_category(ok({"data": [profile("OPENW", "1", "NT"),
                                              profile("OPENW", "2", "CO")]}))
    with pytest.raises(MalformedResponse, match="2 instruments"):
        b.tradability("OPENW")
    assert [r for r, _ in transport.sent] == [Route.PROFILES]


@pytest.mark.parametrize("body, match", [
    ({"data": {"trade_policy": "ALL"}}, "missing field 'trade_policy'"),
    ({"trade_policy": ""}, "missing field"),
    ({"trade_policy": "ALL", "instrument_id": "999"}, "names instrument 999"),
    ({"trade_policy": 1}, "must be strings"),
    ([], "expected an object"),
])
def test_read_trade_instrument_refuses_any_other_shape(body, match):
    with pytest.raises(MalformedResponse, match=match):
        read_trade_instrument(body, "913")


def test_read_trade_instrument_takes_an_empty_reason_as_none():
    assert read_trade_instrument({"trade_policy": "ALL", "forbid_reason": ""}, "1") == ("ALL", None)


def test_sources_record_every_answer_refusals_included():
    b, transport = with_category(
        ok({"data": [profile("ABC", "913"), profile("XYZ", "924", "NT")]}),
        ok({"trade_policy": "ALL"}),
        WireResponse(417, {"error_code": "SYNTHETIC_REFUSAL"}))
    reads = b.tradability_sources(["ABC", "XYZ"])
    assert [(label, r.name) for label, r in reads] == [
        ("ABC,XYZ", SOURCE_PROFILES),
        ("ABC 913", SOURCE_TRADE_INSTRUMENT), ("XYZ 924", SOURCE_TRADE_INSTRUMENT)]
    assert (reads[2][1].status, reads[2][1].error_code) == (417, "SYNTHETIC_REFUSAL")
    assert [r for r, _ in transport.sent] == [Route.PROFILES, Route.TRADE_INSTRUMENT,
                                              Route.TRADE_INSTRUMENT]
    assert not any(r.mutating for r, _ in transport.sent)


def test_sources_stop_at_a_failed_profile_read():
    b, transport = with_category(WireResponse(500, {"error_code": "X"}))
    reads = b.tradability_sources(["ABC"])
    assert [r.name for _, r in reads] == [SOURCE_PROFILES]
    assert len(transport.sent) == 1


class Sources:
    def __init__(self) -> None:
        self.asked: list[list[str]] = []

    def tradability_sources(self, symbols):
        self.asked.append(list(symbols))
        return [("ABC", SourceRead("profiles", 200, None, {"data": [profile("ABC", "913")]},
                                   NOW)),
                ("ABC 913", SourceRead("trade-instrument", None, "BudgetExhausted", None, NOW))]


def test_describe_shows_the_probed_fields_and_what_is_absent():
    read = SourceRead("profiles", 200, None, {"data": [{"symbol": "ABC", "status": "OC"}]}, NOW)
    lines = describe("ABC", read)
    assert lines[0] == "  profiles ABC: HTTP 200"
    assert lines[1].startswith("    symbol=ABC status=OC (absent: instrument_id")


def test_run_records_every_answer_and_says_when_one_was_missing(tmp_path: Path):
    out: list[str] = []
    assert run(Sources(), ["ABC"], tmp_path, out.append) == 3
    rows = [json.loads(x) for x in (tmp_path / READS_FILE).read_text("utf-8").splitlines()]
    assert [(r["label"], r["read"]) for r in rows] == [
        ("ABC", "profiles"), ("ABC 913", "trade-instrument")]
    assert "  trade-instrument ABC 913: HTTP None BudgetExhausted" in out


def test_cli_reads_only_and_refuses_bad_symbols(tmp_path: Path, monkeypatch, capsys):
    (tmp_path / "config").mkdir()
    bot = tmp_path / "config" / "bot.toml"
    bot.write_text((ROOT / "config" / "bot.toml").read_text("utf-8"), "utf-8")
    sources = Sources()
    monkeypatch.setattr(cli, "PROBE_ADAPTERS", lambda cfg: (sources, None))
    monkeypatch.setattr(cli, "NOW", lambda: NOW)
    assert cli.main(["--config", str(bot), "probe-tradability", "abc"]) == 2
    assert sources.asked == []
    assert cli.main(["--config", str(bot), "probe-tradability", "ABC", "XYZ"]) == 3
    assert sources.asked == [["ABC", "XYZ"]]
    assert "evidence in" in capsys.readouterr().out
    assert config.load(bot).risk.tradability_check_enabled is False


def answer(profile_status="OC", trade_policy="ALL", forbid_reason=None) -> Tradability:
    return tradability_state("ABCD", profile_status, trade_policy, forbid_reason)


@pytest.mark.parametrize("given, state, detail", [
    (answer(), TradabilityState.OPEN, None),
    (answer(trade_policy="CLOSE_ONLY", forbid_reason="why"), TradabilityState.CLOSE_ONLY, "why"),
    (answer(trade_policy="DENIED"), TradabilityState.DENIED, None),
    (answer(trade_policy="HALTED"), TradabilityState.HALTED, None),
    (answer(profile_status="HALTED"), TradabilityState.HALTED, None),
    (answer(trade_policy="NEW"), TradabilityState.UNKNOWN, "trade_policy 'NEW'"),
    (answer(trade_policy=None), TradabilityState.UNKNOWN, "trade_policy None"),
    (answer(forbid_reason="unexplained"), TradabilityState.UNKNOWN,
     "trade_policy ALL with forbid_reason 'unexplained'"),
    (answer(profile_status="NT"), TradabilityState.UNKNOWN, "profile status 'NT'"),
    (answer(profile_status=None), TradabilityState.UNKNOWN, "profile status None"),
])
def test_webull_words_map_to_one_state(given, state, detail):
    """SYNTHETIC answers: how a halt shows is still unproven (docs/webull-facts.md)."""
    assert (given.symbol, given.state, given.detail) == ("ABCD", state, detail)


def test_a_blocked_profile_status_is_not_tradable(monkeypatch):
    monkeypatch.setattr(webull.adapter, "BLOCKED_PROFILE_STATUSES", frozenset({"XX"}))
    assert answer(profile_status="XX") == Tradability(
        "ABCD", TradabilityState.NOT_TRADABLE, "profile status XX")


def test_no_profile_status_is_both_allowed_and_blocked():
    assert not webull.ENTRY_PROFILE_STATUSES & webull.BLOCKED_PROFILE_STATUSES
