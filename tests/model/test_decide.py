"""The model's entry and exit decisions (tickr.model.decide): first crossing per day, exit on the
exit head, unset levels refuse, a missing score is never filled."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr import config
from tickr.model.decide import STRATEGY, ModelDecider, Score
from tickr.model.errors import ModelRefused
from tickr.strategy.base import PositionView, SizingLimits, Verdict
from tickr.types import Quote

ROOT = Path(__file__).resolve().parents[2]
CFG = config.load(ROOT / "config" / "bot.toml").model
SET = dataclasses.replace(CFG, entry_level="0.25", exit_level="0.2", entry_stop_fraction="0.1")
SIZING = SizingLimits(planned_loss_usd=D("50"), notional_cap_usd=D("1000"))
AT = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
QUOTE = Quote("AAA", D("9.98"), D("10.00"), D("100"), D("100"), AT, AT)
HELD = PositionView(entry_price=D("10"), quantity=D("50"), stop=D("9"))


def _score(enthit, entup, exdn=0.0, minute=400, symbol="AAA"):
    return Score(symbol, minute, {"enthit": enthit, "entup": entup, "exdn": exdn})


def test_the_shipped_levels_are_unset_and_refuse_every_entry_and_exit():
    d = ModelDecider(CFG, "e1+x1")
    got = d.decide(_score(0.9, 0.9), QUOTE, None, SIZING)
    assert got.verdict is Verdict.IGNORE and got.decisive.note == "level_unset"
    held = d.decide(_score(0.9, 0.9, exdn=0.99), QUOTE, HELD, SIZING)
    assert held.verdict is Verdict.HOLD and held.decisive.note == "level_unset"


def test_an_entry_at_the_first_crossing_only():
    d = ModelDecider(SET, "e1+x1")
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
    d = ModelDecider(SET, "v")
    assert d.decide(_score(0.9, 0.9), None, None, SIZING).decisive.note == "quote_missing"
    assert d.decide(_score(0.9, 0.9, minute=401), QUOTE, None, SIZING).decisive.note == \
        "crossed_earlier_today"
    d = ModelDecider(SET, "v")
    capped = d.decide(_score(0.9, 0.9), QUOTE, None,
                      SizingLimits(planned_loss_usd=D("500"), notional_cap_usd=D("1000")))
    assert capped.quantity == 100  # the cap: 1000 / 10
    d = ModelDecider(SET, "v")
    room = d.decide(_score(0.9, 0.9), QUOTE, None, SIZING, loss_room_usd=D("0.5"))
    assert room.verdict is Verdict.IGNORE and room.decisive.rule == "quantity"


def test_an_exit_on_the_exit_head_and_a_hold_below_it():
    d = ModelDecider(SET, "v")
    hold = d.decide(_score(0.9, 0.9, exdn=0.19), QUOTE, HELD, SIZING)
    assert hold.verdict is Verdict.HOLD and hold.decisive.rule == "p_exdn"
    out = d.decide(_score(0.0, 0.0, exdn=0.2), QUOTE, HELD, SIZING)
    assert out.verdict is Verdict.EXIT and out.quantity is None  # the whole position
    assert not d.crossed  # a held symbol's scores never spend an entry crossing


def test_a_missing_score_is_never_filled():
    d = ModelDecider(SET, "v")
    gone = Score("AAA", 333, refused="rank_peer_refused")
    assert d.decide(gone, QUOTE, None, SIZING).verdict is Verdict.IGNORE
    held = d.decide(gone, QUOTE, HELD, SIZING)
    assert held.verdict is Verdict.HOLD and held.decisive.note == "rank_peer_refused"
    part = Score("AAA", 400, {"enthit": 0.9})
    assert d.decide(part, QUOTE, None, SIZING).decisive.note == "head_missing"
    assert d.decide(Score("AAA", 400, {"enthit": 0.9}), QUOTE, HELD,
                    SIZING).decisive.note == "head_missing"


@pytest.mark.parametrize("text", ["x", "1.5", "-0.1", "NaN"])
def test_a_level_outside_0_to_1_refuses(text):
    with pytest.raises(ModelRefused) as e:
        ModelDecider(dataclasses.replace(SET, exit_level=text), "v")
    assert e.value.cause == "level_invalid"
    with pytest.raises(config.ConfigError):
        config.check_model_levels(dataclasses.replace(SET, exit_level=text))
    with pytest.raises(ModelRefused):
        ModelDecider(dataclasses.replace(SET, entry_stop_fraction="1"), "v")
