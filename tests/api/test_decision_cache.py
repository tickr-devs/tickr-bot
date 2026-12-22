"""api.decision_cache: today's decision records read on incrementally, same answers as
DecisionLog.records for one symbol; the day routes' records (`day_records`) keep only what the
routes read, and every route answers from them as from every record."""

from __future__ import annotations

import os
import random
from datetime import timedelta
from decimal import Decimal

import pytest

from tickr.api import contract, decision_cache, flow, symbols
from tickr.api.decision_cache import DecisionCache
from tickr.archive import compress
from tickr.observers.log import DecisionLog
from tickr.research.errors import RecordFileError
from tickr.research.records import Admission, DecisionRecord
from tickr.strategy.base import Check, Decision, Role, Verdict

from .test_decisions import ACTIVE, BAR, DAY, FAIL, PASS, _observer, _record

QUANTITY = contract.QUANTITY_RULE
FILTERS = [{}, {"role": Role.ACTIVE}, {"role": Role.OBSERVER}, {"symbol": "ABCD"},
           {"symbol": "WXYZ", "role": Role.ACTIVE}]


@pytest.fixture
def log(tmp_path):
    return DecisionLog(tmp_path / "decisions")


def _kept(records):
    """The active records the day routes read (api.decision_cache module text), by brute force:
    per symbol the first and latest by time (stable sort) and the latest by (bar start, time);
    every ENTER; the newest whose last quantity check is measured."""
    records = list(records)
    keep = {i for i, r in enumerate(records) if r.decision.verdict is Verdict.ENTER}
    by_time = sorted(range(len(records)), key=lambda i: records[i].time)
    by_bar = sorted(range(len(records)), key=lambda i: (records[i].bar_start, records[i].time))
    for symbol in {r.symbol for r in records}:
        mine = [i for i in range(len(records)) if records[i].symbol == symbol]
        keep |= {[i for i in by_time if i in mine][0], [i for i in by_time if i in mine][-1],
                 [i for i in by_bar if i in mine][-1]}

    def last_quantity(i):
        found = [c for c in records[i].decision.checks if c.rule == QUANTITY]
        return found[-1] if found else None

    sized = [i for i in by_bar if last_quantity(i) is not None
             and last_quantity(i).measured is not None]
    keep |= set(sized[-1:])
    return tuple(records[i] for i in sorted(keep))


def _same(cache, log, day=DAY, today=DAY):
    """Every filtered read as DecisionLog.records; the day routes' records as `_kept` (active)
    and all (observer)."""
    for f in FILTERS:
        assert cache.records(day, today, **f) == log.records(day, **f), f
    assert cache.day_records(day, today, Role.OBSERVER) == log.records(day, role=Role.OBSERVER)
    assert cache.day_records(day, today, Role.ACTIVE) == _kept(log.records(day, role=Role.ACTIVE))


def _append(log, *records, tail=""):
    for record in records:
        log.append(record)
    log.close()
    if tail:
        with open(log.path(DAY), "a", encoding="utf-8") as handle:
            handle.write(tail)


def _counting(monkeypatch):
    parsed = []
    original = decision_cache.record_from_mapping

    def count(data):
        parsed.append(data["symbol"])
        return original(data)

    monkeypatch.setattr(decision_cache, "record_from_mapping", count)
    return parsed


def test_reads_on_from_where_it_stopped(log, monkeypatch):
    parsed = _counting(monkeypatch)
    cache = DecisionCache(log)
    assert cache.day_records(DAY, DAY, Role.ACTIVE) == ()  # no file yet
    _append(log, _record(), _observer(minute=1), _record(symbol="WXYZ", minute=2))
    _same(cache, log)
    parsed.clear()
    _same(cache, log)
    assert sorted(parsed) == ["ABCD", "ABCD", "WXYZ"]  # one symbol's reads only
    parsed.clear()
    _append(log, _record(minute=3), _observer(symbol="WXYZ", minute=4))
    assert len(cache.day_records(DAY, DAY, Role.ACTIVE)) == 3
    assert len(parsed) == 2  # the two new lines only
    parsed.clear()
    assert len(cache.records(DAY, DAY, symbol="WXYZ")) == 2
    assert parsed == ["WXYZ", "WXYZ"]  # only that symbol's lines are read again


def test_a_line_being_written_waits_for_its_newline(log):
    cache = DecisionCache(log)
    _append(log, _record())
    line = log.path(DAY).read_text("utf-8")
    with open(log.path(DAY), "a", encoding="utf-8") as handle:
        handle.write(line[:40])
    _same(cache, log)
    assert len(cache.day_records(DAY, DAY, Role.ACTIVE)) == 1
    with open(log.path(DAY), "a", encoding="utf-8") as handle:
        handle.write(line[40:] + "\n")
    _same(cache, log)
    # the finished line counts; the blank after it not
    assert len(cache.day_records(DAY, DAY, Role.ACTIVE)) == 2


def test_a_replaced_or_shorter_file_is_read_from_the_top(log, tmp_path):
    cache = DecisionCache(log)
    _append(log, _record(), _record(minute=1), _record(minute=2))
    _same(cache, log)
    path = log.path(DAY)
    lines = path.read_text("utf-8").splitlines(keepends=True)
    with open(path, "w", encoding="utf-8") as handle:  # same file, shorter
        handle.write(lines[0])
    _same(cache, log)
    other = tmp_path / "other.jsonl"  # another file in its place
    other.write_text(lines[2] + lines[1], "utf-8")
    os.replace(other, path)
    _same(cache, log)
    assert [r.bar_start for r in cache.day_records(DAY, DAY, Role.ACTIVE)] == \
        [_record(minute=2).bar_start, _record(minute=1).bar_start]


def test_an_archived_todays_file_is_read_by_decision_log(log, monkeypatch):
    _append(log, _record(), _observer(minute=1))
    parsed = _counting(monkeypatch)
    cache = DecisionCache(log)
    compress(log.path(DAY))
    assert not log.path(DAY).exists()
    _same(cache, log)  # archived today's file: read by DecisionLog
    assert parsed == []


def test_the_day_routes_reads_of_a_past_day_share_one_parse(log, monkeypatch):
    _append(log, _record(), _observer(minute=1), _record(symbol="WXYZ", minute=2))
    parsed = _counting(monkeypatch)
    cache = DecisionCache(log)
    later = DAY + timedelta(days=1)
    for _ in range(2):
        for role in Role:
            assert cache.day_records(DAY, later, role) == log.records(DAY, role=role)
    assert parsed == ["ABCD", "ABCD", "WXYZ"]  # each line once, for both roles and both rounds


def test_a_past_day_is_parsed_again_when_its_file_changes(log, monkeypatch):
    _append(log, _record())
    parsed = _counting(monkeypatch)
    cache = DecisionCache(log)
    later = DAY + timedelta(days=1)
    assert len(cache.day_records(DAY, later, Role.ACTIVE)) == 1
    _append(log, _record(symbol="WXYZ", minute=1))  # longer file
    assert [r.symbol for r in cache.day_records(DAY, later, Role.ACTIVE)] == ["ABCD", "WXYZ"]
    compress(log.path(DAY))  # archived: another file
    _same(cache, log, today=later)
    assert parsed == ["ABCD", "ABCD", "WXYZ", "ABCD", "WXYZ"]


def test_only_the_last_past_day_asked_for_is_kept(log, monkeypatch):
    before = DAY - timedelta(days=1)
    _append(log, _record(), _record(symbol="WXYZ", day_offset=-1))
    parsed = _counting(monkeypatch)
    cache = DecisionCache(log)
    later = DAY + timedelta(days=1)
    for day in (DAY, before, DAY):
        cache.day_records(day, later, Role.ACTIVE)
    assert parsed.count("ABCD") == 2  # read again after another past day was asked for


def test_a_malformed_line_of_a_past_day_refuses_what_decision_log_refuses(log):
    cache = DecisionCache(log)
    _append(log, _record(), _observer(minute=1),
            tail='{"role": "observer", "symbol": "ABCD", broken\n')
    later = DAY + timedelta(days=1)
    with pytest.raises(RecordFileError) as expected:
        log.records(DAY, role=Role.OBSERVER)
    with pytest.raises(RecordFileError) as refused:
        cache.day_records(DAY, later, Role.OBSERVER)
    assert (refused.value.line, str(refused.value)) == (expected.value.line, str(expected.value))
    assert cache.day_records(DAY, later, Role.ACTIVE) == log.records(DAY, role=Role.ACTIVE)


def test_one_symbol_of_a_past_day_is_read_without_parsing_the_day(log, monkeypatch):
    _append(log, _record(), _observer(minute=1), _record(symbol="WXYZ", minute=2))
    parsed = _counting(monkeypatch)
    cache = DecisionCache(log)
    later = DAY + timedelta(days=1)
    assert [r.symbol for r in cache.records(DAY, later, symbol="WXYZ")] == ["WXYZ"]
    assert parsed == [] and cache._past is None


def test_a_malformed_line_refuses_what_decision_log_refuses(log):
    cache = DecisionCache(log)
    _append(log, _record(), _observer(minute=1),
            tail='{"role": "observer", "symbol": "ABCD", broken\n')
    for f in FILTERS:
        try:
            expected = log.records(DAY, **f)
        except RecordFileError as exc:
            with pytest.raises(RecordFileError) as refused:
                cache.records(DAY, DAY, **f)
            assert (refused.value.line, str(refused.value)) == (exc.line, str(exc))
        else:
            assert cache.records(DAY, DAY, **f) == expected, f
    _append(log, _record(symbol="WXYZ", minute=2))  # lines after it are still read
    assert len(cache.records(DAY, DAY, symbol="WXYZ")) == 1


def test_a_file_rewritten_in_place_with_another_first_line_is_read_from_the_top(log):
    cache = DecisionCache(log)
    _append(log, _record())
    _same(cache, log)
    path = log.path(DAY)
    other = DecisionLog(path.parent.parent.parent / "other")
    _append(other, _record(symbol="WXYZ"), _record(symbol="WXYZ", minute=1))
    path.write_bytes(other.path(DAY).read_bytes())  # same inode, longer, other records
    _same(cache, log)
    assert {r.symbol for r in cache.day_records(DAY, DAY, Role.ACTIVE)} == {"WXYZ"}


def test_a_failed_read_reads_on_after_what_it_kept(log, monkeypatch):
    cache = DecisionCache(log)
    _append(log, _record(), _record(minute=1))
    original = decision_cache.record_from_mapping
    calls = []

    def fails_second(data):
        calls.append(data)
        if len(calls) == 2:
            raise RecursionError("too deep")
        return original(data)

    monkeypatch.setattr(decision_cache, "record_from_mapping", fails_second)
    with pytest.raises(RecursionError):
        cache.day_records(DAY, DAY, Role.ACTIVE)
    monkeypatch.setattr(decision_cache, "record_from_mapping", original)
    _same(cache, log)  # no record twice


def test_todays_observer_records_share_equal_values_and_keep_each_spelling(log):
    """Equal strategy names, symbols, rule names and thresholds are one object across the kept
    observer records (`_shared`); a Decimal written another way stays its own, so every record
    still reads exactly as recorded."""
    _append(log, _observer(), _observer(minute=1),
            _observer(minute=2, entry_high=Decimal("12.10")),
            _observer(minute=3, entry_high=Decimal("12.1")))
    cache = DecisionCache(log)
    first, second, third, fourth = cache.day_records(DAY, DAY, Role.OBSERVER)
    assert first.decision.symbol is second.decision.symbol
    assert first.decision.strategy is second.decision.strategy
    assert first.decision.checks[0].rule is second.decision.checks[0].rule
    assert str(third.decision.entry_high) == "12.10" and str(fourth.decision.entry_high) == "12.1"
    _same(cache, log)


def test_a_busy_symbol_keeps_only_what_the_routes_read(log):
    watch = [_record(minute=m) for m in range(30)]
    enter = _record(minute=30, verdict=Verdict.ENTER, admission=Admission.REFUSED, cause="x",
                    entry_high=Decimal("12"), stop=Decimal("11"))
    _append(log, *watch, enter, *[_record(minute=m) for m in range(31, 60)])
    kept = DecisionCache(log).day_records(DAY, DAY, Role.ACTIVE)
    everything = log.records(DAY, role=Role.ACTIVE)
    assert kept == (everything[0], enter, everything[-1])  # first, the ENTER, the latest
    assert len(kept) == 3


def _random_day(rng: random.Random) -> list[DecisionRecord]:
    """Active and observer records of a few symbols in an order a busy day can have: record
    times out of order, bars older than the record, equal times, ENTERs of every admission and
    quantity checks on some records."""
    out = []
    for _ in range(400):
        symbol = rng.choice(("ABCD", "WXYZ", "QRST", "MNOP"))
        bar = BAR + timedelta(minutes=rng.randrange(20))
        time = bar + timedelta(seconds=rng.choice((60, 60, 61, 75, 90)))
        role = Role.OBSERVER if rng.random() < 0.1 else Role.ACTIVE
        verdict = (rng.choice((Verdict.WATCH, Verdict.WATCH, Verdict.IGNORE, Verdict.ENTER))
                   if role is Role.ACTIVE else Verdict.WATCH)
        admission = (rng.choice((Admission.TAKEN, Admission.REFUSED, Admission.NOT_EVALUATED))
                     if verdict is Verdict.ENTER else Admission.NOT_APPLICABLE)
        sized = Check(QUANTITY, Decimal(rng.randrange(1, 50)), "<=", None, True)
        unsized = Check(QUANTITY, None, "<=", None, False)
        draw = rng.random()  # some sized, some with the rule twice where the last one decides
        checks = (PASS, FAIL) + ((sized,) if draw < 0.15 else (sized, unsized) if draw < 0.25
                                 else (unsized, sized) if draw < 0.3 else ())
        priced = verdict is Verdict.ENTER
        decision = Decision(*ACTIVE, symbol, verdict, checks,
                            entry_low=Decimal("12") if priced else None,
                            entry_high=Decimal("12.1") if priced else None,
                            stop=Decimal("11") if priced else None)
        cause = "x" if admission is Admission.REFUSED else None
        out.append(DecisionRecord(time, bar, role, decision, admission, cause))
    return out


@pytest.mark.parametrize("today", [DAY, DAY + timedelta(days=1)])
@pytest.mark.parametrize("seed", range(20))
def test_every_day_route_answers_from_the_kept_records_as_from_all(log, seed, today):
    _append(log, *_random_day(random.Random(seed)))
    kept = DecisionCache(log).day_records(DAY, today, Role.ACTIVE)
    everything = log.records(DAY, role=Role.ACTIVE)
    assert len(kept) < len(everything) and kept == _kept(everything)
    reconciled = contract.FlowReconcileV1(None, "x", None, None, None, "x")
    folded = symbols.DiscoveryFolded()
    with_movers = symbols.DiscoveryFolded()
    for symbol in sorted({r.symbol for r in everything}):  # the `watching` flag reads the latest
        with_movers.movers[symbol] = symbols._Mover(BAR, Decimal(12), Decimal(1), Decimal(1),
                                                    Decimal(1), Decimal(1), (), True)
    for build in (lambda r: contract.watching_document(DAY, r, 4, 4),
                  lambda r: contract.skipped_document(DAY, r, 4),
                  lambda r: symbols.symbols_document(DAY, folded, (), r, (), 4),
                  lambda r: symbols.movers_document(DAY, with_movers, None, r),
                  lambda r: flow.flow_document("sandbox", DAY, (), r, (), reconciled),
                  contract.latest_size):
        assert build(kept) == build(everything)
    assert DecisionCache(log).day_records(DAY, today, Role.OBSERVER) == \
        log.records(DAY, role=Role.OBSERVER)
