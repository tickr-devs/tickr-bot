"""GET /trades/whatif: another strategy version on one trade's symbol and day, simulated."""

from __future__ import annotations

import json
import shutil
import sys
import threading
import types
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from tickr import config
from tickr.api import contract
from tickr.api.server import make_server, settings_from_config
from tickr.api.trade_whatif import TradeWhatIfRefused, TradeWhatIfSettings, what_if
from tickr.data.capture import BARS_EXTENDED_FILE, CapturedBarsDays, bar_record
from tickr.strategy.base import Decision, Verdict
from tickr.types import Bar

from .samples import T0
from .schema_check import errors
from .test_decisions import M1, PASS, ROOT
from .test_server import Clock, doc, request
from .test_skipped import OPEN, PAST, _capture

SATURDAY = T0 + timedelta(days=5)  # T0 is 10:00 New York on Monday 2026-11-16
PRIOR = [PAST - timedelta(days=d) for d in (7, 4, 3, 2, 1)]  # the five sessions before PAST
SIGNAL = OPEN + 35 * M1 + timedelta(days=-3)  # the 10:05 New York bar of PAST
MODULE = "scripted_whatif_strategy"


class Scripted:
    """ENTER once on PAST's 10:05 bar inside 12.00-12.10, stop 11.80, 10 shares."""

    name, version = "scripted", "1"
    prior_sessions_needed = 5

    def __init__(self, values):
        self.values = values

    def evaluate(self, context):
        bar = context.bars[-1]
        if bar.start == SIGNAL and len(context.prior_sessions) == self.prior_sessions_needed:
            return Decision(self.name, self.version, context.symbol, Verdict.ENTER, (PASS,),
                            entry_low=Decimal("12.00"), entry_high=Decimal("12.10"),
                            stop=Decimal("11.80"), quantity=Decimal(10))
        return Decision(self.name, self.version, context.symbol, Verdict.IGNORE, (PASS,))


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    shutil.copytree(ROOT / "config", tmp_path / "config")
    shutil.copytree(ROOT / "strategies", tmp_path / "strategies")
    folder = tmp_path / "strategies" / "scripted-v1"
    folder.mkdir()
    (folder / "strategy.toml").write_text('[strategy]\nname = "scripted"\nversion = "1"\n')
    module = types.ModuleType(MODULE)
    module.create = Scripted
    monkeypatch.setitem(sys.modules, MODULE, module)
    path = tmp_path / "config" / "bot.toml"
    text = path.read_text("utf-8")
    marker = 'strategy_modules = ["'
    assert text.count(marker) == 1
    path.write_text(text.replace(marker, f'{marker}scripted={MODULE}", "'), "utf-8")
    return config.load(path)


def flat_bars(symbol, day, price):
    """A full regular session flat at `price`."""
    p = Decimal(price)
    start = OPEN.replace(year=day.year, month=day.month, day=day.day)
    return [Bar(symbol, start + i * M1, p, p, p, p, Decimal(1000)) for i in range(390)]


def _settings(cfg):
    return TradeWhatIfSettings.from_config(cfg)


def _history(cfg, symbol="ABCD"):
    settings = _settings(cfg)
    path = settings.history / PAST.isoformat() / f"{symbol}-{settings.history_sessions}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    bars = [b for d in PRIOR for b in flat_bars(symbol, d, "12")]
    path.write_text("".join(json.dumps(bar_record(b)) + "\n" for b in bars))
    return path


def test_the_other_version_trades_the_day_from_capture_and_cached_history(cfg):
    _capture(cfg, day_offset=-3)
    _history(cfg)
    found = what_if(_settings(cfg), "scripted-v1", "ABCD", PAST, SATURDAY, CapturedBarsDays())
    assert found.cause is None, found.cause
    assert (found.strategy, found.version, found.folder) == ("scripted", "1", "scripted-v1")
    assert found.signals == contract.TradeWhatIfSignalsV1(1, 0, 0, 0)
    (trade,) = found.trades
    assert trade.signal_at == SIGNAL and trade.exit_reason.value == "stop"
    assert trade.result_r < 0 and trade.quantity == Decimal(10)
    assert trade.result_gross_usd == (trade.exit_price - trade.entry_price) * 10
    assert found.result_r == trade.result_r and found.result_gross_usd == trade.result_gross_usd
    assert errors(contract.json_schema(contract.TradeWhatIfV1),
                  json.loads(contract.dumps(found))) == []


class Eager(Scripted):
    """ENTER inside 12.00-12.10 on every bar that closes at 12.00, stop 11.80."""

    def evaluate(self, context):
        decision = super().evaluate(context)
        if context.position is not None or context.bars[-1].close != Decimal("12.00"):
            return decision
        return replace(decision, verdict=Verdict.ENTER, entry_low=Decimal("12.00"),
                       entry_high=Decimal("12.10"), stop=Decimal("11.80"), quantity=Decimal(10))


@pytest.mark.parametrize("listed, first", [(("scripted",), -90), ((), 0)])
def test_the_whole_day_is_replayed_for_a_version_of_the_extended_hours(cfg, monkeypatch, listed,
                                                                       first):
    """A version in [strategy] extended_hours_strategies trades the pre-market's bars; another is
    asked from 09:30 on."""
    monkeypatch.setattr(sys.modules[MODULE], "create", Eager)
    opens = OPEN + timedelta(days=-3)
    regular = _capture(cfg, day_offset=-3)
    early = [Bar("ABCD", opens + (n - 90) * M1, *([Decimal(p)] * 4), Decimal(1000))
             for n, p in enumerate(("12.00", "12.00", "11.70", "11.70"))]  # 08:00, stopped 08:02
    (regular.parent / BARS_EXTENDED_FILE).write_text("".join(
        json.dumps({**bar_record(b), "provider": "test", "session": "PRE",
                    "receipt_time": (b.start + M1).isoformat()}) + "\n" for b in early))
    _history(cfg)
    asked = replace(cfg, strategy=replace(cfg.strategy, extended_hours_strategies=listed))
    found = what_if(_settings(asked), "scripted-v1", "ABCD", PAST, SATURDAY, CapturedBarsDays())
    assert found.cause is None, found.cause
    assert found.trades[0].signal_at == opens + first * M1
    assert len(found.trades) == 1 + bool(listed)


def test_a_version_with_no_signal_answers_zero(cfg):
    _capture(cfg, day_offset=-3)
    _history(cfg)
    found = what_if(_settings(cfg), "price-action-v1", "ABCD", PAST, SATURDAY, CapturedBarsDays())
    assert found.cause is None and found.trades == ()
    assert found.result_r == 0 and found.result_gross_usd == 0


@pytest.mark.parametrize("prepare,folder,match", [
    ((), "scripted-v1", "no captured bars for 2026-11-13"),
    (("capture",), "scripted-v1", "no cached prior sessions for ABCD"),
    (("capture", "history"), "nope", "nope: cannot read strategies/nope/strategy.toml"),
])
def test_missing_inputs_are_one_cause_without_numbers(cfg, prepare, folder, match):
    if "capture" in prepare:
        _capture(cfg, day_offset=-3)
    if "history" in prepare:
        _history(cfg)
    found = what_if(_settings(cfg), folder, "ABCD", PAST, SATURDAY, CapturedBarsDays())
    assert found.cause is not None and match in found.cause, found.cause
    assert str(cfg.root) not in found.cause
    assert found.trades == () and found.result_r is None and found.signals is None


def test_another_symbol_has_no_bars(cfg):
    _capture(cfg, day_offset=-3)
    found = what_if(_settings(cfg), "scripted-v1", "WXYZ", PAST, SATURDAY, CapturedBarsDays())
    assert found.cause == "no captured bars for WXYZ on 2026-11-13"


def test_refused_in_session_unless_switched_off(cfg):
    with pytest.raises(TradeWhatIfRefused, match="trading day"):
        what_if(_settings(cfg), "scripted-v1", "ABCD", PAST, T0, CapturedBarsDays())
    anytime = replace(cfg, api=replace(cfg.api, trade_whatif_outside_session_only=False))
    found = what_if(_settings(anytime), "scripted-v1", "ABCD", PAST, T0, CapturedBarsDays())
    assert found.cause is not None


def test_route_queries_and_refusal(cfg):
    _capture(cfg, day_offset=-3)
    _history(cfg)
    clock = Clock(SATURDAY)
    server = make_server(replace(settings_from_config(cfg), port=0), clock)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        path = "/trades/whatif?date=2026-11-13&symbol=ABCD&version=scripted-v1"
        resp, payload = request(server, "GET", path)
        body = doc(payload)
        assert resp.status == 200 and len(body["trades"]) == 1
        assert errors(contract.json_schema(contract.TradeWhatIfV1), body) == []
        for bad in ("/trades/whatif?date=2026-11-13&symbol=ABCD",
                    "/trades/whatif?date=2026-11-13&symbol=A%2F..&version=scripted-v1",
                    "/trades/whatif?date=2026-11-13&symbol=ABCD&version=..",
                    "/trades/whatif?date=13-11-2026&symbol=ABCD&version=scripted-v1"):
            assert request(server, "GET", bad)[0].status == 400, bad
        assert request(server, "POST", path.split("?")[0], {})[0].status == 405
        clock.now = T0
        resp, payload = request(server, "GET", path)
        assert resp.status == 409 and "trading day" in doc(payload)["cause"]
        assert doc(payload)["cause_codes"] == [
            {"code": "outside_session_only", "params": {"until": "20:00"}}]
    finally:
        server.shutdown()
        server.server_close()


class Broken(Scripted):
    def evaluate(self, context):
        raise KeyError("lookback")


def test_a_version_that_raises_is_a_cause_not_a_crash(cfg, monkeypatch):
    _capture(cfg, day_offset=-3)
    _history(cfg)
    monkeypatch.setattr(sys.modules[MODULE], "create", Broken)
    found = what_if(_settings(cfg), "scripted-v1", "ABCD", PAST, SATURDAY, CapturedBarsDays())
    assert found.cause.startswith("simulation failed: KeyError") and found.trades == ()


def test_an_empty_cache_is_refused(cfg):
    _capture(cfg, day_offset=-3)
    _history(cfg).write_text("")
    found = what_if(_settings(cfg), "scripted-v1", "ABCD", PAST, SATURDAY, CapturedBarsDays())
    assert found.cause == "cached prior sessions hold no bar of ABCD"


CLOSE = "2026-11-17T01:00:00.000Z"  # 20:00 New York on Monday 2026-11-16
HALF_DAY_CLOSE = "2026-11-27T22:00:00.000Z"  # 17:00 New York, the half day's extended close


@pytest.mark.parametrize("offset, until", [
    (-timedelta(hours=6, minutes=1), None),  # 03:59, before the pre-market open
    (-timedelta(hours=6), CLOSE),  # 04:00, the pre-market open
    (timedelta(hours=9, minutes=59), CLOSE),  # 19:59, the post-market
    (timedelta(hours=10), None),  # 20:00, the extended close
    (timedelta(days=11), HALF_DAY_CLOSE),  # 10:00 on the half day 2026-11-27
    (timedelta(days=11, hours=7), None),  # 17:00 that day, its extended close
])
def test_refused_through_the_whole_trading_day(cfg, offset, until):
    if until is not None:
        with pytest.raises(TradeWhatIfRefused, match=f"bot's trading day until {until}"):
            what_if(_settings(cfg), "scripted-v1", "ABCD", PAST, T0 + offset, CapturedBarsDays())
    else:
        found = what_if(_settings(cfg), "scripted-v1", "ABCD", PAST, T0 + offset,
                        CapturedBarsDays())
        assert found.cause is not None  # answered (no bars here), not refused
