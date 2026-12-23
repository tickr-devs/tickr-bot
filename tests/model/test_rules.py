"""The decision rules of a bundle's manifest (tickr.model.rules): read whole or refused."""

from __future__ import annotations

from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from tickr.model.errors import ModelRefused
from tickr.model.rules import EntryRules, ExitRules, entry_rules, exit_rules
from tickr.risk.timers import WindowKind

ENTRY = {"heads": ["enthit", "entup"], "level": "0.25", "stop_fraction": "0.1",
         "sessions": ["pre-market", "regular"], "evaluation": "report 9e6e"}
EXIT = {"head": "exdn", "level": "0.2", "profit_target": "0.02", "max_minutes": 30,
        "entry": "entry-1", "evaluation": "report 9e6e"}
PAIR = SimpleNamespace(identity="entry-1")


def bundle(decision):
    return SimpleNamespace(identity="l1-1", decision=decision, heads=[
        SimpleNamespace(name=n) for n in ("enthit", "entup", "exdn")])


def test_the_rules_are_read_as_they_were_written():
    assert entry_rules(bundle(ENTRY)) == EntryRules(
        ("enthit", "entup"), D("0.25"), D("0.1"), frozenset({WindowKind.PRE, WindowKind.REGULAR}))
    assert exit_rules(bundle(EXIT), PAIR) == ExitRules("exdn", D("0.2"), D("0.02"), 30)
    none = exit_rules(bundle({**EXIT, "profit_target": None, "max_minutes": None}), PAIR)
    assert none == ExitRules("exdn", D("0.2"))


@pytest.mark.parametrize("change", [
    {"heads": []}, {"heads": ["enthit", "enthit"]}, {"heads": ["other"]}, {"heads": "enthit"},
    {"level": "1.5"}, {"level": "NaN"}, {"level": 0.25}, {"level": None}, {"level": "x"},
    {"stop_fraction": "0"}, {"stop_fraction": "1"}, {"sessions": []}, {"sessions": ["night"]},
    {"sessions": ["regular", "regular"]}, {"extra": 1}, {"evaluation": " "},
    {"evaluation": None}])
def test_a_bad_entry_rule_refuses(change):
    with pytest.raises(ModelRefused) as exc:
        entry_rules(bundle({**ENTRY, **change}))
    assert exc.value.cause == "decision_rules"


@pytest.mark.parametrize("change", [
    {"head": "other"}, {"head": None}, {"level": "-0.1"}, {"profit_target": "0"},
    {"profit_target": 0.02}, {"max_minutes": 0}, {"max_minutes": True}, {"max_minutes": "30"},
    {"evaluation": ""}])
def test_a_bad_exit_rule_refuses(change):
    with pytest.raises(ModelRefused) as exc:
        exit_rules(bundle({**EXIT, **change}), PAIR)
    assert exc.value.cause == "decision_rules"


def test_a_missing_rule_or_none_at_all_is_never_filled():
    for read, given in ((entry_rules, ENTRY),
                        (lambda b: exit_rules(b, PAIR), EXIT)):
        for key in given:
            with pytest.raises(ModelRefused, match="decision_rules"):
                read(bundle({k: v for k, v in given.items() if k != key}))
        with pytest.raises(ModelRefused, match="decision_missing"):
            read(bundle(None))


@pytest.mark.parametrize("entry", ["entry-2", None])
def test_exits_beside_another_entry_version_refuse(entry):
    with pytest.raises(ModelRefused) as exc:
        exit_rules(bundle({**EXIT, "entry": entry}), PAIR)
    assert exc.value.cause == "bundles_not_a_pair"
