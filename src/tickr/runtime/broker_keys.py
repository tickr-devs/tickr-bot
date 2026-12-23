"""The broker keys per environment (broker-v1, docs/api.md "Broker keys and live trading").

The bot holds the credentials, the API does not, so the bot writes what clients may see of them:
the last four characters of each environment's app key, the traded account masked, and whether
the running environment's reads succeed. Never a key, a secret or an account id.

- The running environment's key is `working` while the reads of the key's account list succeed
  (`checked_at` is the latest), `checking` before the first and while they fail. A key the
  broker refuses at the start never gets here: the preflight refuses the start.
- Another environment's key is only known to be set: `checking`, never checked.
- An environment without all of its credential variables is disconnected (`active` null).
- `live_ready` also needs the traded account in the latest list, and no chosen account missing.
- With a `credential_state_file` (keys entered on the site) nothing is written and an earlier
  file is removed: such a key's generation and pending change are not shown yet, and this
  document would call it an env-file key.

A display file: nothing decides on it, and a failed write never ends the loop.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from tickr.api import contract as api
from tickr.config import trading_gate
from tickr.engine.core import Engine
from tickr.runtime.account import AccountReads

# Journal row: one per stretch of failed broker file writes.
BROKER_WRITE_FAILED = "broker-write-failed"
# In front of the last four characters of an account number; alone while the number is unknown.
MASK = "\u2022\u2022\u2022\u2022"
ENV_FILE_GENERATION = 0  # a key from the env file: none was ever activated from the site


class BrokerKeys:
    """`endings`: the last four characters of each configured environment's app key, null where
    its credential variables are not all set; None writes no file (the demo, tools)."""

    def __init__(self, engine: Engine, reads: AccountReads | None, path: Path | None,
                 endings: Mapping[str, str | None] | None,
                 chosen_missing: Callable[[], bool]) -> None:
        self._engine = engine
        self._config = engine.config
        self._reads = reads
        self._path = path
        self._endings = endings
        self._chosen_missing = chosen_missing  # the operator's chosen account is not listed
        self._entered = any(e.credential_state_file for e in engine.config.environments.values())
        self._written: api.BrokerV1 | None = None
        self._failing = False

    def _active(self, name: str, last4: str) -> api.BrokerKeyV1:
        checking = api.BrokerKeyState.CHECKING
        if name != self._config.environment_name or self._reads is None:
            return api.BrokerKeyV1(last4, MASK, ENV_FILE_GENERATION, None, checking, None)
        snapshot = self._reads.snapshot()
        number = next((a.number_last4 for a in snapshot.accounts or () if a.in_use), None)
        working = snapshot.accounts_read_at is not None and not snapshot.accounts_failing
        return api.BrokerKeyV1(
            last4, MASK + (number or ""), ENV_FILE_GENERATION, snapshot.accounts_read_at,
            api.BrokerKeyState.WORKING if working else checking, None)

    def account_chosen(self) -> bool:
        """The traded account is in the latest list the key read."""
        accounts = None if self._reads is None else self._reads.snapshot().accounts
        return any(a.in_use for a in accounts or ()) and not self._chosen_missing()

    def document(self, endings: Mapping[str, str | None]) -> api.BrokerV1:
        rows = []
        for name, env in self._config.environments.items():
            last4 = endings.get(name)
            active = None if last4 is None else self._active(name, last4)
            real = env.requires_owner_authorization
            loaded = name == self._config.environment_name
            ready = (active is not None and active.state is api.BrokerKeyState.WORKING
                     and self.account_chosen())
            rows.append(api.BrokerEnvironmentV1(
                name, real, active, None, ready if real else None,
                (loaded and trading_gate(self._config).open) if real else None))
        return api.BrokerV1(tuple(rows))

    def write(self) -> None:
        """Write broker-v1 when what it says changed (a new read of the account list moves
        `checked_at`)."""
        if self._path is None or self._endings is None:
            return
        document = None if self._entered else self.document(self._endings)
        if document is not None and document == self._written:
            return
        try:
            if document is None:
                self._path.unlink(missing_ok=True)
            else:
                api.write_broker(self._path, document)
        except OSError as exc:
            if not self._failing:
                with self._engine.store.transaction():
                    self._engine.store.append(BROKER_WRITE_FAILED, {
                        "error": type(exc).__name__, "detail": str(exc)},
                        run_id=self._engine.run_id)
            self._failing = True
            return
        self._failing = False
        self._written = document
