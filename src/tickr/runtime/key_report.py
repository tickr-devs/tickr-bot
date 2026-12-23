"""The bot's side of a broker key change (docs/broker-keys.md): on every loop pass it writes what
the credentials worker needs to end the change (`broker/keyreport.py`).

Nothing here trades or refuses: the trading gate reads the key state itself. A report that cannot
be written only leaves the change pending, with entries closed, and is journaled once per
stretch of failures.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from tickr.broker import keyreport
from tickr.engine.core import BrokerView, Engine

KEY_REPORT_FAILED = "key-report-failed"  # journal row
NO_CHANGE = 0  # the state file was not read, or no key was ever given out


class KeyReporter:
    """`folder`: where the worker reads reports; None writes none (no key is entered on the
    site). `account_chosen`: whether the traded account is in the latest list of the key."""

    def __init__(self, engine: Engine, folder: Path | None, state_file: Path,
                 account_chosen: Callable[[], bool], now: Callable[[], datetime]) -> None:
        self._engine = engine
        self._folder = folder
        self._state_file = state_file
        self._chosen = account_chosen
        self._now = now
        self._issued = NO_CHANGE
        self._seen_with: BrokerView | None = None  # the broker read before `_issued` was seen
        self._failing = False
        running = os.environ.get(engine.config.environment.generation_variable, "")
        self._generation = int(running) if running.isascii() and running.isdigit() else 0

    def write(self) -> None:
        if self._folder is None:
            return
        view = self._engine.broker_view
        issued = self._change()
        if issued != self._issued:
            self._issued, self._seen_with = issued, view
        read_since = view is not None and view is not self._seen_with
        report = keyreport.KeyReport(
            self._engine.config.environment_name, self._generation, self._chosen(), issued,
            issued != NO_CHANGE and read_since and self._flat(view), self._now())
        try:
            keyreport.write(self._folder, report)
        except OSError as exc:
            if not self._failing:
                with self._engine.store.transaction():
                    self._engine.store.append(KEY_REPORT_FAILED, {"error": type(exc).__name__},
                                              run_id=self._engine.run_id)
            self._failing = True
            return
        self._failing = False

    def _flat(self, view: BrokerView | None) -> bool:
        """Everything counts, the owner's own trades too: without the key nobody here could
        read or protect any of it. `live_orders` adds the orders whose outcome is unknown."""
        return (view is not None and not any(p.quantity != 0 for p in view.positions)
                and not view.open_orders and not self._engine.live_orders())

    def _change(self) -> int:
        """The number of the latest change, as the key state gives it out."""
        try:
            issued = json.loads(self._state_file.read_text("utf-8"))["issued"]
        except (OSError, ValueError, TypeError, KeyError):
            return NO_CHANGE
        return issued if type(issued) is int else NO_CHANGE
