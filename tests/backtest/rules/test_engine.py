"""One made-up day under one set of rules: every order of events inside a minute, by hand."""

from __future__ import annotations

import copy

import pytest

from tickr.backtest.days import FORMAT, Bar, DayHeader, Stock
from tickr.backtest.errors import BacktestRefused
from tickr.backtest.rules.book import parse_rules
from tickr.backtest.rules.engine import run_day
from tickr.backtest.rules.lines import Lines, conditions

from .helpers import BOOK, RULES, Row, flat

HEADER = DayHeader(FORMAT, "2024-01-04", "2024-01-03", 570, 960, 1, 0, 0, 0, 5.0, 1.0, 1e6, True,
                   1)
# 570-574 flat at 10 (+0%), 575 closes at 11.5 (+15%): the signal. The buy is at the next open.
SIGNAL: list[Row] = [*flat(10), (575, 10, 11.5, 10, 11.5, 300_000)]


def stock(rows: list[Row], symbol: str = "AAA", before: float = 10) -> Stock:
    return Stock(symbol, before, rows[-1][4], tuple(Bar(m, o, h, lo, c, v)
                                                    for m, o, h, lo, c, v in rows))


def run(stocks: list[Stock], header: DayHeader = HEADER, **groups):
    raw = copy.deepcopy(RULES)
    for group, values in groups.items():
        raw[group].update(values)
    return run_day(header, stocks, parse_rules(raw, BOOK), BOOK.lines)


def one(rows: list[Row], **groups):
    result = run([stock(SIGNAL + rows)], **groups)
    assert len(result.trades) == 1
    return result.trades[0]


def test_buys_at_the_next_traded_open_and_sells_at_the_last_trade():
    trade = one([(577, 12, 12.5, 11.9, 12.4, 100), (600, 13, 13, 13, 13, 100)])
    assert (trade.signal_minute, trade.buy_minute, trade.buy_price) == (575, 577, 12)
    assert trade.shares == 83
    assert (trade.sell_minute, trade.sell_price, trade.cause) == (600, 13, "last_trade")
    assert trade.net_usd == pytest.approx(83)
    assert trade.change_percent == pytest.approx(30)


def test_the_highest_price_goes_on_after_the_sale_until_everything_is_sold():
    trade = one([(576, 12, 12, 11, 12, 100), (700, 14, 15, 14, 15, 100), (955, 20, 20, 20, 20, 9)],
                exit={"stop_percent": 5})
    assert trade.cause == "stop" and trade.highest_price == 15


def test_slippage_is_paid_on_both_sides_and_told_apart():
    trade = one([(576, 12, 12, 12, 12, 100), (600, 13, 13, 13, 13, 100)],
                money={"slippage_percent": 1})
    assert trade.buy_price == pytest.approx(12.12) and trade.sell_price == pytest.approx(12.87)
    assert trade.slippage_usd == pytest.approx(trade.shares * (0.12 + 0.13))
    assert trade.net_usd == pytest.approx(trade.shares * 0.75)


@pytest.mark.parametrize(("rows", "exits", "sold"), [
    # The stop acts in the minute of the buy.
    ([(576, 12, 12, 11, 11.5, 100)], {"stop_percent": 5}, (576, 11.4, "stop")),
    # Jumped over at the open: sold at the open, not at the stop.
    ([(576, 12, 12, 12, 12, 100), (577, 11, 11.9, 11, 11.9, 100)], {"stop_percent": 5},
     (577, 11, "stop")),
    # Stop and target inside one bar: the stop is taken.
    ([(576, 12, 14, 11, 13, 100)], {"stop_percent": 5, "target_percent": 10},
     (576, 11.4, "stop")),
    ([(576, 12, 14, 12, 13, 100)], {"stop_percent": 5, "target_percent": 10},
     (576, 13.2, "target")),
    # Jumped over the target at the open and fell to the stop: the open came first.
    ([(576, 12, 12, 12, 12, 100), (577, 14, 14, 11, 11, 100)],
     {"stop_percent": 5, "target_percent": 10}, (577, 14, "target")),
    # The trailing stop follows the highest price of finished minutes only.
    ([(576, 12, 15, 12, 15, 100), (577, 15, 15, 13, 14, 100)], {"trail_percent": 10},
     (577, 13.5, "trail")),
    ([(576, 12, 12, 12, 12, 100), (577, 12, 20, 12, 20, 100)], {"trail_percent": 10},
     (577, 20, "last_trade")),
    # Exits that need a finished minute sell at the next open.
    ([(576, 12, 12, 12, 12, 100), (577, 8, 8, 8, 8, 100), (578, 9, 9, 9, 9, 100)],
     {"below_vwap_minutes": 1}, (578, 9, "below_vwap")),
    ([(576, 12, 12, 12, 12, 100), (577, 5, 5, 5, 5, 100), (578, 6, 6, 6, 6, 100)],
     {"trend_down": True}, (578, 6, "trend_down")),
    ([(576, 12, 12, 12, 12, 100), (580, 12, 12, 12, 12, 100), (581, 13, 13, 13, 13, 100)],
     {"after_minutes": 5}, (581, 13, "after_minutes")),
    # No trade when the time was up: sold at the stock's next one.
    ([(576, 12, 12, 12, 12, 100), (590, 13, 14, 13, 14, 100), (620, 15, 15, 15, 15, 100)],
     {"after_minutes": 5}, (590, 13, "after_minutes")),
    ([(576, 12, 12, 12, 12, 100), (956, 14, 15, 14, 15, 100)], {}, (956, 14, "flat_time")),
])
def test_what_sells_and_at_which_price(rows, exits, sold):
    trade = one(rows, exit=exits)
    assert (trade.sell_minute, trade.sell_price, trade.cause) == pytest.approx(sold)


def test_the_stop_line_is_kept_by_change():
    trade = one([(576, 12, 12, 12, 12, 100), (577, 12, 14, 12, 14, 100), (578, 14, 14, 14, 14, 9)],
                exit={"stop_percent": 10, "trail_percent": 10})
    assert trade.stops == [(576, pytest.approx(10.8)), (578, pytest.approx(12.6))]


NEXT: list[Row] = [(576, 12, 12, 12, 12, 100), (577, 12, 12, 12, 12, 100)]


@pytest.mark.parametrize(("rows", "groups", "cause"), [
    ([(580, 12, 12, 12, 12, 100)], {}, "late"),
    ([], {}, "late"),
    (NEXT, {"money": {"position_usd": 50, "volume_share_percent": 1}, "scale": 1e-5}, "thin"),
    ([(576, 60, 60, 60, 60, 100)], {"money": {"position_usd": 50}}, "size"),
])
def test_a_buy_that_was_signalled_and_refused_says_why(rows, groups, cause):
    scale = groups.pop("scale", 1)
    volume = [(m, o, h, lo, c, max(1, round(v * scale)) if m != 570 else 10**6)
              for m, o, h, lo, c, v in SIGNAL + rows]
    if scale != 1:  # the usual minute of the buy no longer holds the big first one
        small = [(570 - 30 + i, 10, 10, 10, 10, 1) for i in range(25)]
        volume = [(500, 10, 10, 10, 10, 10**6), *small, *volume[1:]]
    result = run([stock(volume)], **groups)
    assert not result.trades
    assert (result.not_bought[0].cause, result.not_bought[0].minute) == (cause, 575)


def test_the_more_traded_stock_goes_first_when_slots_or_money_run_out():
    small = stock([(m, o, h, lo, c, v // 2) for m, o, h, lo, c, v in SIGNAL + NEXT], "AAA")
    big = stock(SIGNAL + NEXT, "BBB")
    by_slots = run([small, big], money={"positions": 1})
    assert [t.symbol for t in by_slots.trades] == ["BBB"]
    assert by_slots.not_bought[0].cause == "positions"
    by_cash = run([small, big], money={"cash_usd": 1000, "position_usd": 1000})
    # 1000 dollars buy 83 shares for 996: the 4 left do not buy one more.
    assert [t.symbol for t in by_cash.trades] == ["BBB"]
    assert by_cash.not_bought[0].cause == "cash"


def test_money_freed_inside_a_minute_is_not_there_at_its_open():
    first = stock([*SIGNAL, (576, 12, 12, 12, 12, 100), (577, 12, 12, 6, 6, 100)], "AAA")
    later = [(m + 1, o, h, lo, c, v) for m, o, h, lo, c, v in SIGNAL]
    second = stock([*later, (577, 12, 12, 12, 12, 100)], "BBB")
    result = run([first, second], exit={"stop_percent": 5}, money={"positions": 1})
    assert [t.symbol for t in result.trades] == ["AAA"]
    assert result.not_bought[0].cause == "positions"


def test_an_open_loss_stops_new_buys_without_looking_into_the_minute():
    first = stock([*SIGNAL, (576, 12, 12, 12, 12, 100), (577, 12, 12, 6, 6, 100),
                   (578, 6, 6, 6, 6, 100)], "AAA")

    def second(shift: int) -> Stock:
        return stock([(m + shift, o, h, lo, c, v) for m, o, h, lo, c, v in SIGNAL]
                     + [(576 + shift, 12, 12, 12, 12, 100)], "BBB")

    money = {"day_loss_usd": 100}
    # The fall to 6 happens inside 577: a buy at the open of 577 cannot know it, one at 578 does.
    assert len(run([first, second(1)], money=money).trades) == 2
    result = run([first, second(2)], money=money)
    assert [t.symbol for t in result.trades] == ["AAA"]
    assert result.not_bought[0].cause == "day_loss"


def test_buys_of_one_stock_are_counted():
    rows = [(576, 12, 12, 11, 12, 100), (577, 12, 12, 12, 12, 100), (578, 12, 12, 11, 11, 100),
            (579, 12, 12, 12, 12, 100), (580, 12, 12, 12, 12, 100)]
    for allowed, bought in ((1, [576]), (2, [576, 578])):
        result = run([stock(SIGNAL + rows)], entry={"buys_per_stock": allowed},
                     exit={"stop_percent": 5})
        assert [t.buy_minute for t in result.trades] == bought


def test_a_stock_never_bought_names_its_closest_minute():
    rows = [*flat(10), (575, 10, 11.5, 10, 11.5, 10)]
    result = run([stock(rows)], entry={"volume_times": 2, "above_vwap": True})
    assert result.not_bought[0].minute == 575
    assert result.not_bought[0].failed == ("volume_times",)
    quiet = run([stock([(300, 10, 10, 10, 10, 300_000)])])
    assert (quiet.not_bought[0].minute, quiet.not_bought[0].failed) == (None, ())


def test_rules_below_the_floors_of_the_day_file_are_refused():
    header = DayHeader(**{**HEADER.__dict__, "min_high_percent": 12.0})
    with pytest.raises(BacktestRefused) as caught:
        run([stock(SIGNAL)], header)
    assert caught.value.cause == "rules_invalid" and "rise_percent" in caught.value.detail


def test_a_price_that_does_not_move_is_not_above_its_own_band():
    x = Lines(stock([(570 + i, 1.82, 1.82, 1.82, 1.82, 100) for i in range(60)]), BOOK.lines, 570)
    entry = parse_rules({**RULES, "entry": {**RULES["entry"], "above_band": True}}, BOOK).entry
    band = conditions(x, entry)[-1]
    assert band.key == "above_band" and not any(map(band.holds, range(60)))


def test_the_trend_strength_is_below_zero_while_the_price_falls():
    def strength(step: float) -> float:
        prices = [20 + step * i for i in range(60)]
        return Lines(stock([(570 + i, p, p + .1, p - .1, p, 100) for i, p in enumerate(prices)]),
                     BOOK.lines, 570).adx[-1]
    assert strength(.2) > 90 and strength(-.2) < -90


def test_no_line_looks_ahead():
    """Every condition on a day cut after minute i says the same as on the whole day."""
    rows = [(560 + i, p, p + 0.3, p - 0.2, p + (0.1 if i % 3 else -0.1), 1000 * (1 + i % 7))
            for i in range(60) for p in [10 + i * 0.05 - (i % 11) * 0.12]]
    entry = parse_rules({**RULES, "entry": {
        **RULES["entry"], "new_high_minutes": 3, "above_opening_range": True, "above_vwap": True,
        "trend_up": True, "volume_times": 1.5, "max_above_vwap_percent": 2, "max_rsi": 60,
        "macd_up": True, "min_adx": 15, "above_band": True},
    }, BOOK).entry
    whole = conditions(Lines(stock(rows), BOOK.lines, 570), entry)
    for cut in range(1, len(rows) + 1):
        part = conditions(Lines(stock(rows[:cut]), BOOK.lines, 570), entry)
        i = cut - 1
        assert [(c.key, c.holds(i), c.value(i), c.limit(i)) for c in part] == \
            [(c.key, c.holds(i), c.value(i), c.limit(i)) for c in whole]
    for c in whole:  # each condition both holds and fails somewhere, so the test sees it
        if c.key not in ("rise_percent", "price_usd", "traded_usd"):
            assert len({c.holds(i) for i in range(len(rows))}) == 2, c.key
