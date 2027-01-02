"""What the model is told and the tools it may call. The server runs the tools (assistant.py):
the model only names them, and every rule it writes passes the same limits as a person's."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from tickr.backtest.errors import BacktestRefused
from tickr.backtest.rules.book import RuleBook, Rules, clock, in_words, parse_words, plain
from tickr.backtest.rules.settings import AiSettings

OFF = "off"
MEANINGS = {
    "entry.rise_percent": "close this far above the close of the day before",
    "entry.price_usd": "close not below this price",
    "entry.traded_usd": "money traded in the stock since the first minute, at least",
    "entry.new_high_minutes": "close above the highest price of this many minutes before",
    "entry.above_opening_range": "close above the high of the first minutes after the open",
    "entry.above_vwap": "close above VWAP, the average price paid today",
    "entry.trend_up": "fast average of closes above the slow one",
    "entry.volume_times": "shares of the minute, at least this many times the usual minute",
    "entry.max_above_vwap_percent": "close not further above VWAP than this",
    "entry.max_rsi": "RSI not above this",
    "entry.macd_up": "MACD above its signal line",
    "entry.min_adx": "strength of the trend (ADX), at least, buyers stronger than sellers",
    "entry.above_band": "close above the upper Bollinger band",
    "entry.from_time": "first minute that may give a buy, New York",
    "entry.to_time": "last minute that may give a buy, New York",
    "entry.buys_per_stock": "buys of one stock in one day, at most",
    "exit.stop_percent": "sells this far below the buy price",
    "exit.trail_percent": "sells this far below the highest price since the buy",
    "exit.target_percent": "sells this far above the buy price",
    "exit.below_vwap_minutes": "sells after this many minutes in a row closed below VWAP",
    "exit.trend_down": "sells when the fast average falls below the slow one",
    "exit.after_minutes": "sells this long after the buy",
    "exit.flat_time": "everything is sold at this time, New York",
    "money.cash_usd": "money at the start of each day",
    "money.position_usd": "money for one position, at most",
    "money.positions": "positions at once, at most",
    "money.day_loss_usd": "no more buys once the day has lost this much",
    "money.slippage_percent": "every buy is this much dearer, every sale this much cheaper",
    "money.volume_share_percent": "one buy takes at most this share of the recent volume",
}
SYSTEM = """\
You are the assistant on the Backtest screen of Tickr, an app for day trading US stocks. A \
backtest replays past days on one-minute prices under a set of rules: what would have been bought \
and sold, and for how much. It never changes the trading bot.

Answer in the language of the question, short and plain, for a person who is not a programmer. \
Plain text only: no markdown, lists, tables or asterisks. Call a rule by what it does, never by \
its name in the tools. The rules only buy: never suggest selling short. Do not give advice about \
buying a stock now.

Every number you state comes from a tool or from the question's data. Your tools calculate on a \
part of the chosen period. The days after that part are kept from you, and the screen checks your \
proposal on them by itself and shows the result beside it. So never say that rules will earn, \
only what they made on the days you worked with. When nothing makes money, say so plainly and say \
what the losses come from.

When the person wants better rules, look at the trades if it helps, try variants, then call \
propose_rules once with the best one and explain in two to four sentences what changed and why. \
Prefer few changes and variants that still buy often. Of many variants the best one is partly \
luck: be wary of a result that rests on a few trades (net_usd_without_best) or on one part of the \
period (net_usd_by_third), and say so. When the person asks about the stock on the screen, \
call see_stock and explain it; do not try variants unless they ask for it.

A tool takes changes to the rules on the screen: the rule's name and its new value as text, or \
"off" for a rule that can be switched off. Rules you do not name stay as they are. All entry rules \
that are on must hold on the same finished minute; the first exit that comes true sells.

Rules, their meaning and the values they take:
"""
CHANGES = {
    "type": "array", "description": "Only what differs from the rules on the screen.",
    "items": {"type": "object", "properties": {
        "rule": {"type": "string", "enum": list(MEANINGS)},
        "value": {"type": "string", "description": 'Digits, "HH:MM", "true" or "off".'}},
        "required": ["rule", "value"], "additionalProperties": False}}


def _values(unit: str, low: float, high: float) -> str:
    if unit == "flag":
        return "true"
    if unit == "time":
        return f"{clock(int(low))} to {clock(int(high))}"
    return f"{plain(low)} to {plain(high)} {unit}"


def system(book: RuleBook) -> str:
    return SYSTEM + "\n".join(
        f"{name}: {meaning}; {_values(x.unit, x.low, x.high)}{' or off' if x.optional else ''}"
        for name, meaning in MEANINGS.items()
        for x in [book.limits[name.split('.')[0]][name.split('.')[1]]])


def _tool(name: str, description: str, **properties: Any) -> dict[str, Any]:
    return {"name": name, "description": description, "strict": True,
            "input_schema": {"type": "object", "properties": properties,
                             "required": list(properties), "additionalProperties": False}}


def tools(settings: AiSettings) -> list[dict[str, Any]]:
    return [
        _tool("try_rules", f"Calculates variants of the rules on your days, up to "
              f"{settings.variants_at_once} at once and {settings.variants_per_question} in one "
              f"question. Returns what each made.",
              variants={"type": "array", "items": {
                  "type": "object", "properties": {"label": {"type": "string"},
                                                   "changes": CHANGES},
                  "required": ["label", "changes"], "additionalProperties": False}}),
        _tool("see_trades", "The best and the worst trades on your days, with no changes of the "
              "rules on the screen or with these.", changes=CHANGES),
        _tool("see_stock", "The stock and day open on the person's screen: its trades under the "
              "rules on the screen, or why it was not bought, and each entry rule at that minute."),
        _tool("propose_rules", "Shows the person a card with these rules, to try and to save.",
              title={"type": "string", "description": "Short, in the language of the question."},
              about={"type": "string", "description": "One sentence: what they do differently."},
              changes=CHANGES)]


def changed(rules: Rules, changes: Any, book: RuleBook) -> Rules:
    """The rules with the changes of a tool call, checked like any other."""
    if not isinstance(changes, list) or not all(
            isinstance(c, Mapping) and set(c) == {"rule", "value"}
            and all(isinstance(v, str) for v in c.values()) for c in changes):
        raise BacktestRefused("rules_invalid", "changes must be a list of rule and value")
    words = {f"{g}.{n}": word for g, n, word in in_list(rules, book)}
    for c in changes:
        if c["rule"] not in MEANINGS:
            raise BacktestRefused("rules_invalid", "an unknown rule")
        if c["value"] == OFF:
            words.pop(c["rule"], None)
        else:
            words[c["rule"]] = c["value"]
    return parse_words(((*name.split("."), word) for name, word in words.items()), book)


def in_list(rules: Rules, book: RuleBook) -> Iterable[tuple[str, str, str]]:
    """(group, rule, value in words) of every rule that is on."""
    return [(group, name, in_words(limit.unit, value))
            for group, limits in book.limits.items() for name, limit in limits.items()
            if (value := getattr(getattr(rules, group), name)) is not None]
