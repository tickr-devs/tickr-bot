"""The model's entry and exit decisions (tickr.model.decide): first crossing per day, exit on the
exit head or a rule of the version, a missing score is never filled."""

from __future__ import annotations

import dataclasses
import math
from datetime import UTC, datetime
from decimal import Decimal as D

import pytest

from tickr.model.decide import STRATEGY, ModelDecider, Score
from tickr.model.rules import EntryRules, ExitRules
from tickr.risk.timers import WindowKind
from tickr.strategy.base import PositionView, SizingLimits, Verdict
from tickr.types import Quote

ENTRY = EntryRules(("enthit", "entup"), D("0.25"), D("0.1"), frozenset({WindowKind.REGULAR}))
EXITS = ExitRules("exdn", D("0.2"))
SIZING = SizingLimits(planned_loss_usd=D("50"), notional_cap_usd=D("1000"))
AT = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
QUOTE = Quote("AAA", D("9.98"), D("10.00"), D("100"), D("100"), AT, AT)
HELD = PositionView(entry_price=D("10"), quantity=D("50"), stop=D("9"))


def _score(enthit, entup, exdn=0.0, minute=400, symbol="AAA"):
    return Score(symbol, minute, {"enthit": enthit, "entup": entup, "exdn": exdn})


def test_an_entry_at_the_first_crossing_only():
    d = ModelDecider(ENTRY, EXITS, "e1+x1")
    low = d.decide(_score(0.5, 0.4, minute=399), QUOTE, None, SIZING)  # ENT 0.20
    assert low.verdict is Verdict.IGNORE and low.decisive.rule == "ent"
    got = d.decide(_score(0.5, 0.5), QUOTE, None, SIZING)  # ENT 0.25: the level
    assert (got.strategy, got.version, got.verdict) == (STRATEGY, "e1+x1", Verdict.ENTER)
    assert got.entry_low == got.entry_high == D("10.00") and got.stop == D("9.0000")
    # 50 USD over a 1.00 stop distance = 50 shares; the 1000 USD cap allows 100
    assert got.quantity == 50
    again = d.decide(_score(0.9, 0.9, minute=401), QUOTE, None, SIZING)
    assert again.verdict is Verdict.IGNORE and again.decisive.note == "crossed_earlier_today"
    assert d.decide(_score(0.9, 0.9, symbol="BBB"), dataclasses.replace(QUOTE, symbol="BBB"),
                    None, SIZING).verdict is Verdict.ENTER


def test_a_crossing_without_quote_or_size_is_spent_and_the_cap_and_loss_room_size():
    d = ModelDecider(ENTRY, EXITS, "v")
    assert d.decide(_score(0.9, 0.9), None, None, SIZING).decisive.note == "quote_missing"
    assert d.decide(_score(0.9, 0.9, minute=401), QUOTE, None, SIZING).decisive.note == \
        "crossed_earlier_today"
    d = ModelDecider(ENTRY, EXITS, "v")
    capped = d.decide(_score(0.9, 0.9), QUOTE, None,
                      SizingLimits(planned_loss_usd=D("500"), notional_cap_usd=D("1000")))
    assert capped.quantity == 100  # the cap: 1000 / 10
    d = ModelDecider(ENTRY, EXITS, "v")
    room = d.decide(_score(0.9, 0.9), QUOTE, None, SIZING, loss_room_usd=D("0.5"))
    assert room.verdict is Verdict.IGNORE and room.decisive.rule == "quantity"


def test_an_exit_on_the_exit_head_and_a_hold_below_it():
    d = ModelDecider(ENTRY, EXITS, "v")
    hold = d.decide(_score(0.9, 0.9, exdn=0.19), QUOTE, HELD, SIZING)
    assert hold.verdict is Verdict.HOLD and hold.decisive.rule == "p_exdn"
    out = d.decide(_score(0.0, 0.0, exdn=0.2), QUOTE, HELD, SIZING)
    assert out.verdict is Verdict.EXIT and out.quantity is None  # the whole position
    assert not d.crossed  # a held symbol's scores never spend an entry crossing


def test_a_level_of_all_its_digits_decides_as_the_doubles_do():
    """1/6 has no finite decimal form, and 0.1 * 0.7 is not 0.07 as a double."""
    level = 1 / 6
    d = ModelDecider(ENTRY, ExitRules("exdn", D(repr(level))), "v")
    for p in (math.nextafter(level, 0), level, math.nextafter(level, 1)):
        out = d.decide(_score(0.0, 0.0, exdn=p), QUOTE, HELD, SIZING)
        assert (out.verdict is Verdict.EXIT) == (p >= level)
    level = 0.1 * 0.7
    assert level < 0.07
    d = ModelDecider(dataclasses.replace(ENTRY, level=D(repr(level))), EXITS, "v")
    assert d.entry_score(_score(0.1, 0.7)) == D(repr(level))
    for a in (math.nextafter(0.1, 0), 0.1, math.nextafter(0.1, 1)):  # around it on either head
        for b in (math.nextafter(0.7, 0), 0.7, math.nextafter(0.7, 1)):
            d.crossed.clear()
            got = d.decide(_score(a, b), QUOTE, None, SIZING)
            assert (got.verdict is Verdict.ENTER) == (a * b >= level)
    d = ModelDecider(dataclasses.replace(ENTRY, level=D("0.07")), EXITS, "v")
    assert d.decide(_score(0.1, 0.7), QUOTE, None, SIZING).verdict is Verdict.IGNORE


def test_a_missing_score_is_never_filled():
    d = ModelDecider(ENTRY, EXITS, "v")
    gone = Score("AAA", 333, refused="rank_peer_refused")
    assert d.decide(gone, QUOTE, None, SIZING).verdict is Verdict.IGNORE
    held = d.decide(gone, QUOTE, HELD, SIZING)
    assert held.verdict is Verdict.HOLD and held.decisive.note == "rank_peer_refused"
    part = Score("AAA", 400, {"enthit": 0.9})
    assert d.decide(part, QUOTE, None, SIZING).decisive.note == "head_missing"
    assert d.decide(Score("AAA", 400, {"enthit": 0.9}), QUOTE, HELD,
                    SIZING).decisive.note == "head_missing"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -0.5, 1.5])
def test_a_probability_that_is_not_in_0_to_1_is_no_score(bad):
    d = ModelDecider(ENTRY, EXITS, "v")
    # two negative heads would multiply to a positive ENT over the level
    entry = d.decide(Score("AAA", 400, {"enthit": bad, "entup": bad}), QUOTE, None, SIZING)
    assert entry.verdict is Verdict.IGNORE and entry.decisive.note == "score_invalid"
    assert not d.crossed  # the crossing is not spent
    held = d.decide(_score(0.9, 0.9, exdn=bad), QUOTE, HELD, SIZING)
    assert held.verdict is Verdict.HOLD and held.decisive.note == "score_invalid"
    assert d.decide(_score(0.9, 0.9), QUOTE, None, SIZING).verdict is Verdict.ENTER


def test_the_quantity_is_sized_on_the_stop_rounded_to_the_tick():
    d = ModelDecider(ENTRY, EXITS, "v")
    ask = Quote("AAA", D("3.32"), D("3.33"), D("100"), D("100"), AT, AT)
    got = d.decide(_score(0.9, 0.9), ask, None, SIZING)
    # 3.33 x 0.9 = 2.997, sent as 2.99: 50 USD over 0.34 = 147 shares (150 on the unrounded stop)
    assert got.verdict is Verdict.ENTER and got.stop == D("2.99") and got.quantity == 147
    assert got.quantity * (got.entry_high - got.stop) <= SIZING.planned_loss_usd


def test_no_sizing_spends_the_crossing():
    d = ModelDecider(ENTRY, EXITS, "v")
    got = d.decide(_score(0.9, 0.9), QUOTE, None, None)
    assert got.verdict is Verdict.IGNORE and got.decisive.note == "sizing_missing"
    assert d.crossed == {"AAA": 400}


def test_the_loss_room_sizes_down_to_a_smaller_position():
    got = ModelDecider(ENTRY, EXITS, "v").decide(_score(0.9, 0.9), QUOTE, None,
                                                    SIZING, loss_room_usd=D("20"))
    assert got.verdict is Verdict.ENTER and got.quantity == 20  # 20 USD over a 1.00 distance


def test_a_stop_that_rounds_to_nothing_refuses_and_spends_the_crossing():
    d = ModelDecider(ENTRY, EXITS, "v")
    tiny = Quote("AAA", D("0.0001"), D("0.0001"), D("100"), D("100"), AT, AT)
    got = d.decide(_score(0.9, 0.9), tiny, None, SIZING)  # 0.00009 rounds down to 0.0000
    assert got.verdict is Verdict.IGNORE and got.decisive.note == "stop_invalid"
    assert d.crossed == {"AAA": 400}


def test_another_session_than_the_version_s_looks_for_no_crossing():
    d = ModelDecider(ENTRY, EXITS, "v")
    got = d.decide(_score(0.9, 0.9), QUOTE, None, SIZING, session=WindowKind.PRE)
    assert got.verdict is Verdict.IGNORE and got.decisive.note == "session_not_traded"
    assert not d.crossed
    held = d.decide(_score(0.0, 0.0, exdn=0.2), QUOTE, HELD, SIZING, session=WindowKind.PRE)
    assert held.verdict is Verdict.EXIT  # an exit has no session
    assert d.decide(_score(0.9, 0.9), QUOTE, None, SIZING,
                    session=WindowKind.REGULAR).verdict is Verdict.ENTER


def test_the_version_s_profit_target_and_longest_hold_exit_without_a_score():
    d = ModelDecider(ENTRY, dataclasses.replace(EXITS, profit_target=D("0.02"), max_minutes=30),
                     "v")
    gone = Score("AAA", 400, refused="tick_gap")

    def at(bid, minutes):
        quote = dataclasses.replace(QUOTE, bid=D(bid), ask=D("10.30"))
        return d.decide(gone, quote, HELD, SIZING, held_minutes=minutes)

    assert at("10.19", 29).verdict is Verdict.HOLD and at("10.19", None).verdict is Verdict.HOLD
    for got, rule in ((at("10.20", 29), "profit_target"), (at("10.19", 30), "max_minutes")):
        assert got.verdict is Verdict.EXIT and got.checks[-1].rule == rule


def test_a_rule_that_cannot_be_checked_does_not_exit_and_the_hold_names_it():
    d = ModelDecider(ENTRY, dataclasses.replace(EXITS, profit_target=D("0.02"), max_minutes=30),
                     "v")
    low, crossed = _score(0.0, 0.0), dataclasses.replace(QUOTE, bid=D("10.40"), ask=D("10.30"))
    for quote in (None, crossed):
        got = d.decide(low, quote, HELD, SIZING, held_minutes=None)
        assert got.verdict is Verdict.HOLD and got.decisive.rule == "p_exdn"
        assert [(c.rule, c.note) for c in got.checks[1:]] == [
            ("profit_target", "quote_missing"), ("max_minutes", "held_minutes_unknown")]
    assert len(d.decide(low, QUOTE, HELD, SIZING, held_minutes=1).checks) == 1
    assert d.decide(low, None, HELD, SIZING, held_minutes=30).verdict is Verdict.EXIT
