"""Webull instrument profile reads (`read_profiles`): the tradability check's profile rows.

Shapes: tests/fixtures/webull/instruments_stocks_profiles_list_mixed_types.json.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tickr.broker.webull import MalformedResponse, read_profiles

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "webull"


def iid(symbol: str) -> str:
    return f"9{len(symbol)}{symbol}"


def profile(symbol: str, sub_category: str | None = "COMMON_STOCK", instrument_id: str = ""):
    row = {"symbol": symbol, "instrument_id": instrument_id or iid(symbol),
           "category": "US_STOCK", "status": "OC"}
    if sub_category is not None:
        row["sub_category"] = sub_category
    return row


def recorded(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text("utf-8"))["body"]


def test_read_profiles_refuses_contradictions():
    with pytest.raises(MalformedResponse, match="twice"):
        read_profiles({"data": [profile("A"), profile("A", "ETF")]})
    with pytest.raises(MalformedResponse, match="instrument_id"):
        read_profiles({"data": [{"symbol": "A", "sub_category": "COMMON_STOCK"}]})


def test_recorded_profiles_types_and_multi_row_symbol():
    profiles = read_profiles(recorded("instruments_stocks_profiles_list_mixed_types.json"))
    by_symbol: dict[str, list[str | None]] = {}
    for p in profiles.values():
        by_symbol.setdefault(p.symbol, []).append(p.security_type)
    assert by_symbol == {"AAPL": ["COMMON_STOCK"], "BABA": ["COMMON_STOCK"],
                         "TSM": ["COMMON_STOCK"], "SPY": ["ETF"], "GRABW": ["WARRANT"],
                         "SOUNW": ["WARRANT"], "OPENW": ["WARRANT", "WARRANT"]}
    assert {"950176123", "951011795"} <= set(profiles)


def test_profiles_keep_the_short_and_margin_fields_of_the_recorded_rows():
    profiles = read_profiles(recorded("instruments_stocks_profiles_list_mixed_types.json"))
    aapl = next(p for p in profiles.values() if p.symbol == "AAPL")
    assert aapl.fields["shortable"] == "true" and aapl.fields["easy_to_borrow"] == "true"
    assert aapl.fields["margin_requirement_short"] == "0.5000000000"
    grabw = next(p for p in profiles.values() if p.symbol == "GRABW")
    assert grabw.fields["shortable"] == "false"
