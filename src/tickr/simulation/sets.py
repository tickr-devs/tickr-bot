"""The sets of rules a person saved, in one JSON file on the server, so every device has them.

`{"format": ..., "sets": [{"id", "title", "about", "from_ai", "saved_at", "rules"}, ...]}`, oldest
first. The built-in sets (`config/simulation-rules.toml`) are not in it and cannot be changed. A
file that cannot be read is refused and never replaced: it holds the person's work.

A set whose rules no longer fit the limits stays in the file and is told apart (`rules` None), so a
changed limit never loses one.
"""

from __future__ import annotations

import json
import threading
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from tickr.simulation.errors import SimulationRefused
from tickr.simulation.files import write_whole
from tickr.simulation.rules import RuleBook, Rules, parse_rules, rules_as_mapping
from tickr.simulation.settings import RunSettings

FORMAT = "tickr-simulation-sets-v1"
KINDS = {"id": str, "title": str, "about": str, "from_ai": bool, "saved_at": str, "rules": dict}
# Inside an emoji: joins it from several (`isprintable` is false for it), asks for its colour form,
# makes a key of a digit, and the five skin tones.
JOINER, COLOUR, KEY = "\u200d", "\ufe0f", "\u20e3"
SKINS = "".join(chr(0x1F3FB + n) for n in range(5))


def _emoji(char: str) -> bool:
    return bool(char) and unicodedata.category(char) == "So"


def _shown(text: str) -> bool:
    """Whether a person sees every character. The two that are never seen themselves may stand only
    where they belong: elsewhere two titles would look the same."""
    for at, char in enumerate(text):
        after = text[at + 1:at + 2]
        if char == JOINER:
            if not (_emoji(text[:at].rstrip(COLOUR + SKINS)[-1:]) and _emoji(after)):
                return False
        elif char == COLOUR and not (_emoji(text[at - 1:at]) or after == KEY):
            return False
    return text.replace(JOINER, "").isprintable()


@dataclass(frozen=True)
class SavedSet:
    id: str
    title: str
    about: str
    from_ai: bool
    saved_at: datetime
    rules: Rules | None
    """None when the stored rules are outside today's limits."""


def _whole(raw: Any) -> bool:
    return isinstance(raw, dict) and set(raw) == set(KINDS) \
        and all(type(raw[name]) is kind for name, kind in KINDS.items())


class SavedSets:
    """One instance per file in a process: its lock orders the changes."""

    def __init__(self, path: Path, book: RuleBook, settings: RunSettings) -> None:
        self.path, self.book, self.settings = path, book, settings
        self._lock = threading.Lock()

    def _raw(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text("utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            raise SimulationRefused("sets_unreadable", type(exc).__name__) from exc
        sets = data.get("sets") if isinstance(data, dict) else None
        if not isinstance(sets, list) or data.get("format") != FORMAT \
                or not all(map(_whole, sets)):
            raise SimulationRefused("sets_unreadable", "format")
        return sets

    def _set(self, raw: dict[str, Any]) -> SavedSet:
        try:
            rules = parse_rules(raw["rules"], self.book)
        except SimulationRefused:
            rules = None
        try:
            return SavedSet(raw["id"], raw["title"], raw["about"], raw["from_ai"],
                            datetime.fromisoformat(raw["saved_at"]), rules)
        except ValueError as exc:
            raise SimulationRefused("sets_unreadable", "saved_at") from exc

    def all(self) -> list[SavedSet]:
        return [self._set(raw) for raw in self._raw()]

    def _text(self, name: str, text: str, most: int, empty: bool) -> str:
        clean = " ".join(text.split())
        if not clean and not empty:
            raise SimulationRefused("set_invalid", f"{name}: empty")
        if len(clean) > most:
            raise SimulationRefused("set_invalid", f"{name}: up to {most} characters")
        if not _shown(clean):
            raise SimulationRefused("set_invalid", f"{name}: a character that cannot be shown")
        return clean

    def save(self, title: str, about: str, rules: Rules, now: datetime,
             from_ai: bool = False, set_id: str | None = None,
             seen: datetime | None = None) -> SavedSet:
        """Adds a set, or replaces the one named by `set_id`, if it is still the one saved at
        `seen`: a change made on another device meanwhile is never lost."""
        s = self.settings
        title = self._text("title", title, s.title_characters, empty=False)
        about = self._text("about", about, s.about_characters, empty=True)
        with self._lock:
            sets = self._raw()
            at = next((i for i, x in enumerate(sets) if x["id"] == set_id), None)
            if set_id is not None and at is None:
                raise SimulationRefused("set_missing")
            if at is not None and self._set(sets[at]).saved_at != seen:
                raise SimulationRefused("set_changed")
            taken = {x.title for x in self.book.sets} | {
                x["title"] for i, x in enumerate(sets) if i != at}
            if title in taken:
                raise SimulationRefused("set_title_taken")
            if at is None and len(sets) >= s.saved_sets:
                raise SimulationRefused("sets_full", f"{s.saved_sets} sets")
            raw = {"id": set_id or uuid.uuid4().hex, "title": title, "about": about,
                   "from_ai": from_ai, "saved_at": now.isoformat(),
                   "rules": rules_as_mapping(rules, self.book)}
            self._write([*sets, raw] if at is None else [*sets[:at], raw, *sets[at + 1:]])
            return self._set(raw)

    def delete(self, set_id: str) -> None:
        with self._lock:
            sets = self._raw()
            left = [s for s in sets if s["id"] != set_id]
            if len(left) == len(sets):
                raise SimulationRefused("set_missing")
            self._write(left)

    def _write(self, sets: list[dict[str, Any]]) -> None:
        text = json.dumps({"format": FORMAT, "sets": sets}, indent=1, ensure_ascii=False)
        write_whole(self.path, (text + "\n").encode("utf-8"))
