"""Tradability check (backlog T8): off by default; when on, each state the broker adapter reads
refuses with its own cause, and anything unknown refuses as unknown. Every Tradability here is
SYNTHETIC (made up for the test); the Webull words are read in tests/broker."""

from __future__ import annotations

from dataclasses import replace

import pytest

from tickr.api.contract import RefusalCode, refusal_of
from tickr.risk.admission import CHECKS, admit, refusal_before_broker_reads
from tickr.risk.causes import AdmissionCause as C
from tickr.types import Tradability
from tickr.types import TradabilityState as S

from .conftest import CONFIG, inputs, limits


def on():
    return replace(limits(), tradability_check=True)


def synthetic(**changes) -> Tradability:
    return replace(Tradability("ABCD", S.OPEN), **changes)


def test_shipped_config_has_the_check_off_and_admits_without_a_read():
    assert CONFIG.risk.tradability_check_enabled is False
    assert limits().tradability_check is False
    assert admit(inputs(), limits()).ok  # no tradability read at all


def test_on_with_a_tradable_answer_admits():
    assert admit(inputs(tradability=synthetic()), on()).ok


@pytest.mark.parametrize("answer, cause", [
    (synthetic(state=S.CLOSE_ONLY, detail="why"), C.INSTRUMENT_CLOSE_ONLY),
    (synthetic(state=S.DENIED), C.INSTRUMENT_DENIED),
    (synthetic(state=S.HALTED), C.INSTRUMENT_HALTED),
    (synthetic(state=S.NOT_TRADABLE, detail="profile status XX"), C.INSTRUMENT_NOT_TRADABLE),
    (None, C.TRADABILITY_UNKNOWN),
    (synthetic(state=S.UNKNOWN, detail="BrokerReadFailed: x"), C.TRADABILITY_UNKNOWN),
    (synthetic(symbol="OTHER"), C.TRADABILITY_UNKNOWN),
])
def test_on_refuses_with_one_typed_cause(answer, cause):
    result = admit(inputs(tradability=answer), on())
    assert not result.ok and result.cause is cause


@pytest.mark.parametrize("answer, cause", [
    (synthetic(state=S.CLOSE_ONLY, detail="why"), C.INSTRUMENT_CLOSE_ONLY),
    (synthetic(state=S.DENIED), C.INSTRUMENT_DENIED),
    (synthetic(state=S.HALTED), C.INSTRUMENT_HALTED),
    (synthetic(state=S.NOT_TRADABLE, detail="profile status XX"), C.INSTRUMENT_NOT_TRADABLE),
    (synthetic(state=S.UNKNOWN, detail="trade_policy 'NEW'"), C.TRADABILITY_UNKNOWN),
    (None, C.TRADABILITY_UNKNOWN),
])
def test_the_api_reads_every_tradability_refusal(answer, cause):
    result = admit(inputs(tradability=answer), on())
    refusal = refusal_of(f"{result.cause}: {result.detail}")
    assert refusal.code is RefusalCode(cause) and refusal.message


def test_check_7_refuses_when_the_tradability_reads_do_not_fit():
    starved = inputs(tradability_budget_available=False, tradability=synthetic())
    result = admit(starved, on())
    assert result.cause is C.TRADABILITY_BUDGET_UNAVAILABLE
    assert refusal_before_broker_reads(starved, on()) == result  # before any read is made
    assert admit(starved, limits()).ok  # the check off: the reads are not needed


def test_close_only_detail_carries_the_forbid_reason():
    result = admit(inputs(tradability=synthetic(state=S.CLOSE_ONLY, detail="r")), on())
    assert result.detail == "ABCD is close only (r)"


def test_it_runs_after_the_budget_and_before_the_buying_power():
    names = [c.__name__ for c in CHECKS]
    assert names[-3:] == ["_check_budget", "_check_tradability", "_check_buying_power"]
    # An earlier refusal wins, and the desk reads nothing for it.
    refused = inputs(entry_budget_available=False, tradability=None)
    assert admit(refused, on()).cause is C.ENTRY_BUDGET_UNAVAILABLE
    assert refusal_before_broker_reads(inputs(tradability=None), on()) is None
