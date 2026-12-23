"""The model's entry and exit decisions from its scores of one closed minute.

Prep only: the model stays off (`[model] enabled` is refused true) and no runner calls this. Like
a strategy (hard rule 8) it receives data and returns a `strategy.base.Decision` with its checks,
tagged `STRATEGY` and the version it is given (the bundles it scores with); it never sends an
order and never loosens platform risk: admission, the stop and the flatten stay the platform's.

The rules are the ones the training's evaluation reads (its fixed entry, exits on top of it);
they are not decided live rules, and the kept models answer the evaluation's objectives:

- ENTRY. ENT = the product of the entry heads' probabilities (`[model] entry_heads`, in the
  evaluation p_enthit x p_entup). A symbol enters at its FIRST minute of the day with
  ENT >= `[model] entry_level`; that minute is its crossing, and a later minute never enters it
  again, also when the crossing did not become a position (no quote, a stop that rounds to 0
  or above the ask: `stop_invalid`, too small a size, or the platform refused it). The order
  is a limit at the ask of the decision (entry_low = entry_high = ask), its stop
  `[model] entry_stop_fraction` below that ask rounded down to the valid increment (the price
  the platform sends and checks), the quantity from the platform's sizing limits
  (`SizingLimits`) and the day's loss room over the distance to that rounded stop.
- EXIT. A held symbol exits (the whole position) at the first minute with the exit head's
  probability (`[model] exit_head`, in the evaluation p_exdn) >= `[model] exit_level`. Its stop
  and the flatten stay the platform's: at the same instant they win over this exit, and the
  platform never sends a second sell while one is outstanding.
- A level that is not set yet (empty text: the evaluation has not fixed it) refuses with
  `level_unset`: no symbol enters, and a held one HOLDs under its stop with that reason.
- A head's probability that is not a finite number in 0..1 is no score for that head
  (`score_invalid`): IGNORE, or HOLD when held, and the crossing is not spent.
- A symbol without a score at the minute (the feature path refused its row, or the training's
  row rule gives it none, as in the minutes between sessions) is IGNORE, or HOLD when held, with
  the cause. A score is never filled or carried.

One `ModelDecider` serves one trading day (the crossings are the day's).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import ROUND_FLOOR, Decimal

from tickr.config import ModelConfig, model_level
from tickr.model.errors import ModelRefused
from tickr.risk.ticks import round_to_tick
from tickr.strategy.base import (
    MODEL_STRATEGY,
    Check,
    Decision,
    PositionView,
    SizingLimits,
    Verdict,
)
from tickr.types import Quote

STRATEGY = MODEL_STRATEGY  # the name the model's decisions carry (admission's active strategy)


def level(text: str, key: str) -> Decimal | None:
    """A `[model]` level or fraction (`config.model_level`, the parser `config.load` checks with):
    None when empty (not fixed yet), else the number; out of its range refused."""
    try:
        return model_level(text, key)
    except ValueError as exc:
        raise ModelRefused("level_invalid", str(exc)) from None


@dataclass(frozen=True)
class Score:
    """One symbol at one closed minute (from 04:00 New York): each head's probability, or the
    cause of no row (`refused`)."""

    symbol: str
    minute: int
    p: Mapping[str, float] = field(default_factory=dict)
    refused: str | None = None


class ModelDecider:
    """See the module docstring. `version`: the bundles the scores come from (entry and exit)."""

    def __init__(self, cfg: ModelConfig, version: str) -> None:
        if not cfg.entry_heads or "" in cfg.entry_heads or not cfg.exit_head:
            raise ModelRefused("heads_unset", "[model] entry_heads and exit_head")
        self.version = version
        self.entry_heads = tuple(cfg.entry_heads)
        self.exit_head = cfg.exit_head
        self.entry_level = level(cfg.entry_level, "entry_level")
        self.exit_level = level(cfg.exit_level, "exit_level")
        self.stop_fraction = level(cfg.entry_stop_fraction, "entry_stop_fraction")
        self.crossed: dict[str, int] = {}  # symbol -> the minute of its crossing today

    def _decision(self, symbol: str, verdict: Verdict, checks: list[Check],
                  **levels: Decimal) -> Decision:
        return Decision(STRATEGY, self.version, symbol, verdict, tuple(checks), **levels)

    def decide(self, score: Score, quote: Quote | None, position: PositionView | None,
               sizing: SizingLimits | None, loss_room_usd: Decimal | None = None) -> Decision:
        """The decision of one symbol at the score's minute. `quote`: the platform's usable
        quote (None = none); `position`: the held position (None = flat); `loss_room_usd`: the
        room the daily loss ceiling leaves (None = no cap)."""
        if score.refused is not None or not score.p:
            cause = score.refused or "no_score"
            checks = [Check("score", None, "present", None, False, cause)]
            return self._decision(score.symbol, Verdict.HOLD if position else Verdict.IGNORE,
                                  checks)
        if position is not None:
            return self._exit(score, position)
        return self._entry(score, quote, sizing, loss_room_usd)

    def _head(self, score: Score, head: str) -> Decimal | str:
        """The head's probability, or the cause of none: `head_missing`, or `score_invalid` for
        a value that is not a finite number in 0..1."""
        value = score.p.get(head)
        if value is None:
            return "head_missing"
        p = Decimal(repr(float(value)))
        if not p.is_finite() or not Decimal(0) <= p <= Decimal(1):
            return "score_invalid"
        return p

    def entry_score(self, score: Score) -> Decimal | None:
        """ENT of `score`, or None when it has no valid probability of an entry head."""
        ent = Decimal(1)
        for head in self.entry_heads:
            p = self._head(score, head)
            if isinstance(p, str):
                return None
            ent *= p
        return ent

    def _exit(self, score: Score, position: PositionView) -> Decision:
        p = self._head(score, self.exit_head)
        if isinstance(p, str):
            return self._decision(score.symbol, Verdict.HOLD, [
                Check(f"p_{self.exit_head}", None, "valid", None, False, p)])
        if self.exit_level is None:
            return self._decision(score.symbol, Verdict.HOLD, [
                Check(f"p_{self.exit_head}", p, ">=", None, False, "level_unset")])
        passed = p >= self.exit_level
        check = Check(f"p_{self.exit_head}", p, ">=", self.exit_level, passed)
        # EXIT when the check passes: the decisive check is the passing one, kept for the record
        return self._decision(score.symbol, Verdict.EXIT if passed else Verdict.HOLD, [check])

    def _entry(self, score: Score, quote: Quote | None, sizing: SizingLimits | None,
               loss_room_usd: Decimal | None) -> Decision:
        symbol = score.symbol
        ent = self.entry_score(score)
        if ent is None:
            cause = next(p for h in self.entry_heads
                         if isinstance(p := self._head(score, h), str))
            return self._decision(symbol, Verdict.IGNORE, [
                Check("ent", None, "valid", None, False, cause)])
        checks = []
        if symbol in self.crossed:
            checks.append(Check("first_crossing", Decimal(self.crossed[symbol]), "none before",
                                None, False, "crossed_earlier_today"))
            return self._decision(symbol, Verdict.IGNORE, checks)
        if self.entry_level is None:
            checks.append(Check("ent", ent, ">=", None, False, "level_unset"))
            return self._decision(symbol, Verdict.IGNORE, checks)
        crossed = ent >= self.entry_level
        checks.append(Check("ent", ent, ">=", self.entry_level, crossed))
        if not crossed:
            return self._decision(symbol, Verdict.IGNORE, checks)
        self.crossed[symbol] = score.minute
        if self.stop_fraction is None:
            checks.append(Check("stop_fraction", None, "set", None, False, "level_unset"))
            return self._decision(symbol, Verdict.IGNORE, checks)
        if quote is None or not Decimal(0) < quote.bid <= quote.ask:
            checks.append(Check("quote", None, "usable", None, False, "quote_missing"))
            return self._decision(symbol, Verdict.IGNORE, checks)
        if sizing is None:
            checks.append(Check("sizing", None, "given", None, False, "sizing_missing"))
            return self._decision(symbol, Verdict.IGNORE, checks)
        ask = quote.ask
        # the stop the platform sends and sizes from: rounded down to the valid increment
        stop = round_to_tick(ask * (Decimal(1) - self.stop_fraction))
        if not Decimal(0) < stop < ask:
            checks.append(Check("stop", stop, "in (0, ask)", ask, False, "stop_invalid"))
            return self._decision(symbol, Verdict.IGNORE, checks)
        loss = sizing.planned_loss_usd if loss_room_usd is None else min(
            sizing.planned_loss_usd, loss_room_usd)
        risk_qty = (loss / (ask - stop)).to_integral_value(ROUND_FLOOR)
        cap_qty = (sizing.notional_cap_usd / ask).to_integral_value(ROUND_FLOOR)
        quantity = min(risk_qty, cap_qty).quantize(Decimal(1))  # plain digits, never 5E+1
        sized = quantity >= 1
        checks.append(Check("quantity", quantity, ">=", Decimal(1), sized))
        if not sized:
            return self._decision(symbol, Verdict.IGNORE, checks)
        return self._decision(symbol, Verdict.ENTER, checks, entry_low=ask, entry_high=ask,
                              stop=stop, quantity=quantity)
