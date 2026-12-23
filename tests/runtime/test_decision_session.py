"""Which session the active strategy decides in (runtime.screeners.decision_session)."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

import pytest

from tickr import config
from tickr.calendar import NEW_YORK, SessionCalendar
from tickr.data.base import ScreenerSession
from tickr.runtime.screeners import decision_session
from tickr.strategy.base import MODEL_STRATEGY

ROOT = Path(__file__).resolve().parents[2]
CFG = config.load(ROOT / "config" / "bot.toml")
CALENDAR = SessionCalendar.load((ROOT / CFG.session.calendar_file).parent)
MONDAY = CALENDAR.day(date(2026, 11, 16))


def at(hh: int, mm: int) -> datetime:
    return datetime(2026, 11, 16, hh, mm, tzinfo=NEW_YORK)


def test_the_shipped_strategy_decides_in_every_enabled_window_from_its_open():
    assert decision_session(MONDAY, at(4, 0), CFG) == (ScreenerSession.PRE, at(4, 0))
    assert decision_session(MONDAY, at(9, 30), CFG) == (ScreenerSession.REGULAR, at(9, 30))
    assert decision_session(MONDAY, at(16, 0), CFG) == (ScreenerSession.POST, at(16, 0))
    assert decision_session(MONDAY, at(3, 59), CFG) is None
    assert decision_session(MONDAY, at(20, 0), CFG) is None


def test_a_strategy_not_listed_for_extended_hours_decides_in_the_regular_session_only():
    unlisted = replace(CFG, strategy=replace(CFG.strategy, extended_hours_strategies=()))
    assert decision_session(MONDAY, at(5, 0), unlisted) is None
    assert decision_session(MONDAY, at(17, 0), unlisted) is None
    assert decision_session(MONDAY, at(10, 0), unlisted) == (ScreenerSession.REGULAR, at(9, 30))


@pytest.mark.parametrize("listed", [True, False])
def test_while_the_model_decides_its_own_listing_counts(listed):
    names = (MODEL_STRATEGY,) if listed else (CFG.strategy.active,)
    on = replace(CFG, model=replace(CFG.model, enabled=True),
                 strategy=replace(CFG.strategy, extended_hours_strategies=names))
    assert decision_session(MONDAY, at(5, 0), on) == (
        (ScreenerSession.PRE, at(4, 0)) if listed else None)


def test_a_disabled_window_is_never_decided_in():
    off = replace(CFG, session=replace(CFG.session, premarket_enabled=False))
    assert decision_session(MONDAY, at(5, 0), off) is None
    assert decision_session(MONDAY, at(17, 0), off) == (ScreenerSession.POST, at(16, 0))
