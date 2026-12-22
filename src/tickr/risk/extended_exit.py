"""Prices and spacing of an extended-hours trade's exit (design v2.1 section 5).

Webull takes no stop and no MARKET order is sent outside the regular session, so such a trade
is closed by SELL LIMIT orders, session ALL. Each attempt is priced from a base
(`Engine._exit_base`: the current usable bid, a recent trade, a wide book's bid within
`[session] extended_exit_max_spread_ratio`, else the last usable bid seen) less an offset
that starts at
`[session] extended_exit_offset_percent`, grows by `extended_exit_offset_step_percent` per
attempt and never exceeds `extended_exit_max_offset_percent`. There is no floor: an exit that
does not fill follows the market down, attempt after attempt, until the trade is flat.

Pure: the engine records and sends (tickr.engine.core)."""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal

from tickr.config import SessionConfig
from tickr.risk.ticks import tick

HUNDRED = Decimal(100)  # percent to fraction


def offset_percent(attempt: int, session: SessionConfig) -> Decimal:
    """The offset of attempt number `attempt` (0 = the first), in percent."""
    grown = (session.extended_exit_offset_percent
             + session.extended_exit_offset_step_percent * attempt)
    return min(grown, session.extended_exit_max_offset_percent)


def exit_price(base: Decimal, attempt: int, session: SessionConfig) -> Decimal | None:
    """The limit of attempt `attempt` from `base`, down to the tick grid (a SELL limit rounds
    toward a fill); None when the base or the price is not above zero (refuse, never guess)."""
    if base <= 0:
        return None
    price = base * (1 - offset_percent(attempt, session) / HUNDRED)
    if price <= 0:
        return None
    rounded = price.quantize(tick(price), rounding=ROUND_DOWN)
    return rounded if rounded > 0 else None


def spacing_seconds(attempts: int, session: SessionConfig) -> Decimal:
    """How long attempt number `attempts` (0 = the first) works before it is re-priced: the
    slow spacing once `extended_exit_slow_after_attempts` attempts were made before it."""
    if attempts >= session.extended_exit_slow_after_attempts:
        return session.extended_exit_slow_seconds
    return session.extended_exit_reprice_seconds
