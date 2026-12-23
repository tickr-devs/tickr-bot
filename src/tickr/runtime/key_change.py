"""The bot's side of a broker key change (docs/broker-keys.md), once per loop pass:

- it reports what the credentials worker needs to end the change (`broker/keyreport.py`);
- another key than its own is the committed one: it asks for its own restart as soon as the next
  start would load that key and it has no open trade and no live order. Until then it keeps
  protecting and selling on the key it holds, because the other may be for another account. How
  this process missed the key does not matter: it was committed after the start, or while the bot
  was starting, or the start got a key that was then never committed. It asks once for each pair of
  its own and the committed key, across restarts (the journal says which): a start that did not
  load the committed key would not load it the next time either;
- its key was taken out: it ends. Nothing may be sent any more, and the key should be in no
  process.

Nothing here refuses a send: the trading gate reads the key state itself. A report or a request
that cannot be written leaves the change pending, with entries closed; it is journaled once per
stretch of failures and tried again on the next pass.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from tickr.broker import keyhandover, keyreport
from tickr.engine.core import BrokerView, Engine
from tickr.runtime.restartrequest import RestartRequestRefused, request_path, write_request

KEY_CHANGE_FAILED = "key-change-failed"  # journal row: what could not be done
KEY_RESTART = "key-restart-requested"  # journal row: the key it ran, and the one it restarts for
NOT_LOADED = "KeyNotLoaded"  # that row's error: the restart did not bring the committed key
RESTART_CAUSE = "broker-key"  # the restart request's cause (one word)


class KeyChange:
    """`folder`: where the worker reads reports; None: no key is entered on the site and nothing
    here acts. `account_chosen`: whether the traded account is in the latest list of the key."""

    def __init__(self, engine: Engine, folder: Path | None, account_chosen: Callable[[], bool],
                 now: Callable[[], datetime]) -> None:
        config = engine.config
        self._engine = engine
        self._folder = folder
        self._state_file = (config.root / config.run.data_dir
                            / config.environment.credential_state_file)
        self._chosen = account_chosen
        self._now = now
        running = os.environ.get(config.environment.generation_variable, "")
        self._running = int(running) if running.isascii() and running.isdigit() else 0
        self._handover = Path(config.broker_keys.handover_dir)
        self._variable = config.environment.generation_variable
        # The committed keys earlier runs with this key restarted for; empty without site keys.
        self._tried = frozenset() if folder is None else frozenset(
            row.body["generation"] for row in engine.store.journal(KEY_RESTART)
            if row.body["running"] == self._running)
        self._asked: int | None = None  # the committed key this run asked its restart for
        self._issued: int | None = None  # the latest change seen
        self._seen_with: BrokerView | None = None  # the broker read before it was seen
        self._failing: set[str] = set()

    def step(self) -> bool:
        """One pass. True: the key was taken out, so the bot ends."""
        if self._folder is None:
            return False
        view, issued = self._engine.broker_view, self._numbers("issued")
        if issued != self._issued:
            self._issued, self._seen_with = issued, view
        read_since = view is not None and view is not self._seen_with
        report = keyreport.KeyReport(
            self._engine.config.environment_name, self._running, self._chosen(), issued or 0,
            bool(issued) and read_since and self._flat(view), self._now())
        self._try("report", lambda: keyreport.write(self._folder, report))
        committed = self._numbers("generation")
        if committed == 0:
            return self._running != 0
        if committed not in (None, self._running, self._asked):
            self._move_to(committed)
        return False

    def _move_to(self, committed: int) -> None:
        """Restart for the committed key, unless something is held or it cannot be loaded yet."""
        if committed in self._tried:
            self._failed("restart", NOT_LOADED)
        elif not self._engine.trades() and not self._engine.live_orders() \
                and keyhandover.handed(self._handover, self._engine.config.environment_name,
                                       self._variable) == committed:
            self._restart(committed)

    def _restart(self, generation: int) -> None:
        if not self._try("restart request", lambda: write_request(
                request_path(self._engine.config), self._now().astimezone(UTC), RESTART_CAUSE)):
            return
        self._asked = generation
        with self._engine.store.transaction():
            self._engine.store.append(KEY_RESTART, {
                "running": self._running, "generation": generation}, run_id=self._engine.run_id)

    def _flat(self, view: BrokerView | None) -> bool:
        """Everything counts, the owner's own trades too: without the key nobody here could
        read or protect any of it. `live_orders` adds the orders whose outcome is unknown."""
        return (view is not None and not any(p.quantity != 0 for p in view.positions)
                and not view.open_orders and not self._engine.live_orders())

    def _numbers(self, name: str) -> int | None:
        """`generation` or `issued` of the key state; None when it cannot be read, which here
        means wait: the trading gate is closed then."""
        try:
            value = json.loads(self._state_file.read_text("utf-8"))[name]
        except (OSError, ValueError, TypeError, KeyError):
            return None
        return value if type(value) is int else None

    def _try(self, what: str, write: Callable[[], None]) -> bool:
        try:
            write()
        except (OSError, RestartRequestRefused) as exc:
            self._failed(what, type(exc).__name__)
            return False
        self._failing.discard(what)
        return True

    def _failed(self, what: str, error: str) -> None:
        """Journaled once per stretch of failures."""
        if what not in self._failing:
            with self._engine.store.transaction():
                self._engine.store.append(KEY_CHANGE_FAILED, {"what": what, "error": error},
                                          run_id=self._engine.run_id)
        self._failing.add(what)
