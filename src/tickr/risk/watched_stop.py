"""The bot-watched stop outside the regular session (design v2.1 section 3: the
broker's stop, otherwise the bot's): Webull takes no stop in the pre-market or the
post-market (F7), so the bot checks each extended trade's stop price itself on every pass.

`watch` is one check of one trade: pure, no I/O. It answers HOLD (nothing to do), BREACH
(request the exit) or BLIND (fence entries, alert, exit from the last usable bid). The caller
owns the state between checks and supplies `feed_alive`: whether the market data feed itself is
proven alive (the liveness signal probe Q1 picks), so a thin book that has not changed is not
mistaken for a dead feed.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from tickr.config import Config
from tickr.risk.ticks import round_to_tick
from tickr.risk.timers import WindowKind
from tickr.types import Quote


class Watch(StrEnum):
    HOLD = "hold"
    BREACH = "breach"
    BLIND = "blind"


@dataclass(frozen=True)
class WatchQuote:
    """What the engine watches one symbol with: its latest book, whether the feed that
    delivered it is proven alive for this symbol (the caller's liveness rule, probe Q1), and
    its newest extended-session trade (an exit's price when the book is not usable)."""

    quote: Quote
    feed_alive: bool
    last_price: Decimal | None = None  # the symbol's newest extended-session trade, if any
    last_trade_time: datetime | None = None
    # A trade handed to the regular session: the regular prints of its latest ticks read that
    # were not given before, each (price, time); each distinct time at or under the stop counts.
    prints: tuple[tuple[Decimal, datetime], ...] = ()
    newest_print: tuple[Decimal, datetime] | None = None  # that symbol's newest regular print


@dataclass(frozen=True)
class WatchLimits:
    max_quote_age_seconds: Decimal
    max_clock_skew_seconds: Decimal
    max_spread_ratio: Decimal
    confirm_checks: int
    max_gap_seconds: Decimal
    blind_seconds: Decimal
    alive_book_max_age_seconds: Decimal


def watch_limits(kind: WindowKind, config: Config) -> WatchLimits:
    """The watch limits of an extended window; the regular window has a broker stop."""
    session = config.session
    if kind is WindowKind.PRE:
        age, spread = session.premarket_max_quote_age_seconds, session.premarket_max_spread_ratio
    elif kind is WindowKind.POST:
        age, spread = (session.postmarket_max_quote_age_seconds,
                       session.postmarket_max_spread_ratio)
    else:
        raise ValueError(f"no bot-watched stop in the {kind} window: it has a broker stop")
    return WatchLimits(age, config.risk.max_clock_skew_seconds, spread,
                       session.extended_stop_confirm_checks,
                       session.extended_watch_max_gap_seconds, session.extended_blind_seconds,
                       session.extended_alive_book_max_age_seconds)


@dataclass(frozen=True)
class WatchState:
    """What one trade's watch remembers between checks. Times are monotonic seconds, except
    `last_usable_time`, the provider time of the last usable book. `last_safe` is the last
    check that saw a usable book with the bid above the stop (None: none yet, count from
    `started`); `breach_checks` counts usable books at or under the stop since then (a broken
    book in between neither counts nor clears them), and newest trades at or under the stop,
    each counted once by its trade time (`last_counted_trade`). `after_outage`: the first check
    after the process started with this trade open; nothing was watched meanwhile, so that
    check holds only on a usable book above the stop and is BLIND otherwise."""

    started: float
    last_check: float | None = None
    last_safe: float | None = None
    last_usable: float | None = None
    last_usable_bid: Decimal | None = None
    last_usable_time: datetime | None = None
    breach_checks: int = 0
    last_counted_trade: datetime | None = None
    after_outage: bool = False


@dataclass(frozen=True)
class WatchResult:
    verdict: Watch
    cause: str
    state: WatchState


def book_refusal(quote: Quote | None, now: datetime, lim: WatchLimits,
                 feed_alive: bool) -> str | None:
    """Why `quote` is not a usable book, or None. Usable: both sides present and not crossed,
    spread within the window's ceiling, and fresh by provider time unless the feed is proven
    alive (then an old quote is an unchanged book, not a dead one, up to
    `alive_book_max_age_seconds`)."""
    if quote is None:
        return "no quote"
    if quote.bid <= 0 or quote.ask <= 0:
        return f"one-sided book (bid {quote.bid}, ask {quote.ask})"
    if quote.ask < quote.bid:
        return f"crossed book (bid {quote.bid}, ask {quote.ask})"
    spread = (quote.ask - quote.bid) / ((quote.ask + quote.bid) / 2)
    if spread > lim.max_spread_ratio:
        return f"spread {spread:.4f} > {lim.max_spread_ratio}"
    age = Decimal(str((now - quote.provider_time).total_seconds()))
    if -age > lim.max_clock_skew_seconds:
        return f"provider time {-age} s ahead of our clock > {lim.max_clock_skew_seconds} s"
    if age > lim.max_quote_age_seconds and not feed_alive:
        return f"quote {age} s old > {lim.max_quote_age_seconds} s and the feed is not alive"
    if age > lim.alive_book_max_age_seconds:
        return f"quote {age} s old > {lim.alive_book_max_age_seconds} s though the symbol trades"
    return None


def watch(stop_price: Decimal, quote: Quote | None, now: datetime, mono: float,
          state: WatchState, lim: WatchLimits, *, feed_alive: bool,
          last_trade: Decimal | None = None,
          last_trade_time: datetime | None = None,
          prints: Sequence[tuple[Decimal, datetime]] = (),
          newest_print: tuple[Decimal, datetime] | None = None) -> WatchResult:
    """One check of one extended trade's stop at monotonic time `mono` (wall time `now`).

    BREACH: `confirm_checks` usable books with the bid at or under the stop since the last
    usable book above it. BLIND: a watch gap, or no usable book above the stop for
    `blind_seconds` without a confirmed breach (a book that flaps between broken and under the
    stop ends here), or the first check after a start without a usable book above the stop.
    Otherwise HOLD. `last_trade` (at `last_trade_time`): the symbol's newest trade when it is
    what proves the feed alive. At or under the stop it counts toward the breach whatever the
    book (above the stop, or not usable: a book that stopped moving while the symbol trades
    lower), but once per trade time: one print seen on several checks is one count, so a
    single odd print cannot confirm a breach alone. A usable book at or under the stop counts
    on every check, as before. `prints` (a trade handed to the regular session, the ticks
    read): every print at or under the stop with a time not counted yet counts once, so prints
    at two different times under the stop are two counts even when one read brings both.
    `newest_print`: that symbol's newest known regular print; while it is at or under the stop
    the count is kept (only a newer print above the stop, with a usable book above it, resets
    it)."""
    gap = None if state.last_check is None else mono - state.last_check
    outage = state.after_outage
    state = replace(state, last_check=mono, after_outage=False)
    refusal = book_refusal(quote, now, lim, feed_alive)
    if refusal is None:
        assert quote is not None
        state = replace(state, last_usable=mono, last_usable_bid=quote.bid,
                        last_usable_time=quote.provider_time)
    if outage and (refusal is not None or quote is None or quote.bid <= stop_price):
        cause = refusal or f"bid {quote.bid if quote else None} <= stop {stop_price}"
        return WatchResult(Watch.BLIND, f"first check after a start: {cause}", state)
    if gap is not None and gap > lim.max_gap_seconds:
        return WatchResult(Watch.BLIND, f"watch gap {gap:.1f} s > {lim.max_gap_seconds} s",
                           state)
    handed = bool(prints) or newest_print is not None
    under_times = sorted({at for price, at in prints if price <= stop_price
                          and (state.last_counted_trade is None
                               or at > state.last_counted_trade)})
    trade_word = "newest trade"
    if handed:
        # The ticks path: the lowest new print counts, and the symbol is under the stop until
        # its newest known print is above it again (a read with nothing new, or a failed one,
        # is no evidence that it recovered and keeps the count).
        lowest = min(prints, key=lambda p: p[0]) if prints else newest_print
        assert lowest is not None
        last_trade, last_trade_time = lowest[0], (under_times[-1] if under_times else None)
        trade_word = (f"lowest of {len(prints)} new prints" if prints
                      else "newest print, nothing new since")
    trade_under = (last_trade is not None and last_trade <= stop_price) or (
        newest_print is not None and newest_print[0] <= stop_price)
    book_under = refusal is None and quote is not None and quote.bid <= stop_price
    if refusal is None and not book_under and not trade_under:
        assert quote is not None
        return WatchResult(Watch.HOLD, f"bid {quote.bid} > stop {stop_price}",
                           replace(state, last_safe=mono, breach_checks=0,
                                   last_counted_trade=None))
    new_trade = (trade_under and last_trade_time is not None
                 and last_trade_time != state.last_counted_trade)
    if book_under or new_trade:
        count = state.breach_checks + max(len(under_times) if prints else 1,
                                          1 if book_under else 0)
        state = replace(state, breach_checks=count)
        if new_trade:
            state = replace(state, last_counted_trade=last_trade_time)
        if book_under:
            assert quote is not None
            under = f"bid {quote.bid}"
        elif refusal is None:
            assert quote is not None
            under = f"bid {quote.bid}, {trade_word} {last_trade}"
        else:
            under = f"book not usable ({refusal}), {trade_word} {last_trade}"
        if count >= lim.confirm_checks:
            return WatchResult(Watch.BREACH, f"{under} <= stop {stop_price} on "
                               f"{count} checks", state)
        cause = f"{under} <= stop {stop_price}, {count} of {lim.confirm_checks} checks"
    elif trade_under:
        cause = f"{trade_word} {last_trade} <= stop {stop_price} already counted"
        if refusal is None:
            # A usable book above the stop and no new print under it: safe for the blind
            # clock (one print must not exit a healthy book as BLIND either).
            state = replace(state, last_safe=mono)
        else:
            cause = f"{refusal}; {cause}"
    else:
        cause = str(refusal)
    since = mono - (state.started if state.last_safe is None else state.last_safe)
    if since > lim.blind_seconds:
        return WatchResult(Watch.BLIND, f"no usable book above the stop for {since:.1f} s: "
                           f"{cause}", state)
    return WatchResult(Watch.HOLD, cause, state)


def trailed_stop(stop_price: Decimal, bid: Decimal, distance: Decimal) -> Decimal | None:
    """The trailed stop for a usable `bid`: the bid less the trade's risk `distance`, rounded
    down to a valid price increment, when that is above `stop_price`; else None (a stop never
    moves down, and a distance that is not positive trails nothing)."""
    if distance <= 0:
        return None
    raised = round_to_tick(bid - distance)
    return raised if stop_price < raised < bid else None
