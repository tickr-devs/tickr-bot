"""The rules of a simulation: what is accepted, what is refused, and the built-in sets."""

from __future__ import annotations

import copy
import math
import tomllib

import pytest

from tickr.simulation.errors import SimulationRefused
from tickr.simulation.rules import book_from_mapping, parse_rules, rules_as_mapping

from .helpers import BOOK, BOOK_FILE, RULES


def changed(group: str, **values) -> dict:
    raw = copy.deepcopy(RULES)
    raw[group].update(values)
    return raw


def refused(raw) -> str:
    with pytest.raises(SimulationRefused) as caught:
        parse_rules(raw, BOOK)
    assert caught.value.cause == "rules_invalid"
    return caught.value.detail


@pytest.mark.parametrize("item", BOOK.sets, ids=lambda s: s.key)
def test_a_built_in_set_survives_the_round_trip(item):
    assert parse_rules(rules_as_mapping(item.rules, BOOK), BOOK) == item.rules


def test_a_rule_that_is_off_is_absent():
    rules = parse_rules(changed("entry", above_vwap=False, trend_up=None), BOOK)
    assert rules.entry.above_vwap is None and rules.entry.trend_up is None
    assert not {"above_vwap", "trend_up"} & set(rules_as_mapping(rules, BOOK)["entry"])


@pytest.mark.parametrize(("group", "values", "named"), [
    ("entry", {"rise_percent": 4.9}, "between 5 and 200"),
    ("entry", {"rise_percent": None}, "rise_percent is missing"),
    ("entry", {"rise_percent": "10"}, "must be a number"),
    ("entry", {"rise_percent": True}, "must be a number"),
    ("entry", {"rise_percent": math.nan}, "must be a number"),
    ("entry", {"rise_percent": math.inf}, "must be a number"),
    ("entry", {"rise_percent": 10**400}, "must be a number"),
    ("entry", {"new_high_minutes": 10**400}, "must be a number"),
    ("entry", {"new_high_minutes": 5.5}, "whole number"),
    ("entry", {"above_vwap": 1}, "true or false"),
    ("entry", {"from_time": "9:35"}, "HH:MM"),
    ("entry", {"from_time": "03:59"}, "between 04:00 and 19:45"),
    ("entry", {"short": True}, "unknown rule"),
    ("entry", {"from_time": "12:00", "to_time": "11:00"}, "in this order"),
    ("exit", {"flat_time": "15:00"}, "in this order"),
    ("exit", {"stop_percent": 0}, "between 0.5 and 30"),
    ("money", {"positions": 0}, "between 1 and 100"),
])
def test_anything_outside_the_limits_is_refused_never_adjusted(group, values, named):
    assert named in refused(changed(group, **values))


@pytest.mark.parametrize("raw", [None, [], {}, {"entry": {}, "exit": {}},
                                 {**RULES, "more": {}}, {**RULES, "exit": None}])
def test_another_shape_is_refused(raw):
    refused(raw)


@pytest.mark.parametrize("damage", [
    lambda d: d.pop("sets"),
    lambda d: d["sets"].clear(),
    lambda d: d.update(sets=1),
    lambda d: d["sets"].update(bot=1),
    lambda d: d["sets"]["bot"].update(entry=1),
    lambda d: d["sets"]["bot"]["entry"].update(rise_percent=1),
    lambda d: d["sets"]["bot"].update(title=5),
    lambda d: d["sets"]["bot"].update(about=" "),
    lambda d: d.update(limits=1),
    lambda d: d["limits"].update(entry=1),
    lambda d: d.update(lines=3),
    lambda d: d.update(results=3),
    lambda d: d["results"].update(best_left_out=0),
    lambda d: d["lines"].update(fast_minutes=0),
    lambda d: d["limits"]["entry"].pop("max_rsi"),
    lambda d: d["limits"]["entry"]["max_rsi"].pop("optional"),
    lambda d: d["limits"]["entry"]["max_rsi"].update(start=99),
    lambda d: d["limits"]["entry"]["max_rsi"].update(unit="points"),
    lambda d: d["limits"]["entry"]["max_rsi"].update(unit=["count"]),
    lambda d: d["limits"]["exit"]["flat_time"].update(low="25:00"),
])
def test_a_damaged_rule_file_is_refused(damage):
    data = tomllib.loads(BOOK_FILE.read_text("utf-8"))
    damage(data)
    with pytest.raises(SimulationRefused) as caught:
        book_from_mapping(data)
    assert caught.value.cause == "settings_invalid"
