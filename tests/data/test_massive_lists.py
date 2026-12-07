"""The screener lists from Massive bars: the model's list rules, the universe, the previous closes
and the refusals; no network (a listing stand-in)."""

from __future__ import annotations

import datetime
from dataclasses import replace
from pathlib import Path

import pytest

from tickr import config
from tickr.calendar import SessionCalendar
from tickr.data.base import MarketDataError, ScreenerKind, ScreenerSession
from tickr.data.massive_lists import (
    GROUPED_QUERY,
    TICKERS_PATH,
    ListsRefused,
    MassiveScreeners,
    SymbolDay,
)
from tickr.model import features
from tickr.model.errors import ModelRefused

ROOT = Path(__file__).resolve().parents[2]
CFG = config.load(ROOT / "config" / "bot.toml")
CALENDAR = SessionCalendar.load(ROOT / "config" / "calendar")
TODAY = datetime.date(2026, 12, 7)  # a Monday: the previous session is Friday
PREVIOUS = "2026-12-04"
GROUPED = f"{CFG.massive.grouped_daily_path}/{PREVIOUS}"


class Listing:
    """Massive's REST listings by path; `refuse` names a path that refuses."""

    def __init__(self, tickers: dict[str, list[str]], closes: dict[str, float],
                 refuse: str | None = None) -> None:
        self.tickers, self.closes, self.refuse = tickers, closes, refuse
        self.calls: list[tuple[str, dict[str, str]]] = []

    def listing(self, path, query):
        self.calls.append((path, dict(query)))
        if path == self.refuse:
            raise ModelRefused("reference_unreadable", path)
        if path == TICKERS_PATH:
            return [{"ticker": t, "type": query["type"], "primary_exchange": "XNAS",
                     "currency_name": "usd"} for t in self.tickers.get(query["type"], [])]
        if path == GROUPED:
            assert query == GROUPED_QUERY
            return [{"T": t, "c": c} for t, c in self.closes.items()]
        return []


class Totals:
    def __init__(self, days: dict[str, SymbolDay]) -> None:
        self.days = days
        self.gap = False

    def totals(self):
        if self.gap:
            raise MarketDataError("stream gap not backfilled")
        return self.days


def screeners(days, tickers, closes, size=None, refuse=None):
    cfg = CFG
    if size is not None:
        cfg = replace(CFG, massive=replace(CFG.massive, lists_size=size))
    lists = MassiveScreeners(cfg, Totals(days), CALENDAR, Listing(tickers, closes, refuse))
    lists.load(TODAY)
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
        "AAA", "XNAS", "USD", "CS")
    assert row.fields["change_ratio"] == repr(12.0 / 10.0 - 1)
    assert lists.provider == "massive"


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
    assert lists.screener(ScreenerKind.GAINERS)[0].security_type == "ADRC"
    assert symbols(lists.screener(ScreenerKind.TOP_ACTIVES)) == ["CS"]


def test_universe_and_previous_closes_are_read_once_at_load():
    days = {"AAA": day(11.0, 1)}
    lists = screeners(days, {"CS": ["AAA"]}, {"AAA": 10.0})
    calls = len(lists.reference.calls)
    for kind in ScreenerKind:
        lists.screener(kind)
    assert len(lists.reference.calls) == calls
    assert [path for path, _q in lists.reference.calls] == [TICKERS_PATH, TICKERS_PATH, GROUPED]


@pytest.mark.parametrize("refuse", [TICKERS_PATH, GROUPED])
def test_a_failed_load_refuses_every_list(refuse):
    lists = MassiveScreeners(CFG, Totals({}), CALENDAR,
                             Listing({"CS": ["AAA"]}, {"AAA": 1.0}, refuse))
    with pytest.raises(ListsRefused) as caught:
        lists.load(TODAY)
    assert caught.value.cause == "reference_unreadable"
    with pytest.raises(ListsRefused, match="lists_not_loaded"):
        lists.screener(ScreenerKind.GAINERS)


def test_empty_previous_closes_or_universe_refuse():
    with pytest.raises(ListsRefused, match="previous_closes_missing"):
        screeners({}, {"CS": ["AAA"]}, {})
    with pytest.raises(ListsRefused, match="universe_empty"):
        screeners({}, {}, {"AAA": 1.0})


def test_an_unreadable_close_refuses():
    with pytest.raises(ListsRefused, match="previous_closes_unreadable"):
        screeners({}, {"CS": ["AAA"]}, {"AAA": "1.0"})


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
