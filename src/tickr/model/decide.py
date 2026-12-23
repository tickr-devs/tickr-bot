"""The model's entry and exit decisions from its scores of one closed minute.

Called by `runtime.model_evaluation` while `[model] enabled` is true. Like
a strategy (hard rule 8) it receives data and returns a `strategy.base.Decision` with its checks,
tagged `STRATEGY` and the version it is given (the bundles it scores with); it never sends an
order and never loosens platform risk: admission, the stop and the flatten stay the platform's.

The rules are the bundles' own (`tickr.model.rules`): what was evaluated is what decides.

- ENTRY. ENT = the product of the entry heads' probabilities. A symbol enters at its FIRST minute
  of the day with ENT >= the level; that minute is its crossing, and a later minute never enters
  it again, also when the crossing did not become a position (no quote, a stop that rounds to 0
  or above the ask: `stop_invalid`, too small a size, or the platform refused it). In a session
  the rules do not name no crossing is looked for (`session_not_traded`). The order
  is a limit at the ask of the decision (entry_low = entry_high = ask), its stop the rules'
  fraction below that ask rounded down to the valid increment (the price
  the platform sends and checks), the quantity from the platform's sizing limits
  (`SizingLimits`) and the day's loss room over the distance to that rounded stop.
- EXIT. A held symbol exits (the whole position) at the first minute with the exit head's
  probability >= the exit level, or, when the version has these rules, with the bid at its profit
  target or its longest hold over; those two need no score. A HOLD names the one that could not
  be checked (`quote_missing`, `held_minutes_unknown`). Its stop
  and the flatten stay the platform's: at the same instant they win over this exit, and the
  platform never sends a second sell while one is outstanding.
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

from tickr.model.rules import EntryRules, ExitRules
from tickr.risk.ticks import round_to_tick
from tickr.risk.timers import WindowKind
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

    def __init__(self, entry: EntryRules, exits: ExitRules, version: str) -> None:
        self.version = version
        self.entry = entry
        self.exits = exits
        self.crossed: dict[str, int] = {}  # symbol -> the minute of its crossing today

    def _decision(self, symbol: str, verdict: Verdict, checks: list[Check],
                  **levels: Decimal) -> Decision:
        return Decision(STRATEGY, self.version, symbol, verdict, tuple(checks), **levels)

    def decide(self, score: Score, quote: Quote | None, position: PositionView | None,
               sizing: SizingLimits | None, loss_room_usd: Decimal | None = None, *,
               session: WindowKind | None = None, held_minutes: int | None = None) -> Decision:
        """The decision of one symbol at the score's minute. `quote`: the platform's usable
        quote (None = none); `position`: the held position (None = flat); `loss_room_usd`: the
        room the daily loss ceiling leaves (None = no cap); `session`: the one the minute is in
        by the calendar (None = outside the trading day, where admission refuses);
        `held_minutes`: since the position's entry minute (None = not known)."""
        if position is not None:
            return self._held(score, quote, position, held_minutes)
        if score.refused is not None or not score.p:
            return self._decision(score.symbol, Verdict.IGNORE, [self._no_score(score)])
        if session is not None and session not in self.entry.sessions:
            return self._decision(score.symbol, Verdict.IGNORE, [
                Check("session", None, "traded", None, False, "session_not_traded")])
        return self._entry(score, quote, sizing, loss_room_usd)

    @staticmethod
    def _no_score(score: Score) -> Check:
        return Check("score", None, "present", None, False, score.refused or "no_score")

    @staticmethod
    def _usable(quote: Quote | None) -> bool:
        return quote is not None and Decimal(0) < quote.bid <= quote.ask

    def set_aside(self, symbol: str, verdict: Verdict, cause: str) -> Decision:
        """No decision by this version's rules: `verdict` with the cause (HOLD or IGNORE)."""
        return self._decision(symbol, verdict, [
            Check("model_version", None, "the same", None, False, cause)])

    def _held(self, score: Score, quote: Quote | None, position: PositionView,
              held_minutes: int | None) -> Decision:
        """The first exit that is due: the version's profit target, its longest hold, its head."""
        rules = []
        if self.exits.profit_target is not None:
            price = position.entry_price * (Decimal(1) + self.exits.profit_target)
            rules.append(
                Check("profit_target", quote.bid, ">=", price, quote.bid >= price)
                if quote is not None and self._usable(quote)
                else Check("profit_target", None, ">=", price, False, "quote_missing"))
        if self.exits.max_minutes is not None:
            longest = Decimal(self.exits.max_minutes)
            rules.append(
                Check("max_minutes", None, ">=", longest, False, "held_minutes_unknown")
                if held_minutes is None else
                Check("max_minutes", Decimal(held_minutes), ">=", longest,
                      held_minutes >= longest))
        scored = (self._no_score(score) if score.refused is not None or not score.p
                  else self._exit_head(score))
        due = next((c for c in (*rules, scored) if c.passed), None)
        if due is not None:  # the decisive check is the passing one, kept for the record
            return self._decision(score.symbol, Verdict.EXIT, [due])
        return self._decision(score.symbol, Verdict.HOLD,
                              [scored, *(c for c in rules if c.note)])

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
        """ENT of `score`, or None when it has no valid probability of an entry head. The product
        is a double's, as in the evaluation that set the level."""
        ent = 1.0
        for head in self.entry.heads:
            p = self._head(score, head)
            if isinstance(p, str):
                return None
            ent *= float(p)
        return Decimal(repr(ent))

    def _exit_head(self, score: Score) -> Check:
        head, level = self.exits.head, self.exits.level
        p = self._head(score, head)
        if isinstance(p, str):
            return Check(f"p_{head}", None, "valid", None, False, p)
        return Check(f"p_{head}", p, ">=", level, p >= level)

    def _entry(self, score: Score, quote: Quote | None, sizing: SizingLimits | None,
               loss_room_usd: Decimal | None) -> Decision:
        symbol = score.symbol
        ent = self.entry_score(score)
        if ent is None:
            cause = next(p for h in self.entry.heads
                         if isinstance(p := self._head(score, h), str))
            return self._decision(symbol, Verdict.IGNORE, [
                Check("ent", None, "valid", None, False, cause)])
        checks = []
        if symbol in self.crossed:
            checks.append(Check("first_crossing", Decimal(self.crossed[symbol]), "none before",
                                None, False, "crossed_earlier_today"))
            return self._decision(symbol, Verdict.IGNORE, checks)
        crossed = ent >= self.entry.level
        checks.append(Check("ent", ent, ">=", self.entry.level, crossed))
        if not crossed:
            return self._decision(symbol, Verdict.IGNORE, checks)
        self.crossed[symbol] = score.minute
        if quote is None or not self._usable(quote):
            checks.append(Check("quote", None, "usable", None, False, "quote_missing"))
            return self._decision(symbol, Verdict.IGNORE, checks)
        if sizing is None:
            checks.append(Check("sizing", None, "given", None, False, "sizing_missing"))
            return self._decision(symbol, Verdict.IGNORE, checks)
        ask = quote.ask
        # the stop the platform sends and sizes from: rounded down to the valid increment
        stop = round_to_tick(ask * (Decimal(1) - self.entry.stop_fraction))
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
