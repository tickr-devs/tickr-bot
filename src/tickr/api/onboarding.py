"""Per-account onboarding marks (GET /account/onboarding, POST /account/onboarding/tour-seen).

The first-run tour is shown once per account, not once per browser or device: the site and every
app read when the account finished or skipped it and set that time once. The mark is display
state, never access: it lives in the bot API's own data directory, keyed by the account id the
caller's sign-in carries, and never in the sign-in store.

File: {"tour_seen_at": {"<account id>": "<UTC time>"}}, written atomically, owner-only. A second
mark keeps the first time. An unreadable file is refused (the route answers 503), never treated
as empty: rewriting it would forget every other account's mark.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from tickr.api import contract
from tickr.api.contract import BotSetupV1, OnboardingV1

TOUR_SEEN = "tour_seen_at"


class OnboardingFileError(ValueError):
    """The onboarding file exists but is not the shape above."""


def load(path: Path) -> dict[str, datetime]:
    """Every account's tour time; empty when the file does not exist yet."""
    try:
        text = path.read_text("utf-8")
    except FileNotFoundError:
        return {}
    except UnicodeDecodeError as exc:
        raise OnboardingFileError("not UTF-8") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise OnboardingFileError("not JSON") from exc
    if not isinstance(data, dict) or set(data) != {TOUR_SEEN} or not isinstance(
            data[TOUR_SEEN], dict):
        raise OnboardingFileError(f'expected {{"{TOUR_SEEN}": {{...}}}}')
    marks = {}
    for account, at in data[TOUR_SEEN].items():
        if not isinstance(at, str):
            raise OnboardingFileError("a time is not text")
        try:
            marks[account] = contract.parse_time(at)
        except contract.ContractError as exc:
            raise OnboardingFileError("a time is not a contract time") from exc
    return marks


def render(marks: dict[str, datetime]) -> str:
    return json.dumps({TOUR_SEEN: {a: contract.format_time(t) for a, t in sorted(marks.items())}},
                      indent=2) + "\n"


def marked(marks: dict[str, datetime], account: str, now: datetime) -> dict[str, datetime] | None:
    """The marks with `account`'s tour seen at `now`; None when it already has a time (kept)."""
    if account in marks:
        return None
    return {**marks, account: now}


def document(marks: dict[str, datetime], account: str,
             setup: BotSetupV1 | None = None) -> OnboardingV1:
    return OnboardingV1(tour_seen_at=marks.get(account), setup=setup)
