"""Percent-of-equity risk limits (backlog X2).

A percent limit of 0 is off. When on, the effective limit is the smaller of the USD limit and
percent / 100 x the broker-reported equity, so a percent can only tighten a limit, never loosen
it. Pure arithmetic; admission decides what to do when the equity is not known. `at_equity` gives
every other reader (sizing, the daily room, the status) the same amounts admission checks.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import ROUND_DOWN, Decimal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tickr.config import RiskConfig

PERCENT = Decimal(100)  # unit factor: percent to fraction
CENT = Decimal("0.01")  # the dollar's smallest unit


def usable(equity_usd: Decimal | None) -> bool:
    return equity_usd is not None and equity_usd.is_finite() and equity_usd > 0


def effective_limit(usd: Decimal, percent: Decimal, equity_usd: Decimal | None) -> Decimal:
    """`usd` when `percent` is 0 (off), else min(`usd`, percent / 100 x `equity_usd`
    rounded down to the cent).
    Raises ValueError for an on percent without a usable equity: the caller refuses first."""
    if percent == 0:
        return usd
    if not usable(equity_usd):
        raise ValueError(f"percent limit {percent} is on but equity is {equity_usd!r}")
    assert equity_usd is not None
    return min(usd, (percent / PERCENT * equity_usd).quantize(CENT, rounding=ROUND_DOWN))


def percent_on(risk: RiskConfig) -> bool:
    return bool(risk.planned_loss_percent or risk.position_notional_cap_percent
                or risk.max_daily_loss_percent)


def at_equity(risk: RiskConfig, equity_usd: Decimal | None) -> RiskConfig:
    """`risk` with each USD limit at the amount in force for this equity, so an entry is sized
    into its percent limits instead of being refused by them. Unchanged with every percent off,
    and with an unusable equity: admission then refuses every entry (EQUITY_UNKNOWN)."""
    if not percent_on(risk) or not usable(equity_usd):
        return risk
    return replace(
        risk,
        planned_loss_usd=effective_limit(risk.planned_loss_usd, risk.planned_loss_percent,
                                         equity_usd),
        position_notional_cap_usd=effective_limit(
            risk.position_notional_cap_usd, risk.position_notional_cap_percent, equity_usd),
        max_daily_loss_usd=effective_limit(risk.max_daily_loss_usd, risk.max_daily_loss_percent,
                                           equity_usd))
