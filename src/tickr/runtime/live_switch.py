"""The bot's side of the Live switch (docs/live-control.md), once per loop pass:

- Live was turned on for another environment than the one this process runs: entries stop, and
  once nothing of this one is open the bot names that environment in `[live] environment_file` and
  asks for its restart, which loads it. The watchdog and the API follow by themselves;
- in that environment it tells the switch what authority it trades under, so a changed key or money
  limit stops entries at once, not at the next order;
- Live winds down: entries stop, stops and exits go on. Once a broker read begun after the last
  send shows nothing of the bot's open, the switch is off and the bot goes back to `[run]
  environment` the same way.

`gate` is what entries ask instead of `trading_gate()`: the same, then what the switch says. It
refuses no order by itself; the fence in the broker adapter does (live/fence.py).

Each environment has its own database, so `keep_pause` brings the operator's pause of new entries
along at the start in another one.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime

from tickr.api.contract import write_atomic
from tickr.broker.base import Refused
from tickr.config import Config, GateResult, trading_gate
from tickr.engine.core import BrokerView, Engine, Fence
from tickr.live.control import Flat, LiveRefused, State, Store, StoreUnusable, Switch, Winding
from tickr.live.fence import LiveFence
from tickr.runtime.restartrequest import RestartRequestRefused, request_path, write_request
from tickr.store import Store as Database

MOVED = "environment-moved"  # journal row: from, to; the restart that loads it was asked for
MOVE_FAILED = "environment-move-failed"  # journal row: what could not be written or read
RESTART_CAUSE = "live-switch"  # the restart request's cause (one word)
PAUSE_KEPT = "pause-kept"  # journal row: the environment before, and whether entries are paused
PAUSE_UNKNOWN = "whether new entries were paused before could not be read"  # the pause's cause

STARTING = "live trading starts once no paper trade is open"
TURNING_OFF = "live trading is being turned off"
LIMITS_CHANGED = "a money limit changed: live trading waits for the owner's confirmation"
OFF = "live trading is off"
UNREADABLE = "the live trading switch is unreadable"


def live_environments(config: Config) -> tuple[str, ...]:
    """The environments Live can be turned on for: each needs the owner's authorization and a
    broker key entered on the site."""
    return tuple(name for name, env in config.environments.items()
                 if env.requires_owner_authorization and env.trading_enabled
                 and env.credential_state_file)


def open_store(config: Config) -> Store:
    folder = config.root / config.run.data_dir
    folder.mkdir(parents=True, exist_ok=True)
    return Store(folder / config.live.store_file)


def keep_pause(config: Config, database: Database) -> None:
    """Before a run is recorded in `database`, the one of `config`'s environment: when the last run
    was in another environment, the operator's entry-stop is here what it was there, on or off.
    One that cannot be read stops entries until the operator resumes them."""
    paused: tuple[str, str, float] | None
    try:
        last = _last_run(database)
        before, paused = None, None
        for name, environment in config.environments.items():
            path = config.root / config.run.data_dir / environment.runs_database_file
            if name == config.environment_name or not path.exists():
                continue
            other = Database.open_readonly(path)
            try:
                started = _last_run(other)
                if started > last:
                    last, before, paused = started, name, _pause(other)
            finally:
                other.close()
        if before is None:
            return
    except sqlite3.Error:
        if _pause(database) is not None:
            return
        at = database.stamp()
        before, paused = None, (PAUSE_UNKNOWN, at, datetime.fromisoformat(at).timestamp())
    with database.transaction():
        database.execute("DELETE FROM fences WHERE name = ?", (str(Fence.ENTRY_STOP),))
        if paused is not None:
            database.execute("INSERT INTO fences(name, cause, set_at, set_at_epoch) "
                             "VALUES (?, ?, ?, ?)", (str(Fence.ENTRY_STOP), *paused))
        database.append(PAUSE_KEPT, {"from": before, "paused": paused is not None})


def _last_run(database: Database) -> str:
    """When the last run started (UTC ISO, which sorts by time); "" before the first."""
    return database.query("SELECT max(started_at) AS at FROM runs")[0]["at"] or ""


def _pause(database: Database) -> tuple[str, str, float] | None:
    rows = database.query("SELECT cause, set_at, set_at_epoch FROM fences WHERE name = ?",
                          (str(Fence.ENTRY_STOP),))
    return (rows[0]["cause"], rows[0]["set_at"], rows[0]["set_at_epoch"]) if rows else None


class LiveSwitch:
    """`fence`: the adapter's, in an environment that has one. `store`: None opens it at the first
    pass that needs it."""

    def __init__(self, engine: Engine, store: Store | None, fence: LiveFence | None,
                 now: Callable[[], datetime]) -> None:
        self._engine = engine
        self._config = engine.config
        self._store = store
        self._fence = fence
        self._now = now
        self._block: str | None = None  # why entries wait, beside the trading gate
        self._view: BrokerView | None = None  # the broker read of the last pass
        self._passed_at: datetime | None = None  # when the last pass was
        self._read_from: datetime | None = None  # `_view` was read after this
        self._moved = False  # the restart was asked for: once per run
        self._failing: set[str] = set()

    @classmethod
    def of(cls, engine: Engine, fence: LiveFence | None,
           now: Callable[[], datetime]) -> LiveSwitch:
        """Where Live trades, a store that cannot be opened refuses the start (StoreUnusable).
        Elsewhere the bot runs without it and opens it at a later pass."""
        return cls(engine, None if fence is None else open_store(engine.config), fence, now)

    def start(self) -> None:
        """This process is the environment's sender from now on."""
        if self._fence is not None:
            self._fence.begin()
            self.step()

    def gate(self) -> GateResult:
        gate = trading_gate(self._config)
        if gate.open and self._block is not None:
            return GateResult(False, self._block)
        return gate

    def adopt(self, config: Config) -> None:
        """The running bot took tightened limits: the fence compares those from now on."""
        if self._fence is not None:
            self._fence.config = config

    def step(self) -> None:
        if self._fence is None and not live_environments(self._config):
            return
        at = self._now()
        view = self._engine.broker_view
        if view is not self._view:
            self._view, self._read_from = view, self._passed_at
        self._passed_at = at
        self._try("switch", self._live if self._fence is not None else self._home)

    def _home(self) -> None:
        """No environment of the switch runs: move to the one Live was turned on for. Entries stay
        stopped once the restart was asked for, and until every switch was read as off."""
        if self._moved:
            return
        if self._store is None:
            self._store = open_store(self._config)
        for name in live_environments(self._config):
            if self._store.switch(name).state is not State.OFF:
                self._block = STARTING
                self._move(name)
                return
        self._block = None

    def _live(self) -> None:
        self._block = UNREADABLE  # until the switch is read
        switch = self._switch()
        if switch.state is State.WINDING_DOWN and switch.winding is not Winding.LIMITS:
            switch = self._finish(switch)
        self._block = {
            State.ON: None, State.OFF: OFF,
            State.WINDING_DOWN: (LIMITS_CHANGED if switch.winding is Winding.LIMITS
                                 else TURNING_OFF)}[switch.state]
        if switch.state is State.OFF:
            self._move(self._config.default_environment)

    def _switch(self) -> Switch:
        try:
            authority = self._fence.authority()
        except Refused:  # no key was ever read: nothing to compare, and nothing is sent
            return self._store.switch(self._config.environment_name)
        return self._store.authority_changed(authority)

    def _finish(self, switch: Switch) -> Switch:
        if self._view is None or self._read_from is None or self._open():
            return switch
        orders = self._config.orders
        own = (orders.client_order_id_prefix, orders.probe_client_order_id_prefix)
        if any(o.client_order_id.startswith(own) for o in self._view.open_orders):
            return switch
        try:
            digest = self._fence.authority().account_digest
            return self._store.finish_off(self._config.environment_name,
                                          Flat(digest, self._read_from))
        except (Refused, LiveRefused):
            return switch  # a send is not settled, or was made after that read: the next one

    def _open(self) -> bool:
        return bool(self._engine.trades() or self._engine.live_orders())

    def _move(self, environment: str) -> None:
        config = self._config
        if environment == config.environment_name or self._moved or self._open():
            return
        path = config.root / config.run.data_dir / config.live.environment_file
        if environment == config.default_environment:
            path.unlink(missing_ok=True)
        else:
            write_atomic(path, environment + "\n")
        write_request(request_path(config), self._now().astimezone(UTC), RESTART_CAUSE)
        self._moved = True
        self._journal(MOVED, {"from": config.environment_name, "to": environment})

    def _try(self, what: str, act: Callable[[], object]) -> None:
        """A failure is journaled once per stretch and tried again on the next pass."""
        try:
            act()
        except (sqlite3.Error, OSError, RestartRequestRefused, StoreUnusable) as exc:
            if what not in self._failing:
                self._journal(MOVE_FAILED, {"what": what, "error": type(exc).__name__})
            self._failing.add(what)
        else:
            self._failing.discard(what)

    def _journal(self, kind: str, body: dict[str, object]) -> None:
        with self._engine.store.transaction():
            self._engine.store.append(kind, body, run_id=self._engine.run_id)
