"""Kept results and saved sets: what is calculated again, what is refused, what is never lost."""

from __future__ import annotations

import copy
import dataclasses
import json
import os
import shutil
import tomllib
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from tickr.backtest.__main__ import main
from tickr.backtest.errors import BacktestRefused
from tickr.backtest.rules.book import book_from_mapping, parse_rules, rules_as_mapping
from tickr.backtest.rules.days import day_path, write_day
from tickr.backtest.rules.sets import SavedSets
from tickr.backtest.rules.store import ResultStore, backtest, rules_key
from tickr.research.sealed import SealedWindowRefused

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
    assert backtest(days, store, PARSED, BOOK, [DAY, NEXT]) == 2
    assert backtest(days, store, PARSED, BOOK, [DAY, NEXT]) == 0
    found = store.read(days, rules_key(PARSED, BOOK), DAY)
    assert found.net_usd == pytest.approx(83) and found.trades[0].symbol == "AAA"
    assert found.not_bought[0].cause == "late"
    fresh = ResultStore(tmp_path / "other", 1)
    backtest(days, fresh, PARSED, BOOK, [DAY])
    assert fresh.read(days, rules_key(PARSED, BOOK), DAY) == found


def test_a_damaged_result_and_a_day_imported_again_are_calculated_again(days, tmp_path):
    store, key = ResultStore(tmp_path / "results", 1), rules_key(PARSED, BOOK)
    backtest(days, store, PARSED, BOOK, [DAY, NEXT])
    (tmp_path / "results" / key / f"{DAY}.json.gz").write_bytes(b"cut")
    os.utime(day_path(days, NEXT), ns=(1, 1))
    assert store.read(days, key, DAY) is None and store.read(days, key, NEXT) is None
    assert backtest(days, store, PARSED, BOOK, [DAY, NEXT]) == 2


def test_the_key_follows_the_rules_and_the_indicator_lengths():
    other = copy.deepcopy(RULES)
    other["exit"]["stop_percent"] = 5
    assert rules_key(parse_rules(other, BOOK), BOOK) != rules_key(PARSED, BOOK)
    data = tomllib.loads(BOOK_FILE.read_text("utf-8"))
    data["lines"]["fast_minutes"] += 1
    assert rules_key(PARSED, book_from_mapping(data)) != rules_key(PARSED, BOOK)


def test_the_key_follows_the_engine(monkeypatch):
    before = rules_key(PARSED, BOOK)
    monkeypatch.setattr("tickr.backtest.rules.store.ENGINE", "another")
    assert rules_key(PARSED, BOOK) != before


def test_a_kept_result_of_a_sealed_day_is_refused(days, tmp_path, monkeypatch):
    store, key = ResultStore(tmp_path / "results", 1), rules_key(PARSED, BOOK)
    backtest(days, store, PARSED, BOOK, [DAY])
    result = store.read(days, key, DAY)

    def sealed(*_args, **_kwargs):
        raise SealedWindowRefused("backtest day", DAY)
    monkeypatch.setattr("tickr.backtest.rules.days.refuse_sealed", sealed)
    assert cause(lambda: store.read(days, key, DAY)) == "sealed_window"
    assert cause(lambda: store.write(key, DAY, [1, 1], result)) == "sealed_window"


def _old(folder, name, age):
    (folder / name).mkdir(parents=True)
    (folder / name / "x").write_bytes(b"x" * (600 * 1024))
    os.utime(folder / name, ns=(age, age))


def test_reading_kept_results_counts_as_use(days, tmp_path):
    folder = tmp_path / "results"
    store, key = ResultStore(folder, 1), rules_key(PARSED, BOOK)
    backtest(days, store, PARSED, BOOK, [DAY])
    os.utime(folder / key, ns=(1, 1))
    _old(folder, "a" * 32, 2)
    assert backtest(days, store, PARSED, BOOK, [DAY]) == 0
    _old(folder, "b" * 32, 3)
    store.trim("b" * 32)
    assert {p.name for p in folder.iterdir()} == {key, "b" * 32}


def test_a_refused_day_still_leaves_the_folder_within_its_limit(days, tmp_path):
    folder = tmp_path / "results"
    for age, name in enumerate("ab"):
        _old(folder, name * 32, age)
    day_path(days, NEXT).write_bytes(b"cut")
    store = ResultStore(folder, 1)
    assert cause(lambda: backtest(days, store, PARSED, BOOK, [DAY, NEXT])) == "day_unreadable"
    assert {p.name for p in folder.iterdir()} == {"b" * 32, rules_key(PARSED, BOOK)}


def test_a_file_that_disappears_while_the_folder_is_trimmed_counts_as_gone(tmp_path, monkeypatch):
    for age, name in enumerate("abc"):
        _old(tmp_path, name * 32, age)
    real = Path.iterdir

    def listed(self):
        # What another process renamed or deleted after the listing.
        yield from real(self)
        if self.name == "b" * 32:
            yield self / ".half-written.tmp"
        if self == tmp_path:
            yield tmp_path / "gone"
        if self.name == "a" * 32:
            shutil.rmtree(self)
            raise FileNotFoundError(self)
    monkeypatch.setattr(Path, "iterdir", listed)
    ResultStore(tmp_path, 1).trim("c" * 32)
    monkeypatch.undo()
    assert {p.name for p in tmp_path.iterdir()} == {"c" * 32}


def test_a_folder_that_cannot_be_deleted_is_a_fault_to_see(tmp_path, monkeypatch):
    for age, name in enumerate("ab"):
        _old(tmp_path, name * 32, age)

    def refuse(path, **_):
        raise PermissionError(path)
    monkeypatch.setattr(os, "unlink", refuse)
    with pytest.raises(PermissionError):
        ResultStore(tmp_path, 1).trim("b" * 32)


def test_a_folder_another_process_writes_to_frees_only_what_went(tmp_path, monkeypatch):
    for age, name in enumerate("abc"):
        _old(tmp_path, name * 32, age)
    real = os.rmdir

    def written(path, **how):
        if Path(path).name == "a" * 32:
            (tmp_path / path / "new").write_bytes(b"x" * 1024 * 1024)
        real(path, **how)
    monkeypatch.setattr(os, "rmdir", written)
    ResultStore(tmp_path, 1).trim("c" * 32)
    assert {p.name for p in tmp_path.iterdir()} == {"a" * 32, "c" * 32}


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
        return main(["--config", str(ROOT / "config" / "bot.toml"), "rules-run",
                     "--days", str(days), "--results", str(tmp_path / "r"), "--rules", str(rules),
                     "--from", str(first), "--to", str(last)])
    assert command() == 0 and "backtested 2 days" in capsys.readouterr().out
    assert command() == 0 and "backtested 0 days" in capsys.readouterr().out
    assert command(date(2024, 2, 1), date(2024, 2, 2)) == 2
    assert "day_missing" in capsys.readouterr().err
    assert command(last=date(2027, 1, 1)) == 2
    assert "sealed_window" in capsys.readouterr().err
    assert command(NEXT, DAY) == 2
    assert "range_invalid" in capsys.readouterr().err
    rules.write_text("{}")
    assert command() == 2 and "rules_invalid" in capsys.readouterr().err


@pytest.fixture
def sets(tmp_path):
    return SavedSets(tmp_path / "sets.json", BOOK, ALL_SETTINGS.runs)


def cause(call) -> str:
    with pytest.raises(BacktestRefused) as caught:
        call()
    return caught.value.cause


@pytest.mark.parametrize(("title", "says"), [
    (" ", "title: empty"), ("\u200d", "title: empty"), ("\u3164", "title: empty"),
    ("\ufe0f \u034f", "title: empty"), ("x" * 41, "title: up to 40 characters"),
    ("Wide\x00stop", "title: a character that cannot be shown"),
    ("Wide\u202estop", "title: a character that cannot be shown")])
def test_a_title_is_refused_with_its_own_reason(sets, title, says):
    with pytest.raises(BacktestRefused, match=says):
        sets.save(title, "", PARSED, NOW)


@pytest.mark.parametrize(("first", "second"), [
    ("Mine", "Mine\u200d"), ("Mine", "Mine\ufe0e"), ("Mi\u3164ne", "Mine"),
    ("My \u200d one", "My one"),
    ("\u2b50 Mine", "\u2b50\ufe0f Mine"), ("Caf\u00e9", "Cafe\u0301")])
def test_two_titles_that_look_the_same_are_one(sets, first, second):
    sets.save(first, "", PARSED, NOW)
    assert cause(lambda: sets.save(second, "", PARSED, NOW)) == "set_title_taken"


def test_a_built_in_title_is_taken_however_it_is_written(sets):
    title = BOOK.sets[0].title + "\ufe0e"
    assert cause(lambda: sets.save(title, "", PARSED, NOW)) == "set_title_taken"


@pytest.mark.parametrize("title", [
    "\N{MAN}\u200d\N{WOMAN}\u200d\N{GIRL} set",
    "\N{RUNNER}\N{EMOJI MODIFIER FITZPATRICK TYPE-5}\u200d\N{FEMALE SIGN}\ufe0f",
    "\N{WAVING WHITE FLAG}\ufe0f\u200d\N{RAINBOW}", "1\ufe0f\u20e3 first",
    "\u2934\ufe0f Breakout", "\U0001f642\u200d\u2194\ufe0f"])
def test_an_emoji_made_of_several_is_taken(sets, title):
    assert sets.save(title, "", PARSED, NOW).title == title


@pytest.mark.parametrize("change", [
    {"title": 5}, {"title": ["a"]}, {"about": None}, {"from_ai": "no"}, {"id": 1},
    {"saved_at": 1}, {"saved_at": "yesterday"}, {"rules": []}])
def test_a_damaged_set_is_refused(sets, tmp_path, change):
    sets.save("Mine", "", PARSED, NOW)
    data = json.loads((tmp_path / "sets.json").read_text())
    data["sets"][0] |= change
    (tmp_path / "sets.json").write_text(json.dumps(data))
    assert cause(sets.all) == "sets_unreadable"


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
    for text in ('{"format": "other"}', "not JSON"):
        (tmp_path / "sets.json").write_text(text)
        assert cause(lambda: sets.save("Mine", "", PARSED, NOW)) == "sets_unreadable"
        assert (tmp_path / "sets.json").read_text() == text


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
