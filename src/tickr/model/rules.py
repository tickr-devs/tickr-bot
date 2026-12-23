"""The decision rules a model version carries: how its scores become entries and exits.

They are part of what was evaluated, so they live in the bundle's manifest (`decision`, see
`tickr.model.bundle`) and nowhere else: the settings version names them through the manifest's hash,
and another level or another exit rule is another version. The entry bundle says

    "decision": {"heads": ["enthit", "entup"], "level": "0.25", "stop_fraction": "0.1",
                 "sessions": ["regular"], "evaluation": "<the report and its md5>"}

- `heads`: the entry heads whose probabilities are multiplied (ENT);
- `level`: one level for the product ENT, not one per head; at or above it a symbol enters at its
  first crossing of the day, 0..1;
- `stop_fraction`: the share of the entry ask the entry stop sits below it, in (0, 1) exclusive;
- `sessions`: where the entry was evaluated, of `risk.timers.WindowKind`. In another session no
  crossing is looked for. The pre- and post-market also need the platform's permission
  (`[strategy] extended_hours_strategies`, admission check 5).

and the exit bundle

    "decision": {"head": "exdn", "level": "0.2", "profit_target": null, "max_minutes": null,
                 "entry": "l1-2026-12-01a", "evaluation": "<the report and its md5>"}

- `head`, `level`: a held symbol exits when this head's probability reaches the level, 0..1;
- `profit_target`: it also exits at a minute whose bid is this fraction above its entry price, above
  0; null: the version has no such rule;
- `max_minutes`: it also exits this many minutes after its entry minute, a whole number of at least
  1; null: the version has no such rule;
- `entry`: the entry bundle (`<name>-<version>`) these exits were evaluated with. Beside another one
  they refuse `bundles_not_a_pair`.

`evaluation`, in both, names where the numbers come from: text for a reader, never interpreted, but
never empty.

Numbers are written as text (their exact decimal form). A level that was evaluated as a double is
written with all its digits, the shortest text that reads back as that double (Python's `repr`): 1/6
is "0.16666666666666666". Probabilities are doubles too (ENT is the product of doubles) and are
compared in the same form, so the comparison gives what the doubles give. Every key must be there;
anything else refuses `decision_rules`, a manifest without the object `decision_missing`."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from tickr.model.bundle import DECISION_KEY, Bundle
from tickr.model.errors import ModelRefused
from tickr.risk.timers import WindowKind

ENTRY_KEYS = frozenset({"heads", "level", "stop_fraction", "sessions", "evaluation"})
EXIT_KEYS = frozenset({"head", "level", "profit_target", "max_minutes", "entry",
                       "evaluation"})
ZERO, ONE = Decimal(0), Decimal(1)


@dataclass(frozen=True)
class EntryRules:
    heads: tuple[str, ...]
    level: Decimal
    stop_fraction: Decimal
    sessions: frozenset[WindowKind]


@dataclass(frozen=True)
class ExitRules:
    head: str
    level: Decimal
    profit_target: Decimal | None = None
    max_minutes: int | None = None


def _refuse(bundle: Bundle, what: str) -> ModelRefused:
    return ModelRefused("decision_rules", f"{bundle.identity}: {what}")


def _given(bundle: Bundle, keys: frozenset[str]) -> dict[str, Any]:
    given = bundle.decision
    if given is None:
        raise ModelRefused("decision_missing", bundle.identity)
    if not isinstance(given, dict) or set(given) != keys:
        raise _refuse(bundle, f"{DECISION_KEY} needs exactly {', '.join(sorted(keys))}")
    if not isinstance(given["evaluation"], str) or not given["evaluation"].strip():
        raise _refuse(bundle, "evaluation names nothing")
    return given


def _number(bundle: Bundle, key: str, text: Any) -> Decimal:
    try:
        value = Decimal(text) if isinstance(text, str) else None
    except InvalidOperation:
        value = None
    if value is None or not value.is_finite():
        raise _refuse(bundle, f"{key} is not a number written as text")
    return value


def _level(bundle: Bundle, text: Any) -> Decimal:
    value = _number(bundle, "level", text)
    if not ZERO <= value <= ONE:
        raise _refuse(bundle, "level is not in 0..1")
    return value


def _heads(bundle: Bundle, names: Any) -> tuple[str, ...]:
    known = {h.name for h in bundle.heads}
    if (not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names)
            or len(set(names)) != len(names) or not set(names) <= known):
        raise _refuse(bundle, "a head the bundle does not have, none, or one twice")
    return tuple(names)


def entry_rules(bundle: Bundle) -> EntryRules:
    """The rules of an entry bundle (module text), or a refusal."""
    given = _given(bundle, ENTRY_KEYS)
    stop = _number(bundle, "stop_fraction", given["stop_fraction"])
    if not ZERO < stop < ONE:
        raise _refuse(bundle, "stop_fraction is not in (0, 1)")
    sessions = given["sessions"]
    if (not isinstance(sessions, list) or not sessions or len(set(map(str, sessions)))
            != len(sessions) or not set(map(str, sessions)) <= {str(k) for k in WindowKind}):
        raise _refuse(bundle, "sessions names none, one twice or an unknown one")
    return EntryRules(_heads(bundle, given["heads"]), _level(bundle, given["level"]), stop,
                      frozenset(WindowKind(s) for s in sessions))


def exit_rules(bundle: Bundle, entry: Bundle) -> ExitRules:
    """The rules of an exit bundle beside the entry bundle `entry` (module text), or a refusal."""
    given = _given(bundle, EXIT_KEYS)
    if given["entry"] != entry.identity:
        raise ModelRefused("bundles_not_a_pair", f"{bundle.identity} was evaluated with "
                                                 f"{given['entry']}, not with {entry.identity}")
    target, minutes = given["profit_target"], given["max_minutes"]
    if target is not None:
        target = _number(bundle, "profit_target", target)
        if target <= ZERO:
            raise _refuse(bundle, "profit_target is not above 0")
    if minutes is not None and (isinstance(minutes, bool) or not isinstance(minutes, int)
                                or minutes < 1):
        raise _refuse(bundle, "max_minutes is not a whole number of at least 1")
    return ExitRules(_heads(bundle, [given["head"]])[0], _level(bundle, given["level"]), target,
                     minutes)
