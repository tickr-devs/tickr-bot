"""The user help (docs/help) covers every setting, reason and alert, in English and Spanish.

The reasons come from contract/codes.json, the list the apps read, so a new code fails here until
both languages explain it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tickr.risk.causes import ENGINE_REFUSED
from tickr.runtime.alerts import AlertKind
from tickr.settings_schema import PLATFORM, RECORDS, Cause

ROOT = Path(__file__).resolve().parents[1]
LANGUAGES = ("en", "es")
CODE = re.compile(r"`([^`]+)`")
CONTRACT = json.loads((ROOT / "contract" / "codes.json").read_text(encoding="utf-8"))

# The tables of each file, in order, joined by what they explain.
SETTINGS, SETTING_REFUSALS, NO_ENTRY, NOT_CONSIDERED, ALERTS = range(5)
NO_ENTRY_TABLES = 5
"""How many tables the section on why the bot is not buying has."""

EXPECTED = {
    SETTINGS: {record.key for record in RECORDS if record.owner == PLATFORM},
    SETTING_REFUSALS: {cause.value for cause in Cause},
    NO_ENTRY: {code for group in ("admission_causes", "entry_block_causes", "fence_kinds",
                                  "gate_reasons") for code in CONTRACT[group]} | {ENGINE_REFUSED},
    NOT_CONSIDERED: {code for group in ("discovery_causes", "not_reached_causes")
                     for code in CONTRACT[group]},
    ALERTS: {kind.value for kind in AlertKind},
}


def tables(language: str) -> list[list[list[str]]]:
    """Each table of the file as rows of cells, without its header and rule."""
    text = (ROOT / "docs" / "help" / f"{language}.md").read_text(encoding="utf-8")
    found: list[list[list[str]]] = []
    inside = False
    for line in text.splitlines():
        if not line.startswith("|"):
            inside = False
            continue
        if not inside:
            found.append([])
            inside = True
        found[-1].append([cell.strip() for cell in line.strip("|").split("|")])
    return [table[2:] for table in found]


def sections(language: str) -> dict[int, list[list[str]]]:
    settings, refusals, *rest = tables(language)
    no_entry, others = rest[:NO_ENTRY_TABLES], rest[NO_ENTRY_TABLES:]
    not_considered, alerts = others
    return {SETTINGS: settings, SETTING_REFUSALS: refusals, NO_ENTRY: sum(no_entry, []),
            NOT_CONSIDERED: not_considered, ALERTS: alerts}


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("section", EXPECTED)
def test_every_code_is_explained_once(language, section):
    listed = [code for row in sections(language)[section] for code in CODE.findall(row[0])]
    assert len(listed) == len(set(listed)), "a code is in two rows"
    assert set(listed) == EXPECTED[section]


@pytest.mark.parametrize("language", LANGUAGES)
def test_no_cell_is_empty(language):
    for rows in sections(language).values():
        assert all(cell for row in rows for cell in row)
        assert len({len(row) for row in rows}) == 1


def test_both_languages_have_the_same_rows():
    codes = {language: [row[0] for table in tables(language) for row in table]
             for language in LANGUAGES}
    assert codes["en"] == codes["es"]
