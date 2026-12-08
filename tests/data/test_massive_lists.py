"""The screener lists from Massive bars: the model's list rules, the universe, the model's previous
closes and the refusals; no network (a listing stand-in)."""

from __future__ import annotations

import datetime
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from tickr import config
from tickr.api.flow import row_price
from tickr.calendar import SessionCalendar
from tickr.data.base import MarketDataError, ScreenerKind, ScreenerSession
from tickr.data.discovery import DiscoverySettings, merge, universe_cause
from tickr.data.massive_lists import (
    TICKERS_PATH,
    ListsRefused,
    MassiveScreeners,
    StreamTotals,
    SymbolDay,
)
from tickr.model import features
from tickr.model.errors import ModelRefused
from tickr.runtime.profiles import move_percent

ROOT = Path(__file__).resolve().parents[2]
CFG = config.load(ROOT / "config" / "bot.toml")
CALENDAR = SessionCalendar.load(ROOT / "config" / "calendar")
TODAY = datetime.date(2026, 12, 7)


class Listing:
    """Massive's REST listings by path; `refuse` names a path that refuses."""

    def __init__(self, tickers: dict[str, list[str]], refuse: bool = False,
                 splits: dict[str, list[tuple[str, float]]] | None = None) -> None:
        self.tickers, self.refuse, self.split_rows = tickers, refuse, splits or {}
        self.calls: list[tuple[str, dict[str, str]]] = []

    def listing(self, path, query):
        self.calls.append((path, dict(query)))
        assert path == TICKERS_PATH
        if self.refuse:
            raise ModelRefused("reference_unreadable", path)
        return [{"ticker": t, "type": query["type"], "primary_exchange": "XNAS",
                 "currency_name": "usd"} for t in self.tickers.get(query["type"], [])]

    def splits(self, first, last):
        self.calls.append(("splits", {"first": first, "last": last}))
        return {d: rows for d, rows in self.split_rows.items() if first <= d <= last}


class Totals:
    def __init__(self, days: dict[str, SymbolDay]) -> None:
        self.days = days
        self.gap = False
        self.day = TODAY

    def totals(self):
        if self.gap:
            raise MarketDataError("stream gap not backfilled")
        return self.day, self.days


def screeners(days, tickers, closes, size=None, refuse=False):
    cfg = CFG
    if size is not None:
        cfg = replace(CFG, massive=replace(CFG.massive, lists_size=size))
    lists = MassiveScreeners(cfg, Totals(days), Listing(tickers, refuse))
    lists.load(TODAY, closes)
    return lists


def day(last, volume, regular_close=None, post=False):
    return SymbolDay(last, volume, regular_close, post)


def symbols(rows):
    return [r.symbol for r in rows]


def test_the_shipped_list_depth_is_the_model_s():
    assert CFG.massive.lists_size == features.TABLE_DEFAULTS["TOPN"]


def test_gainers_losers_and_actives_rank_by_the_model_s_rules():
    days = {"AAA": day(12.0, 100), "BBB": day(9.0, 300), "CCC": day(10.5, 200),
            "DDD": day(10.0, 50), "NEW": day(5.0, 900),  # no previous close: actives only
            "WAR": day(30.0, 10_000)}  # not a stock type of the universe
    lists = screeners(days, {"CS": ["AAA", "BBB", "CCC", "DDD", "NEW"]},
                      {t: 10.0 for t in ("AAA", "BBB", "CCC", "DDD", "WAR")}, size=3)
    gainers = lists.screener(ScreenerKind.GAINERS, ScreenerSession.PRE)
    assert symbols(gainers) == ["AAA", "CCC", "DDD"]
    assert [r.rank for r in gainers] == [1, 2, 3]
    assert symbols(lists.screener(ScreenerKind.LOSERS)) == ["BBB", "DDD", "CCC"]
    assert symbols(lists.screener(ScreenerKind.TOP_ACTIVES)) == ["NEW", "BBB", "CCC"]
    row = gainers[0]
    assert (row.instrument_id, row.exchange_code, row.currency, row.security_type) == (
        "AAA", "XNAS", "USD", "COMMON_STOCK")
    assert row.fields["change_ratio"] == repr(12.0 / 10.0 - 1)
    assert lists.provider == "massive"


def test_rows_pass_the_discovery_universe_and_carry_the_fields_other_readers_take():
    days = {"AAA": day(12.0, 100), "NEW": day(5.0, 900)}
    lists = screeners(days, {"CS": ["AAA"], "ADRC": ["NEW"]}, {"AAA": 10.0})
    settings = DiscoverySettings.from_config(CFG)
    rows = lists.screener(ScreenerKind.TOP_ACTIVES)
    instruments, rejected = merge(rows)
    assert not rejected
    assert [universe_cause(i, settings) for i in instruments] == [None, None]
    by_symbol = {r.symbol: r for r in rows}
    assert move_percent(by_symbol["AAA"]) == Decimal("20.0")
    assert row_price(by_symbol["AAA"]) == Decimal("12.0")
    assert by_symbol["AAA"].fields["volume"] == repr(100)
    assert "pre_close" not in by_symbol["NEW"].fields  # no previous close: no move stated
    assert move_percent(by_symbol["NEW"]) is None


def test_equal_values_keep_ticker_order():
    days = {t: day(11.0, 100) for t in ("ZZZ", "MMM", "AAA")}
    lists = screeners(days, {"CS": list(days)}, {t: 10.0 for t in days})
    for kind in ScreenerKind:
        assert symbols(lists.screener(kind)) == ["AAA", "MMM", "ZZZ"]


def test_post_market_change_is_from_today_s_regular_close_of_symbols_traded_after_it():
    days = {"UP": day(11.0, 10, regular_close=10.0, post=True),
            "DOWN": day(9.0, 10, regular_close=10.0, post=True),
            "QUIET": day(20.0, 10, regular_close=10.0, post=False),  # no post bar yet
            "NOREG": day(20.0, 10, regular_close=None, post=True)}  # no regular bar today
    lists = screeners(days, {"CS": list(days)}, {t: 5.0 for t in days})
    assert symbols(lists.screener(ScreenerKind.GAINERS, ScreenerSession.POST)) == ["UP", "DOWN"]
    assert symbols(lists.screener(ScreenerKind.LOSERS, ScreenerSession.POST)) == ["DOWN", "UP"]
    # the regular session still measures from the previous close
    assert symbols(lists.screener(ScreenerKind.GAINERS))[:2] == ["NOREG", "QUIET"]


def test_adrs_are_in_the_universe_and_zero_volume_is_not_active():
    days = {"ADR": day(11.0, 0), "CS": day(10.0, 5)}
    lists = screeners(days, {"CS": ["CS"], "ADRC": ["ADR"]}, {"ADR": 10.0, "CS": 10.0})
    assert symbols(lists.screener(ScreenerKind.GAINERS)) == ["ADR", "CS"]
    assert lists.screener(ScreenerKind.GAINERS)[0].security_type == "COMMON_STOCK"
    assert symbols(lists.screener(ScreenerKind.TOP_ACTIVES)) == ["CS"]


def test_the_universe_is_read_once_at_load():
    days = {"AAA": day(11.0, 1)}
    lists = screeners(days, {"CS": ["AAA"]}, {"AAA": 10.0})
    calls = len(lists.reference.calls)
    for kind in ScreenerKind:
        lists.screener(kind)
    assert len(lists.reference.calls) == calls
    assert [q.get("type", p) for p, q in lists.reference.calls] == ["CS", "ADRC", "splits"]


def test_a_failed_load_refuses_every_list():
    lists = MassiveScreeners(CFG, Totals({}), Listing({"CS": ["AAA"]}, refuse=True))
    with pytest.raises(ListsRefused) as caught:
        lists.load(TODAY, {"AAA": 1.0})
    assert caught.value.cause == "reference_unreadable"
    with pytest.raises(ListsRefused, match="lists_not_loaded"):
        lists.screener(ScreenerKind.GAINERS)


def test_empty_previous_closes_or_universe_refuse():
    with pytest.raises(ListsRefused, match="previous_closes_missing"):
        screeners({}, {"CS": ["AAA"]}, {})
    with pytest.raises(ListsRefused, match="universe_empty"):
        screeners({}, {}, {"AAA": 1.0})


def test_a_split_executing_today_puts_yesterday_s_close_on_today_s_scale():
    """A 1-for-10 reverse split this morning: yesterday's close of 2.00 is 20.00 today, so a
    price of 21.00 is +5%, not +950%; a split of another day is not applied."""
    days = {"REV": day(21.0, 10), "FWD": day(5.2, 10), "OLD": day(11.0, 10)}
    lists = MassiveScreeners(CFG, Totals(days), Listing(
        {"CS": list(days)}, splits={TODAY.isoformat(): [("REV", 10.0), ("FWD", 0.5)],
                                    "2026-12-04": [("OLD", 0.1)]}))
    lists.load(TODAY, {"REV": 2.0, "FWD": 10.0, "OLD": 10.0})
    rows = {r.symbol: r for r in lists.screener(ScreenerKind.GAINERS)}
    assert float(rows["REV"].fields["base_close"]) == 20.0
    assert float(rows["REV"].fields["change_ratio"]) == pytest.approx(0.05)
    assert float(rows["FWD"].fields["base_close"]) == 5.0
    assert float(rows["OLD"].fields["base_close"]) == 10.0
    assert ("splits", {"first": TODAY.isoformat(), "last": TODAY.isoformat()}) in (
        lists.reference.calls)


def test_totals_of_another_day_than_the_loaded_one_refuse():
    lists = screeners({"AAA": day(11.0, 1)}, {"CS": ["AAA"]}, {"AAA": 10.0})
    lists.totals.day = TODAY + datetime.timedelta(days=1)
    with pytest.raises(ListsRefused, match="lists_day_mismatch"):
        lists.screener(ScreenerKind.GAINERS)
    lists.load(lists.totals.day, {"AAA": 11.0})
    assert lists.screener(ScreenerKind.GAINERS)[0].fields["base_close"] == repr(11.0)


def test_incomplete_bars_refuse_the_list():
    lists = screeners({"AAA": day(11.0, 1)}, {"CS": ["AAA"]}, {"AAA": 10.0})
    lists.totals.gap = True
    with pytest.raises(MarketDataError):
        lists.screener(ScreenerKind.TOP_ACTIVES)


# --- parity with the model's own list code ------------------------------------------------------

TICKERS = 1300  # more than the depth (500) times two: every list cuts
MINUTES = (40, 200, 330, 500, 719, 720, 800, 959)  # pre-market, regular, post-market (from 04:00)


def _market(seed):
    import numpy as np
    import pandas as pd

    rng = np.random.default_rng(seed)
    tick = np.array([f"T{k:04d}" for k in range(TICKERS)], dtype=object)
    prev = {t: float(p) for t, p in zip(tick, rng.uniform(0.5, 80, TICKERS), strict=True)
            if rng.random() > 0.03}  # a few without a previous close
    frames = []
    for m in range(max(MINUTES) + 1):
        trade = rng.random(TICKERS) < (0.6 if 330 <= m < 720 else 0.2)
        n = int(trade.sum())
        close = np.array([prev.get(t, 10.0) for t in tick[trade]]) * rng.uniform(0.6, 1.6, n)
        frames.append(pd.DataFrame({"ticker": tick[trade], "close": close,
                                    "high": close * 1.01, "low": close * 0.99,
                                    "volume": rng.integers(0, 5000, n).astype(float), "m": m}))
    return tick, prev, frames


def _totals(frames, minute):
    import pandas as pd

    bars = pd.concat(frames[:minute + 1], ignore_index=True)
    out = {}
    for ticker, rows in bars.groupby("ticker", sort=True):
        regular = rows[(rows.m >= 330) & (rows.m < 720)]
        out[ticker] = SymbolDay(float(rows.close.iloc[-1]), float(rows.volume.sum()),
                                float(regular.close.iloc[-1]) if len(regular) else None,
                                bool((rows.m >= 720).any()))
    return out


def test_the_union_of_the_lists_is_the_model_s_in_list_set_at_every_tested_minute():
    from tickr.model.features import incremental

    tick, prev, frames = _market(7)
    w = features.table_code()
    market = incremental.Market(w, features.DayState(prev=dict(prev)), None)
    lists = screeners({}, {"CS": list(tick)}, prev)
    for minute, frame in enumerate(frames):
        market.step(minute, frame, want=False)
        if minute not in MINUTES:
            continue
        lists.totals.days = _totals(frames, minute)
        sessions = [ScreenerSession.REGULAR] + ([ScreenerSession.POST] if minute >= 720 else [])
        ours = {r.symbol for s in sessions for k in ScreenerKind for r in lists.screener(k, s)}
        model = set(market.tick[market.out["inl"]])
        assert ours == model, minute
        assert len(lists.screener(ScreenerKind.GAINERS)) == w.TOPN


# --- StreamTotals: the whole market's running values from AM messages ---------------------------

ET = datetime.timezone(datetime.timedelta(hours=-5))  # New York in December


def _ns(hour, minute=0):
    return int(datetime.datetime(2026, 12, 7, hour, minute, tzinfo=ET).timestamp() * 10**9)


def _am(sym, hour, minute, close, volume):
    return {"ev": "AM", "sym": sym, "s": _ns(hour, minute) // 10**6, "c": close, "v": volume}


class Clock:
    def __init__(self, ns):
        self.ns = ns

    def __call__(self):
        return self.ns


class Snapshot:
    def __init__(self, rows=None, fail=False):
        self.rows, self.fail, self.reads = rows or [], fail, 0

    def __call__(self):
        self.reads += 1
        if self.fail:
            raise ModelRefused("http_failed", "TimeoutError")
        return self.rows


def _snap(sym, hour, minute, close, volume, av, day_close=0.0):
    return {"ticker": sym, "day": {"c": day_close},
            "min": {"t": _ns(hour, minute) // 10**6, "c": close, "v": volume, "av": av}}


def _stream(at=None, snapshot=None):
    clock = Clock(_ns(3, 50) if at is None else at)
    return StreamTotals(CFG, CALENDAR, clock, snapshot or Snapshot()), clock


def test_stream_totals_keep_the_running_values_of_every_symbol():
    sink, clock = _stream()
    clock.ns = _ns(16, 30)
    for message in (_am("AAA", 4, 0, 10.0, 100), _am("AAA", 9, 30, 11.0, 50),
                    _am("AAA", 9, 30, 11.5, 70),  # the same minute again: replaces it
                    _am("AAA", 15, 59, 12.0, 10), _am("AAA", 16, 5, 12.5, 5),
                    _am("AAA", 10, 0, 9.0, 1),  # a late earlier minute: volume only
                    _am("BBB", 5, 0, 3.0, 7), _am("CCC", 3, 59, 1.0, 1)):  # before 04:00
        sink.add(message, clock.ns)
    day, totals = sink.totals()
    assert day == TODAY
    assert totals["AAA"] == SymbolDay(12.5, 186.0, 12.0, True)
    assert totals["BBB"] == SymbolDay(3.0, 7.0, None, False)
    assert "CCC" not in totals
    assert (sink.counts["late"], sink.counts["not_today"]) == (1, 1)
    assert sink.refusal(None) is None
    assert sink.snapshot.reads == 0


def test_a_start_after_04_00_is_repaired_from_the_snapshot_and_the_stream_continues():
    snapshot = Snapshot([_snap("AAA", 16, 10, 12.5, 30, 1000, day_close=12.0),
                         _snap("BBB", 9, 0, 3.0, 5, 50),
                         _snap("OVN", 2, 0, 1.0, 9, 9),  # overnight only: not today's
                         {"ticker": "NOP", "min": {}}])  # no minute bar since the reset
    sink, clock = _stream(_ns(16, 10), snapshot)
    assert sink.refusal(None) == "totals_gap"
    sink.add(_am("AAA", 16, 9, 9.9, 99), clock.ns)  # inside the snapshot's volume: dropped
    sink.add(_am("AAA", 16, 10, 12.6, 40), clock.ns)  # the snapshot's minute: replaces min.v
    assert sink.totals()[1]["AAA"].volume == 1010.0
    sink.add(_am("AAA", 16, 11, 12.7, 5), clock.ns)
    day, totals = sink.totals()
    assert day == TODAY and snapshot.reads == 1
    assert totals["AAA"] == SymbolDay(12.7, 1015.0, 12.0, True)
    assert totals["BBB"] == SymbolDay(3.0, 50.0, None, False)
    assert set(totals) == {"AAA", "BBB"}
    assert sink.counts["before_repair"] == 1
    assert sink.repaired
    sink.totals()
    assert snapshot.reads == 1


def test_no_repair_before_the_stream_delivers_a_bar_since_the_gap_opened():
    snapshot = Snapshot([_snap("AAA", 10, 0, 1.0, 1, 1)])
    sink, clock = _stream(_ns(10, 0), snapshot)
    with pytest.raises(ListsRefused, match="stream not back"):
        sink.totals()
    assert snapshot.reads == 0
    clock.ns = _ns(10, 2)
    sink.add(_am("AAA", 10, 2, 1.1, 5), clock.ns)  # the late first bar
    assert sink.totals()[1]["AAA"].volume == 6.0
    assert snapshot.reads == 1


def test_the_bars_kept_for_a_repair_are_bounded_per_symbol():
    sink, clock = _stream(_ns(10, 0), Snapshot(fail=True))
    for minute in range(30):
        for k in range(50):
            sink.add(_am(f"S{k}", 10, minute, 1.0, 1), clock.ns)
        with pytest.raises(ListsRefused):
            sink.totals()
    assert sum(len(kept) for kept in sink._since_gap.values()) == 50 * 2


def test_a_failed_snapshot_refuses_and_the_next_call_reads_again():
    snapshot = Snapshot([_snap("AAA", 9, 0, 1.0, 1, 1)], fail=True)
    sink, clock = _stream(_ns(9, 1), snapshot)
    sink.add(_am("BBB", 9, 1, 1.0, 1), clock.ns)
    with pytest.raises(ListsRefused, match="snapshot: http_failed"):
        sink.totals()
    snapshot.fail = False
    assert sink.totals()[1]["AAA"].volume == 1.0
    assert snapshot.reads == 2


def test_a_drop_refuses_until_the_stream_is_back_and_the_snapshot_is_read():
    snapshot = Snapshot([_snap("AAA", 10, 0, 2.0, 1, 77)])
    sink, clock = _stream(snapshot=snapshot)
    clock.ns = _ns(10, 0)
    sink.add(_am("AAA", 4, 1, 1.0, 1), clock.ns)
    sink.down(1, "closed")
    with pytest.raises(ListsRefused, match="stream_down"):
        sink.totals()
    assert snapshot.reads == 0  # never read while the stream is down
    sink.add(_am("AAA", 9, 59, 5.0, 5), clock.ns)  # sent while down: never arrives in truth
    sink.gap(1, 2, "closed")
    with pytest.raises(ListsRefused, match="stream not back"):
        sink.totals()
    sink.add(_am("AAA", 10, 0, 2.0, 1), clock.ns)
    assert sink.totals()[1]["AAA"] == SymbolDay(2.0, 77.0, 2.0, False)


def test_a_drop_that_ended_before_04_00_loses_nothing():
    sink, clock = _stream(_ns(1, 0))
    sink.down(1, "closed")
    clock.ns = _ns(2, 1)
    sink.gap(1, 2, "closed")
    clock.ns = _ns(4, 0)
    sink.add(_am("AAA", 4, 0, 1.0, 3), clock.ns)
    clock.ns = _ns(10, 0)
    assert sink.totals()[1]["AAA"].volume == 3.0
    assert sink.snapshot.reads == 0


def test_a_drop_open_at_04_00_makes_the_day_incomplete():
    sink, clock = _stream(_ns(3, 0))
    sink.down(1, "closed")
    clock.ns = _ns(4, 5)
    sink.gap(1, 2, "closed")
    sink.add(_am("AAA", 4, 5, 1.0, 1), clock.ns)
    sink.totals()
    assert sink.snapshot.reads == 1


def test_the_next_day_starts_whole_when_the_stream_is_up_at_its_start():
    sink, clock = _stream(_ns(9, 0), Snapshot(fail=True))
    clock.ns = _ns(3, 0) + 24 * 3600 * 10**9
    day, totals = sink.totals()
    assert (day, dict(totals)) == (TODAY + datetime.timedelta(days=1), {})


def test_stream_totals_feed_the_lists():
    sink, clock = _stream()
    sink.add(_am("AAA", 4, 0, 12.0, 100), clock.ns)
    sink.add(_am("BBB", 4, 0, 9.0, 300), clock.ns)
    lists = MassiveScreeners(CFG, sink, Listing({"CS": ["AAA", "BBB"]}))
    lists.load(TODAY, {"AAA": 10.0, "BBB": 10.0})
    assert symbols(lists.screener(ScreenerKind.GAINERS, ScreenerSession.PRE)) == ["AAA", "BBB"]
    assert symbols(lists.screener(ScreenerKind.TOP_ACTIVES)) == ["BBB", "AAA"]


def test_read_snapshot_sends_the_key_in_the_header_only_and_refuses_an_empty_answer(monkeypatch):
    import io
    import json

    from tickr.data.massive_lists import read_snapshot

    monkeypatch.setenv(CFG.massive.api_key_variable, "key-canary")
    seen = []

    class Answer(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def opener(request, timeout):
        seen.append((request.full_url, request.get_header("Authorization")))
        return Answer(json.dumps(body).encode())

    body = {"tickers": [{"ticker": "AAA"}]}
    assert read_snapshot(CFG, opener) == [{"ticker": "AAA"}]
    url, header = seen[0]
    assert url == f"https://{CFG.massive.api_host}{CFG.massive.snapshot_path}"
    assert "key-canary" not in url and header == "Bearer key-canary"
    body = {"tickers": []}
    with pytest.raises(ModelRefused, match="snapshot_unreadable"):
        read_snapshot(CFG, opener)


def test_read_and_load_run_without_the_model_libraries(tmp_path):
    """The bot image has no numpy or pandas (`model` extra): reading the closes file and
    loading the lists with a split of the day must not import them."""
    import subprocess
    import sys

    script = f"""
import sys, datetime, json
from pathlib import Path
for name in ("numpy", "pandas"):
    sys.modules[name] = None  # any import of them raises ImportError
from tickr import config
from tickr.data import previous_closes
from tickr.data.massive_lists import MassiveScreeners, ScreenerKind, SymbolDay
cfg = config.load(Path({str(ROOT)!r}) / "config" / "bot.toml", root=Path({str(tmp_path)!r}))
today = datetime.date(2026, 12, 7)
target = previous_closes.path(cfg)
target.parent.mkdir(parents=True)
closes = {{"AAA": [2.0, "2026-12-04"]}}
target.write_text(json.dumps({{"format": 2, "day": "2026-12-07", "closes": closes}}))
closes = previous_closes.read(cfg, today)
class Ref:
    def listing(self, path, query):
        return [{{"ticker": "AAA", "type": "CS"}}] if query["type"] == "CS" else []
    def splits(self, first, last):
        return {{"2026-12-07": [("AAA", 10.0)]}}
class Totals:
    def totals(self):
        return today, {{"AAA": SymbolDay(21.0, 1.0, None, False)}}
lists = MassiveScreeners(cfg, Totals(), Ref())
lists.load(today, closes)
row = lists.screener(ScreenerKind.GAINERS)[0]
assert float(row.fields["base_close"]) == 20.0, row.fields
"""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                          check=False)
    assert done.returncode == 0, done.stderr[-2000:]
