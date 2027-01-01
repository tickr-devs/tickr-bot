"""A browser's name and system from its User-Agent, for texts a person reads (the device list, the
"started from" line of an account recovery). Self-reported and display only: nothing decides
access by it. The first rule that matches wins; versions are left out, since browsers freeze or
fake them."""

from __future__ import annotations

_BROWSERS = (("Edg/", "Edge"), ("Firefox/", "Firefox"), ("FxiOS/", "Firefox"),
             ("CriOS/", "Chrome"), ("Chrome/", "Chrome"), ("Safari/", "Safari"))
_SYSTEMS = (("iPhone", "iOS"), ("iPad", "iPadOS"), ("Android", "Android"),
            ("Mac OS X", "macOS"), ("Windows", "Windows"), ("CrOS", "ChromeOS"),
            ("Linux", "Linux"))


def browser_and_system(user_agent: str | None) -> tuple[str | None, str | None]:
    """A known browser's and system's name, None for each that is not."""
    text = user_agent or ""
    return _first(text, _BROWSERS), _first(text, _SYSTEMS)


def _first(text: str, rules: tuple[tuple[str, str], ...]) -> str | None:
    return next((name for mark, name in rules if mark in text), None)
