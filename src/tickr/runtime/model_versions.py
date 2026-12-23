"""Which open trades another version than the running model opened.

A position is decided by the rules it was opened under (`tickr.model.rules`), or by none: another
version's exit level says nothing about it. Every trade is stored with the settings version it was
opened under, and its contents name both bundles and their manifest hashes (`settings_version`).
`others` compares that with what runs, on every call, so it holds from the first pass after a start
and ends by itself when the last such trade is closed. An open trade is one with a position or with
an entry that may still fill.

The evaluator (`runtime.model_evaluation`) then asks no exit for such a trade and takes no new
entry; its stop and the flatten are the platform's and stay."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from tickr.engine.core import OPEN_TRADE_STATES
from tickr.store import Store, marks

CHANGED = "model_version_changed"  # another model version, or a strategy, opened it
UNKNOWN = "model_version_unknown"  # stored without a version: a manual trade among them
WORDS = {CHANGED: "opened by another version or a strategy",
         UNKNOWN: "no version recorded, as for a manual trade"}  # for the owner


class ModelVersions:
    """See the module docstring. `running`: what decides now (`settings_version.model_part`)."""

    def __init__(self, store: Store, running: Mapping[str, Any]) -> None:
        self.store = store
        self.running = running
        self._causes: dict[str, str | None] = {}  # settings version -> cause, None: the same

    @classmethod
    def of(cls, store: Store, version: str) -> ModelVersions:
        """`running`: the model part of the settings version the run started with."""
        ((contents,),) = store.query(
            "SELECT contents FROM settings_versions WHERE settings_version = ?", (version,))
        return cls(store, json.loads(contents)["model"])

    def others(self) -> dict[str, str]:
        """symbol -> cause, for each open trade the running version did not open."""
        found = {}
        for symbol, version in self.store.query(
                f"SELECT symbol, settings_version FROM trades "
                f"WHERE state IN ({marks(OPEN_TRADE_STATES)}) ORDER BY symbol",
                OPEN_TRADE_STATES):
            cause = UNKNOWN if version is None else self._cause(version)
            if cause is not None:
                found[symbol] = cause
        return found

    def _cause(self, version: str) -> str | None:
        if version not in self._causes:
            rows = self.store.query(
                "SELECT contents FROM settings_versions WHERE settings_version = ?", (version,))
            if not rows:
                return UNKNOWN  # not kept: its record may still come
            same = json.loads(rows[0][0])["model"] == self.running
            self._causes[version] = None if same else CHANGED
        return self._causes[version]
