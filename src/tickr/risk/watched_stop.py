"""The bot-watched stop outside the regular session (design v2.1 section 3: the
broker's stop, otherwise the bot's): Webull takes no stop in the pre-market or the
post-market (F7), so the bot checks each extended trade's stop price itself on every pass.

`watch` is one check of one trade: pure, no I/O. It answers HOLD (nothing to do), BREACH
(request the exit) or BLIND (fence entries, alert, exit from the last usable bid). The caller
owns the state between checks. The book it supplies is the stream's current NBBO: it is served
only while the symbol's subscription is acknowledged and the stream is up and caught up
(`runtime.extended_watch`), and Massive sends a quote only when the NBBO changes, so an old
provider time is an unchanged book, not a dead one. A dropped or lagging stream serves no book.

A gap between two checks (a hung broker call, a slow pass) says nothing about the price, so it
is no verdict by itself: the first check after it judges the book and the prints it is given
like any other. The time nobody looked is not counted as time without a book when the check
before the gap was safe; when that check already had no usable book above the stop, it is
counted in full.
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
    """What the engine watches one symbol with, all from the L1 stream: its current book (None
    while its subscription is not live or the stream is down or behind), the prints of the
    trade's session that arrived since the last pass, each (price, time), and its newest such
    print (an exit's price when the book is not usable). A print that did not arrive is never
    evidence of anything."""

    quote: Quote | None
    prints: tuple[tuple[Decimal, datetime], ...] = ()
    newest_print: tuple[Decimal, datetime] | None = None
    stream_down: bool = False  # the stream itself is down: no book can arrive until it is back


@dataclass(frozen=True)
class WatchLimits:
    # None: no age limit, the book is the stream's current NBBO whatever its provider time.
    max_quote_age_seconds: Decimal | None
    max_clock_skew_seconds: Decimal
    max_spread_ratio: Decimal
    confirm_checks: int
    max_gap_seconds: Decimal
    blind_seconds: Decimal
    stream_down_blind_seconds: Decimal


def watch_limits(kind: WindowKind, config: Config) -> WatchLimits:
    """The watch limits of an extended window; the regular window has a broker stop. No quote
    age limit: the watched book is the stream's current NBBO (module text)."""
    session = config.session
    if kind is WindowKind.PRE:
        spread = session.premarket_max_spread_ratio
    elif kind is WindowKind.POST:
        spread = session.postmarket_max_spread_ratio
    else:
        raise ValueError(f"no bot-watched stop in the {kind} window: it has a broker stop")
    return WatchLimits(None, config.risk.max_clock_skew_seconds, spread,
                       session.extended_stop_confirm_checks,
                       session.extended_watch_max_gap_seconds, session.extended_blind_seconds,
                       session.extended_stream_down_blind_seconds)


def regular_trail_limits(config: Config) -> WatchLimits:
    """The book limits a regular-session stop trail (`Engine._trail_broker`) reads its bid
    with: `[risk]` quote age and clock skew and `[session] regular_trail_max_spread_ratio`. The
    watch fields it does not use keep the extended values."""
    session, risk = config.session, config.risk
    return WatchLimits(risk.max_quote_age_seconds, risk.max_clock_skew_seconds,
                       session.regular_trail_max_spread_ratio,
                       session.extended_stop_confirm_checks,
                       session.extended_watch_max_gap_seconds, session.extended_blind_seconds,
                       session.extended_stream_down_blind_seconds)


@dataclass(frozen=True)
class WatchState:
    """What one trade's watch remembers between checks. Times are monotonic seconds, except
    `last_usable_time`, the provider time of the last usable book. `last_safe` is the last
    check that saw a usable book with the bid above the stop (None: none yet, count from
    `started`); `breach_checks` counts usable books at or under the stop since then (a broken
    book in between neither counts nor clears them), and prints at or under the stop, each
    distinct print time once (`last_counted_trade`, the newest counted). `after_outage`: the
    first check after the process started with this trade open; nothing was watched meanwhile,
    so that check holds only on a usable book above the stop and is BLIND otherwise. `resumed`:
    the check that ended the last watch gap that began on a safe check; the blind clock runs
    from it when it is later than the last safe check."""

    started: float
    last_check: float | None = None
    last_safe: float | None = None
    last_usable: float | None = None
    last_usable_bid: Decimal | None = None
    last_usable_time: datetime | None = None
    breach_checks: int = 0
    last_counted_trade: datetime | None = None
    after_outage: bool = False
    resumed: float | None = None


@dataclass(frozen=True)
class WatchResult:
    verdict: Watch
    cause: str
    state: WatchState


def book_refusal(quote: Quote | None, now: datetime, lim: WatchLimits) -> str | None:
    """Why `quote` is not a usable book, or None. Usable: both sides present and not crossed,
    spread within the window's ceiling, provider time not ahead of our clock by more than the
    skew, and no older than `max_quote_age_seconds` when the limits set one."""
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
    if lim.max_quote_age_seconds is not None and age > lim.max_quote_age_seconds:
        return f"quote {age} s old > {lim.max_quote_age_seconds} s"
    return None


def watch(stop_price: Decimal, quote: Quote | None, now: datetime, mono: float,
          state: WatchState, lim: WatchLimits, *,
          prints: Sequence[tuple[Decimal, datetime]] = (),
          newest_print: tuple[Decimal, datetime] | None = None,
          stream_down: bool = False) -> WatchResult:
    """One check of one watched trade's stop at monotonic time `mono` (wall time `now`).

    BREACH: `confirm_checks` counts since the last usable book above the stop. A usable book
    with the bid at or under the stop counts once per check; `prints` (those that arrived since
    the last check) count once per distinct time at or under the stop not counted yet, whatever
    the book (above the stop, or not usable: a book that stopped moving while the symbol trades
    lower), so prints at two different times under the stop are two counts even when one pass
    brings both, and one print is never counted twice. BLIND: no usable book
    above the stop for `blind_seconds` without a confirmed breach (a book that flaps between
    broken and under the stop ends here), or the first check after a start without a usable
    book above the stop. Otherwise HOLD. `newest_print`: the symbol's newest known print; while
    it is at or under the stop the count is kept (only a newer print above the stop, with a
    usable book above it, resets it): a pass with nothing new is no evidence of recovery.
    `stream_down`: the stream itself is down, so the blind limit is `stream_down_blind_seconds`
    (time for one reconnect) instead of `blind_seconds`. After a gap of more than
    `max_gap_seconds` since a safe check the blind clock starts at this check: nobody looked
    meanwhile, so nothing says when the book was lost. When the check before the gap was not
    safe either, the gap counts in full, so slow passes never put off a real loss of quotes
    by more than the first of them."""
    gap = None if state.last_check is None else mono - state.last_check
    outage = state.after_outage
    if (gap is not None and gap > lim.max_gap_seconds
            and state.last_safe == state.last_check):
        state = replace(state, resumed=mono)
    state = replace(state, last_check=mono, after_outage=False)
    refusal = book_refusal(quote, now, lim)
    if refusal is None:
        assert quote is not None
        state = replace(state, last_usable=mono, last_usable_bid=quote.bid,
                        last_usable_time=quote.provider_time)
    if outage and (refusal is not None or quote is None or quote.bid <= stop_price):
        cause = refusal or f"bid {quote.bid if quote else None} <= stop {stop_price}"
        return WatchResult(Watch.BLIND, f"first check after a start: {cause}", state)
    under_times = sorted({at for price, at in prints if price <= stop_price
                          and (state.last_counted_trade is None
                               or at > state.last_counted_trade)})
    lowest = min(prints, key=lambda p: p[0]) if prints else newest_print
    trade_word = (f"lowest of {len(prints)} new prints" if prints
                  else "newest print, nothing new since")
    trade_under = (lowest is not None and lowest[0] <= stop_price) or (
        newest_print is not None and newest_print[0] <= stop_price)
    book_under = refusal is None and quote is not None and quote.bid <= stop_price
    if refusal is None and not book_under and not trade_under:
        assert quote is not None
        return WatchResult(Watch.HOLD, f"bid {quote.bid} > stop {stop_price}",
                           replace(state, last_safe=mono, breach_checks=0,
                                   last_counted_trade=None))
    last_trade = None if lowest is None else lowest[0]
    if book_under or under_times:
        count = state.breach_checks + max(len(under_times), 1 if book_under else 0)
        state = replace(state, breach_checks=count)
        if under_times:
            state = replace(state, last_counted_trade=under_times[-1])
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
    lost_from = state.started if state.last_safe is None else state.last_safe
    if state.resumed is not None:
        lost_from = max(lost_from, state.resumed)
    since = mono - lost_from
    if since > (lim.stream_down_blind_seconds if stream_down else lim.blind_seconds):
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
