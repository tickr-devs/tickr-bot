"""The numbers of `config/simulation.toml`. Missing or unknown keys, wrong types and values out of
range are refused (`settings_invalid`)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, fields
from datetime import date, datetime
from pathlib import Path
from typing import Any

from tickr.simulation.errors import SimulationRefused

MINUTES_PER_HOUR = 60
HOURS_PER_DAY = 24
# The times of [days], in the order they come in a day.
TIMES = ("first_minute", "regular_open", "early_close", "regular_close", "end_minute")


@dataclass(frozen=True)
class DaySettings:
    """Each field is the key of the same name in [days]; its comment there says what it is."""

    first_day: date
    early_closes: frozenset[date]
    first_minute: int
    """Minutes since midnight, New York."""
    end_minute: int
    regular_open: int
    regular_close: int
    early_close: int
    min_high_percent: float
    losers_kept: int
    min_price_usd: float
    min_volume_usd: float


@dataclass(frozen=True)
class RunSettings:
    """Each field is the key of the same name in [runs]; its comment there says what it is."""

    results_mb: int
    saved_sets: int
    title_characters: int
    about_characters: int


@dataclass(frozen=True)
class Settings:
    days: DaySettings
    runs: RunSettings


def _bad(key: str, why: str) -> SimulationRefused:
    return SimulationRefused("settings_invalid", f"[days] {key} {why}")


def _day(key: str, raw: Any) -> date:
    if isinstance(raw, datetime) or not isinstance(raw, date):
        raise _bad(key, "must be a date")
    return raw


def minute_of(key: str, raw: Any) -> int:
    """Minutes since midnight of "HH:MM"; 24:00 is not a minute of the day."""
    parts = raw.split(":") if isinstance(raw, str) else []
    if [len(p) for p in parts] != [2, 2] or not all(p.isascii() and p.isdigit() for p in parts):
        raise _bad(key, 'must be "HH:MM"')
    hour, minute = int(parts[0]), int(parts[1])
    if hour >= HOURS_PER_DAY or minute >= MINUTES_PER_HOUR:
        raise _bad(key, "is not a time of day")
    return hour * MINUTES_PER_HOUR + minute


def _positive(key: str, raw: Any) -> float:
    if isinstance(raw, bool) or not isinstance(raw, int | float) or not 0 < raw < float("inf"):
        raise _bad(key, "must be a number above zero")
    return float(raw)


def _table(data: dict[str, Any], name: str, kind: type) -> dict[str, Any]:
    table, known = data.get(name), {f.name for f in fields(kind)}
    if not isinstance(table, dict) or set(table) != known:
        raise SimulationRefused("settings_invalid",
                                f"[{name}] must hold exactly {sorted(known)}")
    return table


def _days(table: dict[str, Any]) -> DaySettings:
    closes = table["early_closes"]
    if not isinstance(closes, list):
        raise _bad("early_closes", "must be a list of dates")
    kept = table["losers_kept"]
    if isinstance(kept, bool) or not isinstance(kept, int) or kept < 0:
        raise _bad("losers_kept", "must be a count")
    times = {k: minute_of(k, table[k]) for k in TIMES}
    if sorted(set(times.values())) != list(times.values()):
        raise _bad("times", f"must come in the order {TIMES}")
    return DaySettings(
        first_day=_day("first_day", table["first_day"]),
        early_closes=frozenset(_day("early_closes", d) for d in closes),
        losers_kept=kept,
        **times,
        **{k: _positive(k, table[k])
           for k in ("min_high_percent", "min_price_usd", "min_volume_usd")},
    )


def _runs(table: dict[str, Any]) -> RunSettings:
    if not all(type(v) is int and v > 0 for v in table.values()):
        raise SimulationRefused("settings_invalid", "[runs] must hold whole numbers above zero")
    return RunSettings(**table)


def settings_from_mapping(data: dict[str, Any]) -> Settings:
    if set(data) != {"days", "runs"}:
        raise SimulationRefused("settings_invalid", "must hold exactly [days] and [runs]")
    return Settings(_days(_table(data, "days", DaySettings)),
                    _runs(_table(data, "runs", RunSettings)))


def load_settings(path: Path) -> Settings:
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise SimulationRefused("settings_invalid",
                                f"{path.name}: {type(exc).__name__}") from exc
    return settings_from_mapping(data)
