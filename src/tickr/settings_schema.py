"""Settings schema (backlog S1, design rule W10): one record per owner setting, plus cross-field
rules.

Read by the settings API (api/settingsview.py, api/settingsapply.py), by the owner's settings over
bot.toml (tickr.overrides), by the settings version and by the running bot's live protection.
`config.load` and each strategy's `parse_settings` stay the checks that refuse a bad file.

Words, kinds, units, apply timing and rules live here. A record's `minimum` is structural (0 or
1, the bound `config.load` or the strategy's `parse_settings` already enforces). The numbers that
are product choices, each setting's `step` and any `maximum`, live in config/settings_schema.toml
and `load` joins them to the records (rule 6).

The records: the [risk] owner settings and the [session] switches of config/bot.toml, and the
price-action-v3 parameters.
"""

from __future__ import annotations

import math
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any

PLATFORM = "platform"
"""Owner of the settings in config/bot.toml; any other owner is a strategy folder name."""


class Kind(StrEnum):
    INT = "int"
    DECIMAL = "decimal"
    BOOL = "bool"


class Unit(StrEnum):
    """A setting's unit. `UNIT_WORDS` lists the words its TOML comment must use for it."""

    USD = "usd"
    SECONDS = "seconds"
    MINUTES = "minutes"
    COUNT = "count"
    BARS = "bars"
    SESSIONS = "sessions"
    MULTIPLE = "multiple"
    RATIO = "ratio"
    ATR = "atr"
    SPREADS = "spreads"
    PERCENT = "percent"
    SWITCH = "switch"


UNIT_WORDS: Mapping[Unit, tuple[str, ...]] = {
    Unit.USD: ("usd",),
    Unit.SECONDS: ("second",),
    Unit.MINUTES: ("minute",),
    Unit.COUNT: ("count",),
    Unit.BARS: ("bar", "m1 close"),
    Unit.SESSIONS: ("session",),
    Unit.MULTIPLE: ("multiple",),
    Unit.RATIO: ("ratio", " / ", "divided by"),
    Unit.ATR: ("atr multiple", "true range"),
    Unit.SPREADS: ("spread",),
    Unit.PERCENT: ("percent",),
    Unit.SWITCH: ("true",),
}


class Applies(StrEnum):
    """When a change that does not loosen protection takes effect (backlog S5)."""

    AT_ONCE = "at_once"
    WHEN_FLAT = "when_flat"
    NEXT_SESSION = "next_session"


class Loosens(StrEnum):
    """Which direction of change loosens protection (that change needs Face ID, S5)."""

    RAISE = "raise"
    LOWER = "lower"
    NEVER = "never"
    RAISE_OR_OFF = "raise_or_off"
    """A limit where 0 = off: raising it loosens, and so does setting it to 0 (turning it
    off); setting it from 0 to a value turns it on."""


@dataclass(frozen=True)
class Setting:
    owner: str
    key: str
    """Dotted `table.key` inside the owner's file."""
    kind: Kind
    unit: Unit
    group: str
    en: str
    es: str
    applies: Applies
    loosens: Loosens
    minimum: Decimal | None = None
    minimum_inclusive: bool = True
    maximum: Decimal | None = None
    step: Decimal | None = None
    requires_retraining: bool = False

    @property
    def needs_face_id(self) -> bool:
        """True when some change of this setting loosens protection."""
        return self.loosens is not Loosens.NEVER


class Compare(StrEnum):
    BELOW = "<"
    AT_MOST = "<="


@dataclass(frozen=True)
class Rule:
    """`left` compare `right`, dotted keys of its file (`right` may be outside the schema)."""

    owner: str
    name: str
    left: str
    compare: Compare
    right: str
    en: str
    es: str


class Cause(StrEnum):
    UNKNOWN_KEY = "UNKNOWN_KEY"
    WRONG_TYPE = "WRONG_TYPE"
    BELOW_MINIMUM = "BELOW_MINIMUM"
    ABOVE_MAXIMUM = "ABOVE_MAXIMUM"
    OFF_STEP = "OFF_STEP"
    RULE_BROKEN = "RULE_BROKEN"
    VALUE_MISSING = "VALUE_MISSING"
    ENGINEERING_KEY = "ENGINEERING_KEY"
    CLOSED_KEY = "CLOSED_KEY"


class SettingClass(StrEnum):
    """Who may change a key of config/bot.toml (backlog S2)."""

    OWNER = "owner"  # from the apps; has a record in RECORDS
    ENGINEERING = "engineering"  # file only
    CLOSED = "closed"  # the run environment, trading authorization, secrets: never from an app


@dataclass(frozen=True)
class Refusal:
    key: str
    cause: Cause
    detail: str


class SchemaError(ValueError):
    """config/settings_schema.toml does not match the records."""


@dataclass(frozen=True)
class ChangeEffect:
    applies: Applies
    needs_face_id: bool


D = Decimal
PA3 = "price-action-v3"
_P = PLATFORM
_PROTECT = Applies.AT_ONCE  # tightening protection applies at once; loosening, next session (S5)
_FLAT = Applies.WHEN_FLAT  # strategy parameters apply when flat, by a safe restart (S5)
_NEXT = Applies.NEXT_SESSION  # waits for the first start on a later date in both directions
_UP = Loosens.RAISE
_DOWN = Loosens.LOWER
_NO = Loosens.NEVER

RECORDS: tuple[Setting, ...] = (
    # Platform [risk], config/bot.toml.
    Setting(_P, "risk.planned_loss_usd", Kind.DECIMAL, Unit.USD, "risk.position",
            "Planned loss of one trade at its stop; every position is sized from it.",
            "Pérdida prevista de una operación en su stop; con ella se dimensiona cada posición.",
            _PROTECT, _UP, minimum=D(0), minimum_inclusive=False),
    Setting(_P, "risk.position_notional_cap_usd", Kind.DECIMAL, Unit.USD, "risk.position",
            "Largest value of one position when it is opened.",
            "Valor máximo de una posición al abrirla.",
            _PROTECT, _UP, minimum=D(0), minimum_inclusive=False),
    Setting(_P, "risk.max_daily_loss_usd", Kind.DECIMAL, Unit.USD, "risk.daily_loss",
            "Daily loss ceiling: today's net realized loss plus open reservations plus the new "
            "trade's planned loss.",
            "Límite de pérdida diaria: pérdida neta realizada hoy más reservas abiertas más la "
            "pérdida prevista de la nueva operación.",
            _PROTECT, _UP, minimum=D(0), minimum_inclusive=False),
    Setting(_P, "risk.min_daily_room_usd", Kind.DECIMAL, Unit.USD, "risk.daily_loss",
            "Smallest daily-loss room a new trade is sized into; below it entries stop.",
            "Margen mínimo de pérdida diaria en el que se dimensiona una nueva operación; por "
            "debajo se detienen las entradas.",
            _PROTECT, _DOWN, minimum=D(0)),
    Setting(_P, "risk.planned_loss_percent", Kind.DECIMAL, Unit.PERCENT, "risk.position",
            "Planned loss of one trade as a percent of the account; the smaller of this and the "
            "dollar limit counts; 0 = off.",
            "Pérdida prevista de una operación como porcentaje de la cuenta; cuenta el menor entre "
            "este y el límite en dólares; 0 = desactivado.",
            _PROTECT, Loosens.RAISE_OR_OFF, minimum=D(0)),
    Setting(_P, "risk.position_notional_cap_percent", Kind.DECIMAL, Unit.PERCENT, "risk.position",
            "Largest value of one position as a percent of the account; the smaller of this and "
            "the dollar limit counts; 0 = off.",
            "Valor máximo de una posición como porcentaje de la cuenta; cuenta el menor entre "
            "este y el límite en dólares; 0 = desactivado.",
            _PROTECT, Loosens.RAISE_OR_OFF, minimum=D(0)),
    Setting(_P, "risk.max_daily_loss_percent", Kind.DECIMAL, Unit.PERCENT, "risk.daily_loss",
            "Daily loss ceiling as a percent of the account; the smaller of this and the dollar "
            "limit counts; 0 = off.",
            "Límite de pérdida diaria como porcentaje de la cuenta; cuenta el menor entre este y "
            "el límite en dólares; 0 = desactivado.",
            _PROTECT, Loosens.RAISE_OR_OFF, minimum=D(0)),
    Setting(_P, "risk.max_weekly_loss_usd", Kind.DECIMAL, Unit.USD, "risk.loss_locks",
            "Weekly loss ceiling: this week's net realized loss plus open reservations plus the "
            "new trade's planned loss; 0 = off.",
            "Límite de pérdida semanal: pérdida neta realizada esta semana más reservas abiertas "
            "más la pérdida prevista de la nueva operación; 0 = desactivado.",
            _PROTECT, Loosens.RAISE_OR_OFF, minimum=D(0)),
    Setting(_P, "risk.stop_out_streak_limit", Kind.INT, Unit.COUNT, "risk.loss_locks",
            "Stop-outs in a row today after which no new entry is taken until tomorrow; 0 = off.",
            "Stops ejecutados seguidos hoy tras los que no se abre ninguna entrada hasta mañana; "
            "0 = desactivado.",
            _PROTECT, Loosens.RAISE_OR_OFF, minimum=D(0)),
    Setting(_P, "risk.buying_power_max_age_seconds", Kind.DECIMAL, Unit.SECONDS, "risk.account",
            "Oldest broker read of the day buying power an entry may rely on.",
            "Lectura más antigua del poder de compra del día en la que puede basarse una entrada.",
            _PROTECT, _UP, minimum=D(0), minimum_inclusive=False),
    Setting(_P, "risk.max_open_positions", Kind.INT, Unit.COUNT, "risk.positions",
            "Position slots: most open trades at once.",
            "Plazas de posición: máximo de operaciones abiertas a la vez.",
            _PROTECT, _UP, minimum=D(1)),
    Setting(_P, "risk.max_working_entries", Kind.INT, Unit.COUNT, "risk.positions",
            "Most entry orders working at once.",
            "Máximo de órdenes de entrada activas a la vez.",
            _PROTECT, _UP, minimum=D(1)),
    Setting(_P, "risk.max_quote_age_seconds", Kind.DECIMAL, Unit.SECONDS, "risk.data",
            "Oldest quote any decision may use, from the provider's time.",
            "Cotización más antigua que puede usar una decisión, según la hora del proveedor.",
            _PROTECT, _UP, minimum=D(0), minimum_inclusive=False),
    Setting(_P, "risk.max_clock_skew_seconds", Kind.DECIMAL, Unit.SECONDS, "risk.data",
            "How far the provider's clock may run ahead of ours before a quote is refused.",
            "Cuánto puede adelantarse el reloj del proveedor al nuestro antes de rechazar una "
            "cotización.",
            _PROTECT, _UP, minimum=D(0)),
    Setting(_P, "risk.symbol_cooldown_after_loss_enabled", Kind.BOOL, Unit.SWITCH, "risk.cooldown",
            "Pause new entries in a symbol after a losing trade in it today.",
            "Pausar nuevas entradas en un símbolo tras una operación perdedora en él hoy.",
            _PROTECT, _DOWN),
    Setting(_P, "risk.symbol_cooldown_minutes_after_loss", Kind.INT, Unit.MINUTES, "risk.cooldown",
            "Length of that pause, from the losing trade's close.",
            "Duración de esa pausa, desde el cierre de la operación perdedora.",
            _PROTECT, _DOWN, minimum=D(1)),
    Setting(_P, "risk.max_entry_rest_bars", Kind.INT, Unit.BARS, "risk.entries",
            "Longest a resting limit entry may work, in completed one-minute bars.",
            "Tiempo máximo que puede estar activa una entrada límite en espera, en barras de un "
            "minuto completas.",
            _PROTECT, _UP, minimum=D(1)),
    Setting(_P, "risk.entry_snapshot_interval_seconds", Kind.DECIMAL, Unit.SECONDS, "risk.entries",
            "Time between snapshot reads of a working entry's symbol while its stream quote is "
            "too old.",
            "Tiempo entre lecturas de instantánea del símbolo de una entrada activa mientras su "
            "cotización en streaming es demasiado antigua.",
            _FLAT, _NO, minimum=D(0), minimum_inclusive=False),
    # Platform [session], config/bot.toml. The hours of a running day never change: turning a
    # window off could leave its trades without their flatten.
    Setting(_P, "session.premarket_enabled", Kind.BOOL, Unit.SWITCH, "session.windows",
            "Trade in the pre-market, before the regular session opens.",
            "Operar en el premercado, antes de la apertura de la sesión regular.",
            _NEXT, _UP),
    Setting(_P, "session.postmarket_enabled", Kind.BOOL, Unit.SWITCH, "session.windows",
            "Trade after the regular session closes.",
            "Operar tras el cierre de la sesión regular.",
            _NEXT, _UP),
    # Strategy price-action-v3, strategies/price-action-v3/strategy.toml.
    Setting(PA3, "indicators.fast_ema_period", Kind.INT, Unit.BARS, "strategy.indicators",
            "Fast exponential moving average length.",
            "Longitud de la media móvil exponencial rápida.",
            _FLAT, _NO, minimum=D(1)),
    Setting(PA3, "indicators.slow_ema_period", Kind.INT, Unit.BARS, "strategy.indicators",
            "Slow exponential moving average length.",
            "Longitud de la media móvil exponencial lenta.",
            _FLAT, _NO, minimum=D(1)),
    Setting(PA3, "indicators.atr_period", Kind.INT, Unit.BARS, "strategy.indicators",
            "Average true range length.",
            "Longitud del rango verdadero medio (ATR).",
            _FLAT, _NO, minimum=D(1)),
    Setting(PA3, "indicators.relative_volume_sessions", Kind.INT, Unit.SESSIONS,
            "strategy.indicators",
            "Prior sessions averaged for relative volume.",
            "Sesiones anteriores promediadas para el volumen relativo.",
            _FLAT, _NO, minimum=D(1)),
    Setting(PA3, "indicators.minimum_relative_volume", Kind.DECIMAL, Unit.RATIO,
            "strategy.indicators",
            "Least relative cumulative volume for an entry.",
            "Volumen acumulado relativo mínimo para una entrada.",
            _FLAT, _NO, minimum=D(0), minimum_inclusive=False),
    Setting(PA3, "indicators.refuse_when_relative_volume_unavailable", Kind.BOOL, Unit.SWITCH,
            "strategy.indicators",
            "Refuse a symbol whose prior-session volume history is missing.",
            "Rechazar un símbolo sin historial de volumen de sesiones anteriores.",
            _FLAT, _NO),
    Setting(PA3, "indicators.warmup_period_multiple", Kind.INT, Unit.MULTIPLE,
            "strategy.indicators",
            "Indicator warm-up, as a multiple of each indicator's length.",
            "Calentamiento de los indicadores, como múltiplo de la longitud de cada uno.",
            _FLAT, _NO, minimum=D(1)),
    Setting(PA3, "breakout.lookback_bars", Kind.INT, Unit.BARS, "strategy.breakout",
            "Prior bars whose highest high must be broken.",
            "Barras anteriores cuyo máximo más alto debe romperse.",
            _FLAT, _NO, minimum=D(1)),
    Setting(PA3, "continuation.impulse_bars", Kind.INT, Unit.BARS, "strategy.continuation",
            "Impulse bars before the base.",
            "Barras de impulso antes de la base.",
            _FLAT, _NO, minimum=D(1)),
    Setting(PA3, "continuation.base_bars", Kind.INT, Unit.BARS, "strategy.continuation",
            "Base bars after the impulse.",
            "Barras de base después del impulso.",
            _FLAT, _NO, minimum=D(1)),
    Setting(PA3, "continuation.minimum_impulse_atr", Kind.DECIMAL, Unit.ATR,
            "strategy.continuation",
            "Least impulse size.",
            "Tamaño mínimo del impulso.",
            _FLAT, _NO, minimum=D(0), minimum_inclusive=False),
    Setting(PA3, "continuation.maximum_base_range_atr", Kind.DECIMAL, Unit.ATR,
            "strategy.continuation",
            "Widest base range.",
            "Rango máximo de la base.",
            _FLAT, _NO, minimum=D(0), minimum_inclusive=False),
    Setting(PA3, "continuation.maximum_pre_breakout_distance_atr", Kind.DECIMAL, Unit.ATR,
            "strategy.continuation",
            "Furthest the last close may sit below the trigger to arm a setup.",
            "Distancia máxima del último cierre por debajo del disparador para armar una "
            "configuración.",
            _FLAT, _NO, minimum=D(0)),
    Setting(PA3, "entry.entry_extension_max_atr", Kind.DECIMAL, Unit.ATR, "strategy.entry",
            "Price window above the trigger; beyond it the entry is missed, never chased.",
            "Ventana de precio sobre el disparador; más allá la entrada se pierde, nunca se "
            "persigue.",
            _FLAT, _NO, minimum=D(0), minimum_inclusive=False),
    Setting(PA3, "entry.max_round_trip_atr_ratio", Kind.DECIMAL, Unit.RATIO, "strategy.entry",
            "Highest round-trip spread cost relative to the average true range.",
            "Coste máximo de ida y vuelta del diferencial respecto al rango verdadero medio.",
            _FLAT, _NO, minimum=D(0), minimum_inclusive=False),
    Setting(PA3, "entry.max_round_trip_risk_ratio", Kind.DECIMAL, Unit.RATIO, "strategy.entry",
            "Highest round-trip spread cost relative to the risk per share.",
            "Coste máximo de ida y vuelta del diferencial respecto al riesgo por acción.",
            _FLAT, _NO, minimum=D(0), minimum_inclusive=False),
    Setting(PA3, "entry.minimum_stop_spreads", Kind.DECIMAL, Unit.SPREADS, "strategy.entry",
            "Least stop distance in spreads.",
            "Distancia mínima del stop en diferenciales.",
            _FLAT, _NO, minimum=D(0)),
    Setting(PA3, "entry.minimum_stop_percent", Kind.DECIMAL, Unit.PERCENT, "strategy.entry",
            "Least stop distance in percent of price.",
            "Distancia mínima del stop en porcentaje del precio.",
            _FLAT, _NO, minimum=D(0)),
    Setting(PA3, "entry.slippage_reserve_atr", Kind.DECIMAL, Unit.ATR, "strategy.entry",
            "Slippage reserve per side added to the risk per share for sizing.",
            "Reserva de deslizamiento por lado añadida al riesgo por acción al dimensionar.",
            _FLAT, _NO, minimum=D(0)),
    Setting(PA3, "liquidity.max_spread_ratio", Kind.DECIMAL, Unit.RATIO, "strategy.liquidity",
            "Widest spread relative to the mid price.",
            "Diferencial máximo respecto al precio medio.",
            _FLAT, _NO, minimum=D(0), minimum_inclusive=False),
    Setting(PA3, "liquidity.min_dollar_volume_usd", Kind.DECIMAL, Unit.USD, "strategy.liquidity",
            "Least dollar volume traded in the session so far.",
            "Volumen mínimo en dólares negociado en la sesión hasta ahora.",
            _FLAT, _NO, minimum=D(0), minimum_inclusive=False),
    Setting(PA3, "spike.lookback_bars", Kind.INT, Unit.BARS, "strategy.spike",
            "Bars the latest bar is compared with to detect a spike.",
            "Barras con las que se compara la última barra para detectar un pico.",
            _FLAT, _NO, minimum=D(1)),
    Setting(PA3, "spike.min_volume_ratio", Kind.DECIMAL, Unit.RATIO, "strategy.spike",
            "Least volume of the latest bar relative to the lookback bars.",
            "Volumen mínimo de la última barra respecto a las barras de referencia.",
            _FLAT, _NO, minimum=D(0), minimum_inclusive=False),
    Setting(PA3, "spike.min_move_atr", Kind.DECIMAL, Unit.ATR, "strategy.spike",
            "Least close-to-close move relative to the lookback bars' true range.",
            "Movimiento mínimo de cierre a cierre respecto al rango verdadero de las barras de "
            "referencia.",
            _FLAT, _NO, minimum=D(0), minimum_inclusive=False),
    Setting(PA3, "spike.min_dollar_volume_ratio", Kind.DECIMAL, Unit.RATIO, "strategy.spike",
            "Least dollar volume of the latest bar relative to the lookback bars.",
            "Volumen mínimo en dólares de la última barra respecto a las barras de referencia.",
            _FLAT, _NO, minimum=D(0), minimum_inclusive=False),
    Setting(PA3, "spike.min_bar_dollar_volume_usd", Kind.DECIMAL, Unit.USD, "strategy.spike",
            "Least dollar volume of the latest bar for it to count as a fast mover.",
            "Volumen mínimo en dólares de la última barra para contar como valor de movimiento "
            "rápido.",
            _FLAT, _NO, minimum=D(0), minimum_inclusive=False),
    Setting(PA3, "spike.signal_valid_bars", Kind.INT, Unit.BARS, "strategy.spike",
            "Bars a spike stays tradable, counting the spike bar.",
            "Barras durante las que un pico sigue siendo operable, contando la barra del pico.",
            _FLAT, _NO, minimum=D(1)),
)

RULES: tuple[Rule, ...] = (
    Rule(_P, "daily_room_below_ceiling", "risk.min_daily_room_usd", Compare.BELOW,
         "risk.max_daily_loss_usd",
         "The smallest daily room must be below the daily loss ceiling.",
         "El margen diario mínimo debe ser inferior al límite de pérdida diaria."),
    Rule(PA3, "fast_below_slow_ema", "indicators.fast_ema_period", Compare.BELOW,
         "indicators.slow_ema_period",
         "The fast average must be shorter than the slow one.",
         "La media rápida debe ser más corta que la lenta."),
)


_NUMBERS = frozenset({"step", "maximum"})
CLASSES = "classes"
"""Top-level table of config/settings_schema.toml that holds the class lists, not an owner."""


@dataclass(frozen=True)
class Classes:
    tables: Mapping[str, SettingClass]
    """Class of each table of config/bot.toml (a dotted table name is one table)."""
    keys: Mapping[str, SettingClass]
    """Explicit class of single keys; wins over the table's class."""


def _decimal(where: str, value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise SchemaError(f"{where}: expected a finite number, got {value!r}")
    number = D(str(value))
    if number <= 0:
        raise SchemaError(f"{where}: must be above 0")
    return number


def load(path: Path | str) -> tuple[Setting, ...]:
    """The records with their `step` and `maximum` from config/settings_schema.toml.

    Refuses a numeric setting without an entry or without a step, an entry for an on/off setting
    or for no record, and an unknown field."""
    tables = tomllib.loads(Path(path).read_text("utf-8"))
    entries: dict[tuple[str, str], Any] = {
        (owner, key): entry for owner, table in tables.items() if owner != CLASSES
        for key, entry in table.items()}
    settings: list[Setting] = []
    for record in RECORDS:
        where = f'[{record.owner}."{record.key}"]'
        entry = entries.pop((record.owner, record.key), None)
        if record.kind is Kind.BOOL:
            if entry is not None:
                raise SchemaError(f"{where}: an on/off setting has no step or maximum")
            settings.append(record)
            continue
        if not isinstance(entry, Mapping) or "step" not in entry:
            raise SchemaError(f"{where}: missing, or without a step")
        if unknown := sorted(set(entry) - _NUMBERS):
            raise SchemaError(f"{where}: unknown fields {unknown}")
        maximum = entry.get("maximum")
        settings.append(replace(
            record, step=_decimal(f"{where} step", entry["step"]),
            maximum=None if maximum is None else _decimal(f"{where} maximum", maximum)))
    if entries:
        raise SchemaError(f"entries for no record: {sorted(entries)}")
    return tuple(settings)


def _names(table: Mapping[str, Any], field: str) -> tuple[str, ...]:
    names = table.get(field)
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise SchemaError(f"[classes] {field}: expected a list of names")
    return tuple(names)


def load_classes(path: Path | str) -> Classes:
    """The class lists of config/settings_schema.toml. Refuses a missing or unknown list, a name
    that is not a dotted key, a table in both lists, and a platform record whose key path lies in
    a closed table or under a closed key (at any depth, see `classify`)."""
    table = tomllib.loads(Path(path).read_text("utf-8")).get(CLASSES)
    fields = {"engineering_tables", "closed_tables", "closed_keys"}
    if not isinstance(table, Mapping) or set(table) != fields:
        raise SchemaError(f"[classes] must hold exactly {sorted(fields)}")
    engineering = _names(table, "engineering_tables")
    closed = _names(table, "closed_tables")
    closed_keys = _names(table, "closed_keys")
    if bad := sorted(n for n in (*engineering, *closed, *closed_keys) if key_path(n) is None):
        raise SchemaError(f"[classes] names that are not dotted keys: {bad}")
    if both := sorted(set(engineering) & set(closed)):
        raise SchemaError(f"[classes] tables in both lists: {both}")
    classes = Classes(
        tables={**dict.fromkeys(engineering, SettingClass.ENGINEERING),
                **dict.fromkeys(closed, SettingClass.CLOSED)},
        keys=dict.fromkeys(closed_keys, SettingClass.CLOSED))
    for record in RECORDS:
        if record.owner != PLATFORM:
            continue
        if key_path(record.key) is None or _is_closed(classes, _paths(record.key)):
            raise SchemaError(f"record {record.key} sits in a closed table or key")
    return classes


_PART = re.compile(r"[ \t]*(?:([A-Za-z0-9_-]+)"  # bare part
                   r"""|"([^"\\\x00-\x1f\x7f]*)"|'([^'\x00-\x1f\x7f]*)')[ \t]*""")
"""One part of a TOML dotted key: bare, or quoted without escapes (an escape gives None)."""


def key_path(key: str) -> tuple[str, ...] | None:
    """The parts of a TOML dotted key (`a.b`, `a . "b"`, `'a'.b` all give ("a", "b")); None for
    anything else, including escapes, empty parts and line breaks, so a caller refuses it."""
    parts: list[str] = []
    at = 0
    while True:
        match = _PART.match(key, at)
        if match is None:
            return None
        parts.append(next(g for g in match.groups() if g is not None))
        at = match.end()
        if at == len(key):
            return tuple(parts)
        if key[at] != ".":
            return None
        at += 1


def _paths(key: str) -> tuple[tuple[str, ...], ...]:
    """Every reading of `key` as a path: as a TOML dotted key, and as `flatten` joins a file's
    keys (split on dots, which keeps a key like `route_limits./trading/x`). Empty parts give no
    reading."""
    raw = tuple(key.split("."))
    return tuple(p for p in (key_path(key), raw if all(raw) else None) if p)


def _within(path: tuple[str, ...], name: str, deeper: bool = False) -> bool:
    """Whether `path` is the key or table `name` or lies under it (only under it when `deeper`),
    compared without case."""
    prefix = key_path(name) or ()
    return (bool(prefix) and len(path) >= len(prefix) + deeper
            and tuple(p.casefold() for p in path[:len(prefix)]) == tuple(
                p.casefold() for p in prefix))


def _is_closed(classes: Classes, paths: tuple[tuple[str, ...], ...]) -> bool:
    closed = [n for n, c in (*classes.tables.items(), *classes.keys.items())
              if c is SettingClass.CLOSED]
    return any(_within(p, n) for p in paths for n in closed)


def classify(classes: Classes, owner: str, key: str) -> SettingClass | None:
    """The class of a dotted key of `owner`'s file, decided on its whole key path.

    A platform key that is, or lies at any depth under, a closed table or closed key in any
    reading of its path (TOML quotes and spaces, or `flatten`'s plain dots; any case) is CLOSED,
    even when a record names it: closed wins. Then a record (same spelling) is OWNER, and any
    other key takes the class of its longest listed table. None, which every caller refuses
    (UNKNOWN_KEY), for a key with no reading or a platform key in a table that no list names (a
    test requires every table of bot.toml to be listed, so only a key outside the file gets
    None): an unclassified key is never OWNER. A strategy file's keys without a record are
    ENGINEERING."""
    paths = _paths(key)
    if not paths:
        return None
    if owner != PLATFORM:
        has_record = any(r.owner == owner and r.key == key for r in RECORDS)
        return SettingClass.OWNER if has_record else SettingClass.ENGINEERING
    if _is_closed(classes, paths):
        return SettingClass.CLOSED
    if any(r.owner == PLATFORM and r.key == key for r in RECORDS):
        return SettingClass.OWNER
    owning = [t for t in classes.tables if any(_within(p, t, deeper=True) for p in paths)]
    return classes.tables[max(owning, key=len)] if owning else None


def settings_of(settings: tuple[Setting, ...], owner: str) -> dict[str, Setting]:
    return {s.key: s for s in settings if s.owner == owner}


def flatten(table: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    """A parsed TOML document as dotted keys (`risk.max_open_positions`)."""
    flat: dict[str, Any] = {}
    for name, value in table.items():
        key = f"{prefix}{name}"
        if isinstance(value, Mapping):
            flat.update(flatten(value, f"{key}."))
        else:
            flat[key] = value
    return flat


def _number(spec: Setting, value: Any) -> Decimal | bool | None:
    """The value as the setting's kind, or None when it is not of that kind."""
    if spec.kind is Kind.BOOL:
        return value if isinstance(value, bool) else None
    if isinstance(value, bool):
        return None
    if spec.kind is Kind.INT:
        return D(value) if isinstance(value, int) else None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int | float) and math.isfinite(value):
        return D(str(value))
    return None


def check_value(spec: Setting, value: Any) -> Refusal | None:
    """Why `value` is not one of the setting's kind within its bounds and step, or None."""
    number = _number(spec, value)
    if number is None:
        return Refusal(spec.key, Cause.WRONG_TYPE, f"expected {spec.kind.value}, got {value!r}")
    if isinstance(number, bool):
        return None
    if spec.minimum is not None and (number < spec.minimum or (
            number == spec.minimum and not spec.minimum_inclusive)):
        bound = ">=" if spec.minimum_inclusive else ">"
        return Refusal(spec.key, Cause.BELOW_MINIMUM, f"{number} must be {bound} {spec.minimum}")
    if spec.maximum is not None and number > spec.maximum:
        return Refusal(spec.key, Cause.ABOVE_MAXIMUM, f"{number} must be <= {spec.maximum}")
    if spec.step is not None and number % spec.step != 0:
        return Refusal(spec.key, Cause.OFF_STEP, f"{number} is not a multiple of {spec.step}")
    return None


def validate(settings: tuple[Setting, ...], owner: str, draft: Mapping[str, Any],
             current: Mapping[str, Any]) -> list[Refusal]:
    """Check a draft of one owner's settings (dotted key -> value) against `settings` (see `load`).

    `current` holds the owner's present values as dotted keys (see `flatten`); cross-field rules
    read the draft over it. Returns every refusal; an empty list means the draft passes.
    """
    specs = settings_of(settings, owner)
    refusals: list[Refusal] = []
    for key, value in draft.items():
        spec = specs.get(key)
        if spec is None:
            refusals.append(Refusal(key, Cause.UNKNOWN_KEY, f"not an owner setting of {owner}"))
            continue
        refusal = check_value(spec, value)
        if refusal is not None:
            refusals.append(refusal)
    refused = {r.key for r in refusals}
    merged = {**current, **draft}
    for rule in RULES:
        if rule.owner != owner or not {rule.left, rule.right} & set(draft):
            continue
        if {rule.left, rule.right} & refused:
            continue
        missing = [k for k in (rule.left, rule.right) if k not in merged]
        if missing:
            refusals.extend(Refusal(k, Cause.VALUE_MISSING, f"rule {rule.name} needs it")
                            for k in missing)
            continue
        left, right = D(str(merged[rule.left])), D(str(merged[rule.right]))
        holds = left < right if rule.compare is Compare.BELOW else left <= right
        if not holds:
            refusals.append(Refusal(rule.left, Cause.RULE_BROKEN,
                                    f"{rule.name}: {rule.left} {left} must be "
                                    f"{rule.compare.value} {rule.right} {right}"))
    return refusals


def change_effect(spec: Setting, old: Any, new: Any) -> ChangeEffect:
    """When a change from `old` to `new` applies and whether it needs Face ID (backlog S5):
    loosening protection waits for the next session and needs Face ID; anything else follows
    the record's `applies`."""
    raised = new > old
    lowered = new < old
    loosening = ((spec.loosens is Loosens.RAISE and raised)
                 or (spec.loosens is Loosens.LOWER and lowered)
                 or (spec.loosens is Loosens.RAISE_OR_OFF and old != 0
                     and (raised or new == 0)))
    if loosening:
        return ChangeEffect(Applies.NEXT_SESSION, needs_face_id=True)
    return ChangeEffect(spec.applies, needs_face_id=False)
