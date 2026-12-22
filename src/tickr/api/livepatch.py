"""What changed between two JSON documents, as one small JSON value (docs/api.md "Live socket",
"Patches"): the live socket sends it in a `patch` frame instead of a whole document again.

A change is one of three objects, and nests:

- `{"set": value}`: the value is replaced;
- `{"keys": {key: change}, "gone": [key, ...]}`: an object's keys that are new or changed, and
  those it lost (`gone` left out when none);
- `{"items": [part, ...]}`: an array, written anew from parts in order. `[from, count]` takes
  `count` items of the old array from index `from`; `[from, change]` takes the old item at `from`
  with that change; `{"add": [value, ...]}` puts new items.

Rows are followed by identity, not by position, so a row that moved or changed one price costs a
few characters and never shifts the rows after it: an object's identity is the value of its first
key (every row of the contract starts with its symbol, id, time or kind), and a plain value is
its own. An array whose items do not all have identities of their own is compared by position.

Values are compared with Python's `==`, which calls 1 and true equal: the contract gives every
key one JSON type (or null) and has no floats, so two such values never meet under one key.
"""

from __future__ import annotations

from itertools import count, takewhile
from typing import Any


def difference(old: Any, new: Any) -> dict[str, Any] | None:
    """The change that turns `old` into `new` (decoded JSON), or None when they are equal."""
    if old == new:
        return None
    if isinstance(old, dict) and isinstance(new, dict):
        return _keys(old, new)
    if isinstance(old, list) and isinstance(new, list):
        return {"items": _items(old, new)}
    return {"set": new}


def _keys(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    changed: dict[str, Any] = {}
    for key, value in new.items():
        change = difference(old[key], value) if key in old else {"set": value}
        if change is not None:
            changed[key] = change
    gone = [key for key in old if key not in new]
    return {"keys": changed, "gone": gone} if gone else {"keys": changed}


def _identity(item: Any) -> tuple[str, Any] | None:
    """What names `item` among its array's items, or None when nothing does."""
    if isinstance(item, dict):
        first = next(iter(item.items()), None)
        if first is None or isinstance(first[1], (dict, list)):
            return None
        return first
    return None if isinstance(item, list) else ("", item)


def _identities(items: list[Any]) -> dict[tuple[str, Any], int] | None:
    """Each item's index by its identity, or None when an item has none or two share one."""
    found = {name: index for index, item in enumerate(items)
             if (name := _identity(item)) is not None}
    return found if len(found) == len(items) else None


def _items(old: list[Any], new: list[Any]) -> list[Any]:
    held, named = _identities(old), _identities(new)
    if held is None or named is None:
        return _by_position(old, new)
    return _parts(old, [(held.get(name), item) for name, item in zip(named, new, strict=True)])


def _by_position(old: list[Any], new: list[Any]) -> list[Any]:
    """The items both arrays end with are taken from the old one's end, the others from the old
    item at the same index."""
    shared = min(len(old), len(new))
    tail = sum(1 for _ in takewhile(lambda n: old[-n] == new[-n], range(1, shared + 1)))
    if len(old) == len(new):
        tail = 0  # nothing moved: the same index says it all
    moved = len(old) - len(new)
    head = len(new) - tail
    return _parts(old, [(index + moved if index >= head
                         else index if index < len(old) - tail else None, item)
                        for index, item in zip(count(), new, strict=False)])


def _parts(old: list[Any], wanted: list[tuple[int | None, Any]]) -> list[Any]:
    """The parts of the new array: each item with the index of the old one it comes from."""
    parts: list[Any] = []
    run: list[int] | None = None  # the open [from, count] part
    added: list[Any] | None = None  # the open {"add": [...]} part
    for index, item in wanted:
        if index is None:
            if added is None:
                added = []
                parts.append({"add": added})
            added.append(item)
            run = None
            continue
        added = None
        change = difference(old[index], item)
        if change is not None:
            parts.append([index, change])
            run = None
        elif run is not None and run[0] + run[1] == index:
            run[1] += 1
        else:
            run = [index, 1]
            parts.append(run)
    return parts
