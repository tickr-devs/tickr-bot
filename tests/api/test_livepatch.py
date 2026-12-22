"""What changed between two documents (api/livepatch.py), read back the way an app applies it."""

from __future__ import annotations

import json
import random

import pytest

from tickr.api.livepatch import difference


def applied(old, change):
    """The document `change` turns `old` into (docs/api.md "Live socket", "Patches")."""
    if change is None:
        return old
    if "set" in change:
        return change["set"]
    if "keys" in change:
        new = {key: value for key, value in old.items() if key not in change.get("gone", ())}
        return new | {key: applied(old.get(key), part) for key, part in change["keys"].items()}
    new = []
    for part in change["items"]:
        if isinstance(part, dict):
            new += part["add"]
        elif isinstance(part[1], dict):
            new.append(applied(old[part[0]], part[1]))
        else:
            assert part[0] + part[1] <= len(old)
            new += old[part[0]:part[0] + part[1]]
    return new


def row(symbol, price, **more):
    return {"symbol": symbol, "price": price, "checks": [{"rule": "spread", "value": "1"}], **more}


def test_equal_documents_have_no_change():
    assert difference({"rows": [row("A", "1")]}, {"rows": [row("A", "1")]}) is None


def test_one_price_in_a_long_list_costs_one_part():
    old = {"day": "2026-11-16", "rows": [row(f"S{n}", "1.00") for n in range(100)]}
    new = json.loads(json.dumps(old))
    new["rows"][40]["price"] = "1.01"
    assert difference(old, new) == {"keys": {"rows": {"items": [
        [0, 40], [40, {"keys": {"price": {"set": "1.01"}}}], [41, 59]]}}}


def test_a_row_put_first_or_moved_leaves_the_others_as_they_are():
    a, b, c, d = (row(name, "1") for name in "ABCD")
    assert difference([a, b, c], [d, a, b, c]) == {"items": [{"add": [d]}, [0, 3]]}
    assert difference([a, b, c], [c, a, b]) == {"items": [[2, 1], [0, 2]]}
    assert difference([a, b, c], [a, c]) == {"items": [[0, 1], [2, 1]]}


def test_a_key_lost_or_new_and_an_emptied_list():
    change = difference({"a": 1, "b": [1]}, {"b": [], "c": None})
    assert change == {"keys": {"b": {"items": []}, "c": {"set": None}}, "gone": ["a"]}
    assert applied({"a": 1, "b": [1]}, change) == {"b": [], "c": None}


@pytest.mark.parametrize(("old", "new"), [
    ([1, 1, 2], [1, 1, 2, 3]), ([1, 1, 2], [2]), ([[1], [2]], [[0], [1], [2]]),
    ([{"a": [1]}, {"a": [1]}], [{"a": [1]}, {"a": [2]}]), ([{}], [{}, {}]), ([], [1, 1]),
    ([1, 1], []), ({"a": {"b": 1}}, {"a": [1]}), ({"a": None}, {"a": {"b": 1}}),
])
def test_items_without_an_identity_of_their_own_are_compared_by_position(old, new):
    assert applied(old, difference(old, new)) == new


def test_any_two_documents_come_back_whole():
    rng = random.Random(7)

    def value(depth):
        kind = rng.randrange(6 if depth else 3)
        if kind < 3:
            return rng.choice([None, 0, 1, 2, "", "a", "b", "1.00"])
        if kind == 3:
            return {key: value(depth - 1) for key in rng.sample("abcd", rng.randrange(4))}
        if kind == 4:
            names = rng.sample(range(8), rng.randrange(7))
            return [{"id": name, "v": value(depth - 1)} for name in names]
        return [value(depth - 1) for _ in range(rng.randrange(5))]

    for _ in range(3000):
        old, new = value(3), value(3)
        change = json.loads(json.dumps(difference(old, new)))
        assert applied(old, change) == new, (old, new, change)
