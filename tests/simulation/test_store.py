"""Kept results and saved sets: what is calculated again, what is refused, what is never lost."""

from __future__ import annotations

import copy
import dataclasses
import json
import os
import tomllib
from datetime import UTC, date, datetime

import pytest

from tickr.simulation.__main__ import main
from tickr.simulation.days import day_path, write_day
from tickr.simulation.errors import SimulationRefused
from tickr.simulation.rules import book_from_mapping, parse_rules, rules_as_mapping
from tickr.simulation.sets import SavedSets
from tickr.simulation.store import ResultStore, rules_key, simulate

from .helpers import ALL_SETTINGS, BOOK, BOOK_FILE, DAY, NEXT, ROOT, RULES
from .test_engine import HEADER, SIGNAL, stock

PARSED = parse_rules(RULES, BOOK)
NOW = datetime(2027, 1, 2, 5, 0, tzinfo=UTC)


@pytest.fixture
def days(tmp_path):
    for day, price in ((DAY, 13), (NEXT, 11)):
        rows = [*SIGNAL, (576, 12, 12, 12, 12, 100), (600, price, price, price, price, 100)]
        write_day(tmp_path / "days", dataclasses.replace(HEADER, day=day.isoformat(), stocks=2),
                  [stock(rows), stock(SIGNAL, "BBB")])
    return tmp_path / "days"


def test_a_result_is_calculated_once_and_read_back_equal(days, tmp_path):
    store = ResultStore(tmp_path / "results", 1)
    assert simulate(days, store, PARSED, BOOK, [DAY, NEXT]) == 2
    assert simulate(days, store, PARSED, BOOK, [DAY, NEXT]) == 0
    found = store.read(days, rules_key(PARSED, BOOK), DAY)
    assert found.net_usd == pytest.approx(83) and found.trades[0].symbol == "AAA"
    assert found.not_bought[0].cause == "late"
    fresh = ResultStore(tmp_path / "other", 1)
    simulate(days, fresh, PARSED, BOOK, [DAY])
    assert fresh.read(days, rules_key(PARSED, BOOK), DAY) == found


def test_a_damaged_result_and_a_day_imported_again_are_calculated_again(days, tmp_path):
    store, key = ResultStore(tmp_path / "results", 1), rules_key(PARSED, BOOK)
    simulate(days, store, PARSED, BOOK, [DAY, NEXT])
    (tmp_path / "results" / key / f"{DAY}.json.gz").write_bytes(b"cut")
    os.utime(day_path(days, NEXT), ns=(1, 1))
    assert store.read(days, key, DAY) is None and store.read(days, key, NEXT) is None
    assert simulate(days, store, PARSED, BOOK, [DAY, NEXT]) == 2


def test_the_key_follows_the_rules_and_the_indicator_lengths():
    other = copy.deepcopy(RULES)
    other["exit"]["stop_percent"] = 5
    assert rules_key(parse_rules(other, BOOK), BOOK) != rules_key(PARSED, BOOK)
    data = tomllib.loads(BOOK_FILE.read_text("utf-8"))
    data["lines"]["fast_minutes"] += 1
    assert rules_key(PARSED, book_from_mapping(data)) != rules_key(PARSED, BOOK)


def test_the_rules_used_longest_ago_go_first(tmp_path):
    store = ResultStore(tmp_path, 1)
    half = b"x" * (600 * 1024)
    for age, name in enumerate(("a" * 32, "b" * 32, "c" * 32, "keep-me")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "x").write_bytes(half)
        os.utime(tmp_path / name, ns=(age, age))
    store.trim("a" * 32)
    # The one in use stays although it is the oldest, and so does a folder that is not a key.
    assert {p.name for p in tmp_path.iterdir()} == {"a" * 32, "keep-me"}


def test_the_command_runs_a_range_and_refuses_bad_input(days, tmp_path, capsys):
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps(RULES))

    def command(first=DAY, last=NEXT) -> int:
        return main(["--config", str(ROOT / "config" / "bot.toml"), "run", "--days", str(days),
                     "--results", str(tmp_path / "r"), "--rules", str(rules),
                     "--from", str(first), "--to", str(last)])
    assert command() == 0 and "simulated 2 days" in capsys.readouterr().out
    assert command() == 0 and "simulated 0 days" in capsys.readouterr().out
    assert command(date(2024, 2, 1), date(2024, 2, 2)) == 2
    assert "day_missing" in capsys.readouterr().err
    assert command(last=date(2027, 1, 1)) == 2
    assert "refused" in capsys.readouterr().err
    rules.write_text("{}")
    assert command() == 2 and "rules_invalid" in capsys.readouterr().err


@pytest.fixture
def sets(tmp_path):
    return SavedSets(tmp_path / "sets.json", BOOK, ALL_SETTINGS.runs)


def cause(call) -> str:
    with pytest.raises(SimulationRefused) as caught:
        call()
    return caught.value.cause


def test_a_set_is_saved_changed_and_deleted(sets, tmp_path):
    assert sets.all() == []
    first = sets.save("  Wide   stop ", "", PARSED, NOW)
    assert (first.title, first.rules, first.from_ai) == ("Wide stop", PARSED, False)
    second = sets.save("Second", "From a talk", PARSED, NOW, from_ai=True)
    changed = sets.save("Wider", "", PARSED, NOW, set_id=first.id, seen=NOW)
    assert SavedSets(tmp_path / "sets.json", BOOK, ALL_SETTINGS.runs).all() == [changed, second]
    sets.delete(first.id)
    assert sets.all() == [second]


def test_what_a_set_may_not_be(sets):
    saved = sets.save("Mine", "", PARSED, NOW)
    assert cause(lambda: sets.save("Mine", "", PARSED, NOW)) == "set_title_taken"
    assert cause(lambda: sets.save("Bot now", "", PARSED, NOW)) == "set_title_taken"
    assert cause(lambda: sets.save(" ", "", PARSED, NOW)) == "set_invalid"
    assert cause(lambda: sets.save("x" * 41, "", PARSED, NOW)) == "set_invalid"
    assert cause(lambda: sets.save("New", "", PARSED, NOW, set_id="0" * 32)) == "set_missing"
    assert cause(lambda: sets.save("New", "", PARSED, NOW,
                                   set_id=sets.all()[0].id)) == "set_changed"
    assert cause(lambda: sets.delete("0" * 32)) == "set_missing"
    for i in range(ALL_SETTINGS.runs.saved_sets - 1):
        sets.save(f"Set {i}", "", PARSED, NOW)
    assert cause(lambda: sets.save("One more", "", PARSED, NOW)) == "sets_full"
    assert sets.save("Mine", "still possible", PARSED, NOW, set_id=saved.id,
                     seen=NOW).about


def test_an_unreadable_file_is_never_replaced(sets, tmp_path):
    (tmp_path / "sets.json").write_text('{"format": "other"}')
    assert cause(lambda: sets.save("Mine", "", PARSED, NOW)) == "sets_unreadable"
    assert (tmp_path / "sets.json").read_text() == '{"format": "other"}'


def test_a_set_outside_new_limits_is_kept_and_told_apart(sets, tmp_path):
    sets.save("Mine", "", PARSED, NOW)
    data = json.loads((tmp_path / "sets.json").read_text())
    data["sets"][0]["rules"]["entry"]["rise_percent"] = 1
    (tmp_path / "sets.json").write_text(json.dumps(data))
    assert sets.all()[0].rules is None and sets.all()[0].title == "Mine"
    sets.save("Other", "", PARSED, NOW)
    kept = json.loads((tmp_path / "sets.json").read_text())["sets"]
    assert kept[0]["rules"]["entry"]["rise_percent"] == 1
    assert kept[1]["rules"] == rules_as_mapping(PARSED, BOOK)
