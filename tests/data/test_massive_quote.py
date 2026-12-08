"""The probe commands' one-off Massive quote (`data.massive_quote`), against a fake opener."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from decimal import Decimal as D

import pytest
from baseline import load_baseline

from tickr.data.base import MarketDataError
from tickr.data.massive_quote import MassiveLastQuote

CFG = load_baseline()
NOW = datetime(2026, 11, 18, 15, 0, tzinfo=UTC)
T_NS = 1_795_000_000_123_456_789  # a SIP time in nanoseconds


class Answer(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def source(*bodies, seen=None):
    answers = list(bodies)

    def opener(request, timeout):
        if seen is not None:
            seen.append((request.full_url, request.get_header("Authorization")))
        return Answer(json.dumps(answers.pop(0)).encode())

    return MassiveLastQuote(CFG, opener, now=lambda: NOW)


def nbbo(**overrides):
    row = {"p": 10.0, "P": 10.02, "s": 3, "S": 2, "t": T_NS}
    row.update(overrides)
    return {"status": "OK", "results": row}


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv(CFG.massive.api_key_variable, "key-canary")


def test_one_request_per_symbol_with_the_key_in_the_header_only():
    seen = []
    quotes = source(nbbo(), nbbo(p=5, P=5.01), seen=seen).snapshot(["AAA", "BBB", "AAA"])
    assert [q.symbol for q in quotes] == ["AAA", "BBB"]  # a repeated symbol is read once
    first = quotes[0]
    assert (first.bid, first.ask, first.bid_size, first.ask_size) == (
        D("10.0"), D("10.02"), D(3), D(2))
    assert first.provider_time == datetime.fromtimestamp(T_NS / 10**9, UTC)
    assert first.receipt_time == NOW
    m = CFG.massive
    assert [url for url, _ in seen] == [f"https://{m.api_host}{m.last_quote_path}AAA",
                                        f"https://{m.api_host}{m.last_quote_path}BBB"]
    assert all("key-canary" not in url and header == "Bearer key-canary"
               for url, header in seen)


@pytest.mark.parametrize(("body", "cause"), [
    (nbbo(p=0), "no two-sided book"),
    (nbbo(P=0), "no two-sided book"),
    (nbbo(p=10.03, P=10.02), "crossed book"),
    (nbbo(s=None), "no s"),
    (nbbo(S="x"), "S not a number"),
    (nbbo(p="NaN"), "p not a number"),
    (nbbo(t=None), "no time"),
    (nbbo(t=True), "no time"),
    ({"status": "OK"}, "no results"),
    (["not", "an", "object"], "no results"),
])
def test_an_unusable_answer_is_refused_never_filled_in(body, cause):
    with pytest.raises(MarketDataError, match=cause):
        source(body).snapshot(["AAA"])


def test_a_missing_key_refuses_before_any_request(monkeypatch):
    monkeypatch.delenv(CFG.massive.api_key_variable)
    seen = []
    with pytest.raises(Exception, match=CFG.massive.api_key_variable):
        source(nbbo(), seen=seen).snapshot(["AAA"])
    assert seen == []
