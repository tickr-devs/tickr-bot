"""The rules of a simulation: what they may be (`config/simulation-rules.toml`) and one checked set.

Rules arrive from the apps, from storage and from the AI as plain JSON objects
`{"entry": {...}, "exit": {...}, "money": {...}}`. `parse_rules` is the only way in: an unknown
name, a wrong type or a value outside its limits is refused (`rules_invalid`), never adjusted. A
rule that is off is absent (or null).
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields, replace
from decimal import Decimal
from math import isfinite
from pathlib import Path
from typing import Any

from tickr.simulation.errors import SimulationRefused
from tickr.simulation.settings import MINUTES_PER_HOUR, minute_of

GROUPS = ("entry", "exit", "money")
WHOLE_UNITS = frozenset({"minutes", "count"})
NUMBER_UNITS = frozenset({"usd", "percent", "times"}) | WHOLE_UNITS
NUMBERS = ("low", "high", "step", "start")
PLAIN = re.compile(r"[0-9]{1,12}(\.[0-9]{1,6})?")


@dataclass(frozen=True)
class EntryRules:
    """All that is not None must hold on one finished minute. Meanings: `[limits.entry]`."""

    rise_percent: float
    price_usd: float
    traded_usd: float
    from_time: int
    """Minutes since midnight, New York, like every time here."""
    to_time: int
    buys_per_stock: int
    new_high_minutes: int | None = None
    above_opening_range: bool | None = None
    above_vwap: bool | None = None
    trend_up: bool | None = None
    volume_times: float | None = None
    max_above_vwap_percent: float | None = None
    max_rsi: int | None = None
    macd_up: bool | None = None
    min_adx: int | None = None
    above_band: bool | None = None


@dataclass(frozen=True)
class ExitRules:
    """The first that comes true sells. Meanings: `[limits.exit]`."""

    flat_time: int
    stop_percent: float | None = None
    trail_percent: float | None = None
    target_percent: float | None = None
    below_vwap_minutes: int | None = None
    trend_down: bool | None = None
    after_minutes: int | None = None


@dataclass(frozen=True)
class MoneyRules:
    cash_usd: float
    position_usd: float
    positions: int
    slippage_percent: float
    volume_share_percent: float
    day_loss_usd: float | None = None


@dataclass(frozen=True)
class Rules:
    entry: EntryRules
    exit: ExitRules
    money: MoneyRules


TYPES = {"entry": EntryRules, "exit": ExitRules, "money": MoneyRules}


@dataclass(frozen=True)
class Limit:
    unit: str
    optional: bool
    low: float = 0
    """`low`, `high` and `start` of a time are minutes since midnight; a flag has none of them."""
    high: float = 0
    step: float = 0
    start: float = 0


@dataclass(frozen=True)
class LineSettings:
    """Each field is the key of the same name in [lines]; its comment there says what it is."""

    fast_minutes: int
    slow_minutes: int
    rsi_minutes: int
    macd_fast_minutes: int
    macd_slow_minutes: int
    macd_signal_minutes: int
    adx_minutes: int
    band_minutes: int
    band_deviations: int
    usual_minutes: int
    opening_minutes: int
    volume_minutes: int
    late_minutes: int


@dataclass(frozen=True)
class RuleSet:
    key: str
    title: str
    about: str
    rules: Rules


@dataclass(frozen=True)
class RuleBook:
    limits: Mapping[str, Mapping[str, Limit]]
    lines: LineSettings
    best_left_out: int
    """[results] best_left_out."""
    sets: tuple[RuleSet, ...] = field(default=())


def clock(minute: int) -> str:
    return "{:02d}:{:02d}".format(*divmod(minute, MINUTES_PER_HOUR))


def _invalid(name: str, why: str) -> SimulationRefused:
    return SimulationRefused("rules_invalid", f"{name} {why}")


def _number(name: str, raw: Any, whole: bool) -> float:
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise _invalid(name, "must be a number")
    try:
        value = float(raw)
    except OverflowError as exc:  # JSON holds whole numbers of any length
        raise _invalid(name, "must be a number") from exc
    if not isfinite(value):
        raise _invalid(name, "must be a number")
    if whole and not value.is_integer():
        raise _invalid(name, "must be a whole number")
    return int(raw) if whole else value


def _time(name: str, raw: Any) -> int:
    try:
        return minute_of(name, raw)
    except SimulationRefused as exc:
        raise _invalid(name, 'must be a time "HH:MM"') from exc


def _value(name: str, raw: Any, limit: Limit) -> Any:
    if limit.unit == "flag":
        if not isinstance(raw, bool):
            raise _invalid(name, "must be true or false")
        return raw or None
    value = _time(name, raw) if limit.unit == "time" else \
        _number(name, raw, limit.unit in WHOLE_UNITS)
    if not limit.low <= value <= limit.high:
        low, high = (clock(int(x)) if limit.unit == "time" else f"{x:g}"
                     for x in (limit.low, limit.high))
        raise _invalid(name, f"must be between {low} and {high}")
    return value


def parse_rules(raw: Any, book: RuleBook) -> Rules:
    if not isinstance(raw, Mapping) or set(raw) != set(GROUPS):
        raise _invalid("rules", f"must hold exactly {GROUPS}")
    groups = {}
    for group in GROUPS:
        given, limits = raw[group], book.limits[group]
        if not isinstance(given, Mapping) or not all(k in limits for k in given):
            raise _invalid(group, "holds an unknown rule")
        values = {k: _value(k, v, limits[k]) for k, v in given.items() if v is not None}
        missing = [k for k, limit in limits.items() if not limit.optional and k not in values]
        if missing:
            raise _invalid(missing[0], "is missing")
        groups[group] = TYPES[group](**values)
    rules = Rules(**groups)
    if not rules.entry.from_time <= rules.entry.to_time < rules.exit.flat_time:
        raise _invalid("from_time, to_time, flat_time", "must come in this order")
    return rules


def rules_as_mapping(rules: Rules, book: RuleBook) -> dict[str, dict[str, Any]]:
    """The JSON object `parse_rules` reads back to the same rules; rules that are off are absent."""
    return {group: {k: clock(v) if limit.unit == "time" else v
                    for k, limit in book.limits[group].items()
                    if (v := getattr(getattr(rules, group), k)) is not None}
            for group in GROUPS}


def plain(number: float) -> str:
    """Plain digits, without an exponent or zeros at the end."""
    return f"{Decimal(str(number)).normalize():f}"


def in_words(unit: str, value: Any) -> str:
    """A value as the API writes it: plain digits, "HH:MM", or "true" for a flag that is on."""
    if unit == "flag":
        return "true"
    return clock(int(value)) if unit == "time" else plain(value)


def parse_words(rules: Iterable[tuple[str, str, str]], book: RuleBook) -> Rules:
    """The rules of (group, rule, value in the form of `in_words`)."""
    raw: dict[str, dict[str, Any]] = {group: {} for group in GROUPS}
    for group, name, word in rules:
        limit = book.limits.get(group, {}).get(name)
        if limit is None or name in raw[group]:
            raise _invalid(group, "holds an unknown rule or one rule twice")
        value: Any = word
        if limit.unit == "flag":
            if word != "true":
                raise _invalid(name, 'must be "true" or left out')
            value = True
        elif limit.unit != "time":
            if not PLAIN.fullmatch(word):
                raise _invalid(name, "must be a number in plain digits")
            value = float(word)
        raw[group][name] = value
    return parse_rules(raw, book)


def _limit(name: str, raw: Any) -> Limit:
    bad = SimulationRefused("settings_invalid", f"[limits] {name}")
    if not isinstance(raw, dict) or not isinstance(raw.get("optional", False), bool):
        raise bad
    unit, optional = raw.get("unit"), raw.get("optional", False)
    if unit == "flag":
        if set(raw) != {"unit", "optional"} or not optional:
            raise bad
        return Limit("flag", True)
    if not isinstance(unit, str) or unit not in NUMBER_UNITS | {"time"} \
            or set(raw) - {"optional"} != {"unit", *NUMBERS}:
        raise bad
    try:
        low, high, start = (_time(name, raw[k]) if unit == "time"
                            else _number(name, raw[k], unit in WHOLE_UNITS)
                            for k in ("low", "high", "start"))
        step = _number(name, raw["step"], unit in WHOLE_UNITS | {"time"})
    except SimulationRefused as exc:
        raise bad from exc
    if not low <= start <= high or not step > 0:
        raise bad
    return Limit(unit, optional, low, high, step, start)


def _table(name: str, raw: Any, keys: Iterable[str] | None = None) -> dict[str, Any]:
    """`raw` if it is a table with exactly `keys` (None: any keys)."""
    if not isinstance(raw, dict) or keys is not None and set(raw) != set(keys):
        raise SimulationRefused("settings_invalid", f"[{name}] must be a table with its keys")
    return raw


def _counts(name: str, raw: Any, keys: Iterable[str]) -> dict[str, int]:
    table = _table(name, raw, keys)
    if not all(type(v) is int and v > 0 for v in table.values()):
        raise SimulationRefused("settings_invalid", f"[{name}] must hold whole numbers above 0")
    return table


def _set(key: str, raw: Any, money: dict[str, Any], book: RuleBook) -> RuleSet:
    name = f"sets.{key}"
    table = _table(name, raw, ("title", "about", "entry", "exit"))
    if not all(isinstance(table[k], str) and table[k].strip() for k in ("title", "about")):
        raise SimulationRefused("settings_invalid", f"[{name}] needs a title and an about")
    try:
        rules = parse_rules({"entry": table["entry"], "exit": table["exit"], "money": money}, book)
    except SimulationRefused as exc:
        raise SimulationRefused("settings_invalid", f"[{name}] {exc.detail}") from exc
    return RuleSet(key, table["title"], table["about"], rules)


def book_from_mapping(data: Any) -> RuleBook:
    data = _table("file", data, ("limits", "lines", "results", "sets"))
    given = _table("limits", data["limits"], GROUPS)
    limits = {g: {k: _limit(k, v) for k, v in _table(f"limits.{g}", given[g]).items()}
              for g in GROUPS}
    for group, kind in TYPES.items():
        # A rule is optional in the limits exactly when the engine knows it can be off.
        if {f.name: f.default is None for f in fields(kind)} != {
                k: limit.optional for k, limit in limits[group].items()}:
            raise SimulationRefused("settings_invalid", f"[limits.{group}] its rules")
    lines = _counts("lines", data["lines"], [f.name for f in fields(LineSettings)])
    results = _counts("results", data["results"], ["best_left_out"])
    book = RuleBook(limits, LineSettings(**lines), **results)
    money = {k: limit.start for k, limit in limits["money"].items()}
    sets = tuple(_set(k, v, money, book) for k, v in _table("sets", data["sets"]).items())
    if not sets:
        raise SimulationRefused("settings_invalid", "[sets] holds no set")
    return replace(book, sets=sets)


def load_book(path: Path) -> RuleBook:
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise SimulationRefused("settings_invalid",
                                f"{path.name}: {type(exc).__name__}") from exc
    return book_from_mapping(data)
