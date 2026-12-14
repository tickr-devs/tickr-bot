"""SymbolSeries gives exactly the indicator functions' values, bar by bar, and a strategy decides
the same on a kept series as on the bar list."""

from __future__ import annotations

import copy
import random
import tomllib
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from strategy_bars import NY, SIZING, quote

from tickr.strategy import indicators as ind
from tickr.strategy import price_action_v3 as v3
from tickr.strategy.base import SymbolContext
from tickr.strategy.series import SeriesNeeds, SymbolSeries
from tickr.types import Bar

ROOT = Path(__file__).resolve().parents[2]
SYMBOL = "RAND"
NEEDS = SeriesNeeds((3, 9, 20), (1, 14), 6, 13)


def random_day(rng: random.Random, day: date, price: float, count: int, open_at=(9, 30),
               skip: float = 0.2, scale: int = 1) -> tuple[list[Bar], float]:
    """`count` minutes from `open_at` (New York), some without a bar (thin minutes), some with
    zero volume, prices with two to four decimals."""
    bars = []
    start = datetime(day.year, day.month, day.day, *open_at, tzinfo=NY)
    for i in range(count):
        o = price
        price = max(0.01, price * (1 + rng.gauss(0, 0.01)))
        if rng.random() < skip:
            continue
        places = rng.choice((2, 3, 4))
        high = max(o, price) * (1 + rng.random() * 0.005)
        low = min(o, price) * (1 - rng.random() * 0.005)
        volume = 0 if rng.random() < 0.05 else rng.randint(1, 50_000) * scale
        bars.append(Bar(SYMBOL, start + timedelta(minutes=i), *(
            Decimal(str(round(x, places))) for x in (o, high, low, price)), Decimal(volume)))
    return bars, price


def history(rng: random.Random, sessions: int = 3) -> tuple[list[list[Bar]], list[Bar]]:
    prior, price = [], rng.uniform(0.5, 80)
    for k in range(sessions):
        bars, price = random_day(rng, date(2026, 12, 1 + k), price, 60)
        prior.append(bars)
    today, _ = random_day(rng, date(2026, 12, 8), price, 90, scale=3)
    return prior, today


@pytest.mark.parametrize("seed", range(12))
def test_every_value_equals_the_indicator_functions(seed):
    rng = random.Random(seed)
    prior, today = history(rng)
    bars = [b for s in prior for b in s] + today
    series = SymbolSeries(SYMBOL, NEEDS, prior)
    volume = {k: SymbolSeries(SYMBOL, replace(NEEDS, volume_sessions=k), prior)
              for k in (1, 2, 3, 4)}
    for n, bar in enumerate(bars, start=1):
        series.append(bar)
        for kept in volume.values():
            kept.append(bar)
        upto = bars[:n]
        closes = [b.close for b in upto]
        session = ind.current_session(upto)
        assert series.consistent and series.count == n and series.last is bar
        for p in NEEDS.ema_periods:
            assert series.ema(p) == ind.ema_series(closes, p)[-1]
        for p in NEEDS.atr_periods:
            assert series.atr(p) == ind.atr_series(upto, p)[-1]
        assert series.vwap() == ind.vwap_series(session)[-1]
        assert series.session_dollar_volume == ind.dollar_volume(session)
        assert series.session_count == len(session)
        for k in (1, 2, 3):
            assert volume[k].relative_volume(k) == ind.relative_volume(session, prior, k)
        assert volume[4].relative_volume(4) is None  # three prior sessions given
        assert series.tail() == tuple(upto[-NEEDS.tail_bars:])
        assert series.session_tail() == tuple(session[-NEEDS.session_tail_bars:])


def test_a_copy_goes_on_alone():
    prior, today = history(random.Random(1))
    base = SymbolSeries.of(SYMBOL, [b for s in prior for b in s], prior, NEEDS)
    twin = base.copy()
    twin.extend(today)
    assert base.count == sum(len(s) for s in prior)
    whole = SymbolSeries.of(SYMBOL, [b for s in prior for b in s] + today, prior, NEEDS)
    assert (twin.ema(20), twin.atr(14), twin.vwap(), twin.tail(), twin.count) == (
        whole.ema(20), whole.atr(14), whole.vwap(), whole.tail(), whole.count)


def test_another_symbol_or_an_older_start_is_inconsistent_for_good():
    _, today = history(random.Random(2))
    series = SymbolSeries.of(SYMBOL, today[:5], (), NEEDS)
    series.append(today[3])
    assert not series.consistent
    series.append(today[6])
    assert not series.consistent
    other = SymbolSeries.of(SYMBOL, [replace(today[0], symbol="OTHR")], (), NEEDS)
    assert not other.consistent


def test_relative_volume_only_for_the_sessions_kept():
    prior, today = history(random.Random(4))
    series = SymbolSeries.of(SYMBOL, today, prior, replace(NEEDS, volume_sessions=2))
    with pytest.raises(ValueError):
        series.relative_volume(3)


def test_prior_sessions_out_of_time_order_give_the_same_relative_volume():
    prior, today = history(random.Random(5))
    shuffled = [list(reversed(s)) for s in prior]
    needs = replace(NEEDS, volume_sessions=3)
    ordered = SymbolSeries.of(SYMBOL, today, prior, needs)
    assert SymbolSeries.of(SYMBOL, today, shuffled, needs).relative_volume(3) == (
        ordered.relative_volume(3)) == ind.relative_volume(
        ind.current_session(today), shuffled, 3)


def test_needs_cover():
    assert NEEDS.covers(SeriesNeeds((9,), (14,), 6, 13))
    assert not NEEDS.covers(SeriesNeeds((10,), (14,), 6, 13))
    assert not NEEDS.covers(SeriesNeeds((9,), (14,), 7, 0))
    five = replace(NEEDS, volume_sessions=5)
    assert five.covers(NEEDS) and not NEEDS.covers(five)
    assert not five.covers(replace(NEEDS, volume_sessions=4))


def v3_strategy():
    values = tomllib.loads((ROOT / "strategies" / "price-action-v3" / "strategy.toml")
                           .read_text())
    values = copy.deepcopy(values)
    values["indicators"]["warmup_period_multiple"] = 1
    values["indicators"]["relative_volume_sessions"] = 3
    values["indicators"]["minimum_relative_volume"] = 0.5
    values["liquidity"]["min_dollar_volume_usd"] = 1000
    values["spike"]["min_bar_dollar_volume_usd"] = 1000
    values["spike"]["min_volume_ratio"] = 2.0
    values["spike"]["min_move_atr"] = 0.5
    return v3.create(values)


seen: set = set()


@pytest.mark.parametrize("seed", range(20))
def test_v3_decides_the_same_on_a_kept_series(seed):
    """Every minute of a random day: the decision on the bar list (series built inside) equals
    the one on a series kept from the history and appended a bar at a time."""
    rng = random.Random(seed)
    strategy = v3_strategy()
    prior, today = history(rng)
    past = [b for s in prior for b in s]
    kept = SymbolSeries.of(SYMBOL, past, prior, strategy.series_needs)
    verdicts = set()
    for n, bar in enumerate(today, start=1):
        kept.append(bar)
        bars = tuple(past + today[:n])
        ask = rng.choice((bar.close, bar.high))
        q = quote(ask - Decimal("0.01"), ask, SYMBOL) if rng.random() < 0.7 else None
        plain = SymbolContext(SYMBOL, bars, tuple(prior), q, sizing=SIZING)
        fast = replace(plain, series=kept)
        expected = strategy.evaluate(plain)
        assert strategy.evaluate(fast) == expected
        verdicts.add(expected.verdict)
    seen.update(verdicts)


def test_a_series_that_does_not_serve_the_strategy_is_not_used():
    strategy = v3_strategy()
    prior, today = history(random.Random(3))
    bars = tuple(b for s in prior for b in s) + tuple(today)
    narrow = SymbolSeries.of(SYMBOL, bars, prior, SeriesNeeds((9,), (14,), 1, 1))
    plain = SymbolContext(SYMBOL, bars, tuple(prior), sizing=SIZING)
    assert strategy.series(replace(plain, series=narrow)) is not narrow
    assert strategy.evaluate(replace(plain, series=narrow)) == strategy.evaluate(plain)


@pytest.mark.parametrize("volume", ["1.5", "100.0", "7E+2"])
def test_volumes_not_written_as_plain_whole_numbers_keep_their_decimals(volume):
    prior, today = history(random.Random(6))
    prior = [[replace(b, volume=Decimal(volume)) for b in s] for s in prior]
    series = SymbolSeries.of(SYMBOL, today, prior, replace(NEEDS, volume_sessions=3))
    expected = ind.relative_volume(ind.current_session(today), prior, 3)
    assert str(series.relative_volume(3)) == str(expected)
