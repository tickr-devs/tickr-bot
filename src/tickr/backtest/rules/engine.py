"""One past day under one set of rules: what would have been bought and sold, and for how much.

How a minute goes, in this order, so that nothing is decided with a price not yet seen:

1. At its open: sales decided on the minute before, the sale of everything at `flat_time`, the
   sale of a position held for `after_minutes`, and a stop or target the price has jumped over.
2. At its open: buys signalled by the stock's last finished minute. Several at once share the money
   by size, the stock with more money traded so far first. Slots and money freed by step 1 count,
   those freed later in the minute do not.
3. Inside it: the stop, then the profit target. When the price reached both after the open the
   stop is taken: the bar does not say which came first.
4. At its close: the exits that need a finished minute, and the entry conditions.

Raise `ENGINE` with every change here, in `lines.py` or in how `days.py` reads a stock that can
change a result: kept results of another version are not read.

Every price is a trade's, moved against the buyer by `slippage_percent`. Spread, fees, halts and
orders filled in part are not modelled.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from math import inf

from tickr.backtest.errors import BacktestRefused
from tickr.backtest.rules.book import LineSettings, Rules
from tickr.backtest.rules.days import DayHeader, Stock
from tickr.backtest.rules.lines import Condition, Lines, conditions

# Part of the key of every kept result (store.py).
ENGINE = 1


@dataclass
class Trade:
    symbol: str
    signal_minute: int
    """The finished minute on which all conditions held."""
    buy_minute: int
    buy_price: float
    shares: int
    sell_minute: int = 0
    sell_price: float = 0.0
    cause: str = ""
    """stop, trail, target, below_vwap, trend_down, after_minutes, flat_time or last_trade (the
    stock did not trade again that day)."""
    stops: list[tuple[int, float]] = field(default_factory=list)
    """(minute, stop price in force from it on), one entry per change."""
    slippage_usd: float = 0.0
    net_usd: float = 0.0
    change_percent: float = 0.0
    """The stock's change at the regular close, known only later: what kind of stock it was."""
    highest_price: float = 0.0
    """Highest price from the buy to `flat_time`, sold before it or not."""


@dataclass(frozen=True)
class NotBought:
    """Why a stock of the day was never bought. With a `cause` all conditions held at `minute` but
    the buy was refused: positions, day_loss, size (one share costs more than `position_usd`), thin
    (too little volume for one share), cash (the money left does not buy one) or late (no trade
    soon after). Without one, `minute` is the minute closest to a buy and `failed` the
    conditions missing on it; None when nothing traded inside the buying hours."""

    symbol: str
    cause: str | None
    minute: int | None
    failed: tuple[str, ...] = ()


@dataclass(frozen=True)
class DayResult:
    day: str
    trades: tuple[Trade, ...]
    """By buy time, then symbol."""
    not_bought: tuple[NotBought, ...]
    net_usd: float


@dataclass
class _Book:
    """One stock during the day."""

    lines: Lines
    checks: list[Condition]
    at: dict[int, int]
    """Bar index by minute."""
    trade: Trade | None = None
    top: float = 0.0
    below: int = 0
    sell: str = ""
    bought: int = 0
    done: int = -1
    """Last bar on which a buy was settled or a position was held: its close gives no signal."""
    refused: tuple[str, int] | None = None
    ended: int | None = None
    """Minute of a signal on the stock's last trade of the day: nothing follows to buy at."""


def check_day_holds(header: DayHeader, rules: Rules) -> None:
    """Refuses rules that could buy a stock the day file leaves out."""
    for name, asked, held in (
            ("rise_percent", rules.entry.rise_percent, header.min_high_percent),
            ("price_usd", rules.entry.price_usd, header.min_price_usd),
            ("traded_usd", rules.entry.traded_usd, header.min_volume_usd)):
        if asked < held:
            raise BacktestRefused("rules_invalid", f"{name} must be at least {held:g}")


class _Day:
    def __init__(self, header: DayHeader, stocks: Sequence[Stock], rules: Rules,
                 settings: LineSettings) -> None:
        self.rules, self.settings = rules, settings
        self.slip = rules.money.slippage_percent / 100
        self.cash = rules.money.cash_usd
        self.made = 0.0
        self.trades: list[Trade] = []
        self.open: dict[str, _Book] = {}
        self.books = []
        for stock in stocks:
            x = Lines(stock, settings, header.open_minute)
            self.books.append(_Book(x, conditions(x, rules.entry),
                                    {t: i for i, t in enumerate(x.minute)}))

    def signals(self) -> dict[int, list[tuple[_Book, int]]]:
        """(stock, signal bar) by the minute of the stock's next trade, where the buy would be."""
        entry, out = self.rules.entry, defaultdict(list)
        for book in self.books:
            minute, holds = book.lines.minute, [c.holds for c in book.checks]
            for i, t in enumerate(minute):
                if entry.from_time <= t <= entry.to_time and all(h(i) for h in holds):
                    if i + 1 < len(minute):
                        out[minute[i + 1]].append((book, i))
                    else:
                        book.ended = t
        return out

    def shut(self, book: _Book, minute: int, price: float, cause: str, limit: bool = False) -> None:
        trade = book.trade
        trade.sell_minute, trade.cause = minute, cause
        trade.sell_price = price if limit else price * (1 - self.slip)
        trade.slippage_usd += (price - trade.sell_price) * trade.shares
        trade.net_usd = (trade.sell_price - trade.buy_price) * trade.shares
        self.cash += trade.sell_price * trade.shares
        self.made += trade.net_usd
        self.trades.append(trade)
        book.trade, book.sell = None, ""
        del self.open[trade.symbol]

    def stop(self, book: _Book) -> tuple[float, str]:
        """The stop in force and what set it; 0 without one."""
        x, buy = self.rules.exit, book.trade.buy_price
        fixed = buy * (1 - x.stop_percent / 100) if x.stop_percent else 0.0
        trail = book.top * (1 - x.trail_percent / 100) if x.trail_percent else 0.0
        return (trail, "trail") if trail > fixed else (fixed, "stop")

    def target(self, book: _Book) -> float:
        """The price of the limit sale; out of reach without one."""
        percent = self.rules.exit.target_percent
        return book.trade.buy_price * (1 + percent / 100) if percent else inf

    def at_open(self, book: _Book, i: int, minute: int) -> None:
        price, (stop, cause) = book.lines.open[i], self.stop(book)
        rules = self.rules.exit
        book.done = i
        if book.sell:
            self.shut(book, minute, price, book.sell)
        elif minute >= rules.flat_time:
            self.shut(book, minute, price, "flat_time")
        elif rules.after_minutes and minute - book.trade.buy_minute >= rules.after_minutes:
            self.shut(book, minute, price, "after_minutes")
        elif price <= stop:
            self.shut(book, minute, price, cause)
        elif price >= self.target(book):
            self.shut(book, minute, price, "target", limit=True)

    def buy(self, minute: int, wanted: list[tuple[_Book, int]]) -> None:
        money, ready = self.rules.money, []
        for book, i in wanted:
            if book.trade or book.done >= i or book.bought >= self.rules.entry.buys_per_stock:
                continue
            signal = book.lines.minute[i]
            if minute - signal > self.settings.late_minutes \
                    or minute >= self.rules.exit.flat_time:
                book.refused = book.refused or ("late", signal)
            else:
                ready.append((book, i))
            book.done = i + 1
        ready.sort(key=lambda w: (-w[0].lines.traded[w[1]], w[0].lines.stock.symbol))
        for book, i in ready:
            x, at = book.lines, i + 1
            price = x.open[at] * (1 + self.slip)
            room = int(x.usual[at] * self.settings.volume_minutes
                       * money.volume_share_percent / 100)
            shares = min(int(min(money.position_usd, self.cash) / price), room)
            cause = None
            if len(self.open) >= money.positions:
                cause = "positions"
            elif money.day_loss_usd is not None and self.lost(minute) >= money.day_loss_usd:
                cause = "day_loss"
            elif shares < 1:
                cause = "size" if price > money.position_usd else "cash" if room else "thin"
            if cause:
                book.refused = book.refused or (cause, x.minute[i])
                continue
            self.cash -= shares * price
            book.trade = Trade(x.stock.symbol, x.minute[i], minute, price, shares,
                               slippage_usd=(price - x.open[at]) * shares)
            book.top, book.below = x.open[at], 0
            book.bought += 1
            self.open[x.stock.symbol] = book

    def lost(self, minute: int) -> float:
        """Loss of the day so far, open losses included at the last close before `minute`."""
        total = self.made
        for book in self.open.values():
            x, trade = book.lines, book.trade
            # `done` is the last bar seen: this minute's, when the stock trades in it.
            i = book.done - (x.minute[book.done] == minute)
            if trade.buy_minute < minute:
                total += min(0.0, (x.close[i] - trade.buy_price) * trade.shares)
        return -total

    def inside(self, book: _Book, i: int, minute: int) -> None:
        x, rules, trade = book.lines, self.rules.exit, book.trade
        stop, cause = self.stop(book)
        if stop and (not trade.stops or trade.stops[-1][1] != stop):
            trade.stops.append((minute, stop))
        if stop and x.low[i] <= stop:
            self.shut(book, minute, min(stop, x.open[i]), cause)
            return
        if x.high[i] >= (target := self.target(book)):
            self.shut(book, minute, target, "target", limit=True)
            return
        book.top = max(book.top, x.high[i])
        if rules.below_vwap_minutes:
            book.below = book.below + 1 if x.close[i] < x.vwap[i] else 0
            if book.below >= rules.below_vwap_minutes:
                book.sell = "below_vwap"
        if not book.sell and rules.trend_down and x.fast[i] < x.slow[i]:
            book.sell = "trend_down"

    def run(self) -> None:
        wanted = self.signals()
        if not wanted:
            return
        last = max(max(b.lines.minute[-1] for b in self.books), self.rules.exit.flat_time)
        for minute in range(min(wanted), last + 1):
            for book in list(self.open.values()):
                if (i := book.at.get(minute)) is not None:
                    self.at_open(book, i, minute)
            if minute in wanted:
                self.buy(minute, wanted[minute])
            for book in list(self.open.values()):
                if (i := book.at.get(minute)) is not None:
                    self.inside(book, i, minute)
        for book in list(self.open.values()):
            self.shut(book, book.lines.minute[-1], book.lines.close[-1], "last_trade")
        by_symbol = {b.lines.stock.symbol: b.lines for b in self.books}
        for trade in self.trades:
            x = by_symbol[trade.symbol]
            trade.change_percent = x.stock.change_percent
            trade.highest_price = max(
                h for t, h in zip(x.minute, x.high, strict=True)
                if trade.buy_minute <= t < self.rules.exit.flat_time)


def _not_bought(book: _Book, rules: Rules) -> NotBought:
    symbol = book.lines.stock.symbol
    if book.refused:
        return NotBought(symbol, *book.refused)
    if book.ended is not None:
        return NotBought(symbol, "late", book.ended)
    best, at, failed = len(book.checks) + 1, None, ()
    for i, t in enumerate(book.lines.minute):
        if rules.entry.from_time <= t <= rules.entry.to_time:
            missing = tuple(c.key for c in book.checks if not c.holds(i))
            if len(missing) < best:
                best, at, failed = len(missing), t, missing
    return NotBought(symbol, None, at, failed)


def run_day(header: DayHeader, stocks: Sequence[Stock], rules: Rules, settings: LineSettings,
            reasons: bool = True) -> DayResult:
    """`reasons=False` leaves `not_bought` empty: it takes longer than the trades."""
    check_day_holds(header, rules)
    day = _Day(header, stocks, rules, settings)
    day.run()
    trades = tuple(sorted(day.trades, key=lambda t: (t.buy_minute, t.symbol)))
    missed = tuple(_not_bought(b, rules) for b in day.books if not b.bought) if reasons else ()
    return DayResult(header.day, trades, missed, sum(t.net_usd for t in trades))
