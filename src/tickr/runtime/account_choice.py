"""The broker account the operator chooses in the app (docs/api.md, "Broker account").

The broker key may reach several accounts. The display reads list them (runtime/account.py,
`Balances.accounts`); this module writes that list as broker-accounts-v1 with whether a choice
is accepted now, and carries out a choose-account command:

- refused unless the environment trades without the owner's authorization (an authorized
  environment's account changes with its key), the list was read, the bot is not stopping, and
  the bot has no open trade (no position or working order of its own on the old account);
- refused unless the account is listed in the latest read and is one the bot trades;
- the choice file (broker/choice.py) then names it, and the bot asks for its own restart
  (runtime/restartrequest.py): the adapter names the chosen account from the next start, so
  nothing read or decided on the old account carries over. Until the restart no new entry goes
  out (fence `account-changing`). A restart request that cannot be written puts the old choice
  back and refuses the command.

At each start the runtime fences entries (`broker-account`) when the chosen account was not
listed (a reset paper account gets a new id, or the key no longer reaches it): the operator
chooses again. If the bot then holds an open trade or a live order, it is on the chosen account,
which the requests can no longer name: the start is refused (`AccountChoiceRefused`), never
carried on against the configured account.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from tickr.api import contract as api
from tickr.broker.base import AccountChoice, AccountChooser
from tickr.broker.choice import ChoiceUnreadable, read_choice, restore_choice, write_choice
from tickr.config import Config
from tickr.engine.core import Engine, Fence
from tickr.runtime.account import AccountReads
from tickr.runtime.restartrequest import RestartRequestRefused, request_path, write_request

# Journal rows: one per stretch of failed broker-accounts writes; one per applied choice.
ACCOUNTS_WRITE_FAILED = "broker-accounts-write-failed"
ACCOUNT_CHOSEN = "account-chosen"
RESTART_CAUSE = "account-chosen"  # the restart request's cause (one word)

CHOSEN_MISSING = ("the chosen {broker} account is not listed for this key: no new entry until "
                  "an account is chosen in the app")
CHANGE_PENDING = ("the {broker} account changes at the restart its choice asked for: no new "
                  "entry until then")
AUTHORIZED = ("this environment trades under the owner's authorization, which names its key "
              "and account: the account changes with the key")
NOT_READ = "the broker's account list has not been read yet"
STOPPING = "the bot is stopping"
TRADES_OPEN = ("the bot has {trades} open trade(s) and {orders} live order(s): choose another "
               "account once it is flat")
MISSING_WITH_TRADES = ("the chosen {broker} account is not listed for this key while the bot "
                       "holds {trades} open trade(s) and {orders} live order(s) on it: not "
                       "started, so nothing of them is read or sent on another account")
NOT_LISTED = "the account is not in the latest read of the broker's account list"
NOT_TRADABLE = "the bot does not trade this kind of account ({label})"
CHOICE_NOT_WRITTEN = "the choice could not be recorded ({error})"
RESTART_REFUSED = "the restart that applies the choice could not be asked for ({cause})"


class AccountChoiceRefused(RuntimeError):
    """The bot may not start: its open trades are on a chosen account the key no longer
    lists, and the configured account it would fall back to is another."""


class AccountChoices:
    def __init__(self, config: Config, engine: Engine, reads: AccountReads | None,
                 path: Path | None, now: Callable[[], datetime]) -> None:
        self._config = config
        self._engine = engine
        self._reads = reads
        self._path = path
        self._now = now
        self._broker = engine.broker.capabilities.name
        try:
            self._chosen = read_choice(config)
        except ChoiceUnreadable:
            self._chosen = None  # the adapter refused the start on it; tools read no choice
        chooser = engine.broker
        self._missing = isinstance(chooser, AccountChooser) and chooser.chosen_missing
        if self._missing:
            trades, orders = len(engine.trades()), len(engine.live_orders())
            if trades or orders:
                raise AccountChoiceRefused(MISSING_WITH_TRADES.format(
                    broker=self._broker, trades=trades, orders=orders))
        self.changing = False  # a choice waits for the restart that applies it
        self._written: tuple[object, ...] | None = None
        self._failing = False

    def start(self) -> None:
        """At the start: fence entries while the chosen account is not the one traded; a
        choice made before this start is applied now, so its fence ends."""
        self._engine.account_fence(Fence.BROKER_ACCOUNT, CHOSEN_MISSING.format(
            broker=self._broker) if self._missing else None)
        self._engine.account_fence(Fence.ACCOUNT_CHANGING, None)

    def chosen_missing(self) -> bool:
        """The operator's chosen account is not in the key's list: entries are fenced."""
        return self._missing

    def _accounts(self) -> tuple[tuple[AccountChoice, ...] | None, datetime | None]:
        if self._reads is None:
            return None, None
        snapshot = self._reads.snapshot()
        return snapshot.accounts, snapshot.accounts_read_at

    def block(self, stopping: bool) -> tuple[api.AccountSwitchBlock, str] | None:
        """Why a choose-account command would be refused now, whatever account it names."""
        if self._config.environment.requires_owner_authorization:
            return api.AccountSwitchBlock.AUTHORIZED_ENVIRONMENT, AUTHORIZED
        if stopping or self.changing:
            return api.AccountSwitchBlock.STOPPING, STOPPING
        if self._accounts()[0] is None:
            return api.AccountSwitchBlock.LIST_NOT_READ, NOT_READ
        trades, orders = len(self._engine.trades()), len(self._engine.live_orders())
        if trades or orders:
            return api.AccountSwitchBlock.TRADES_OPEN, TRADES_OPEN.format(trades=trades,
                                                                         orders=orders)
        return None

    def document(self, stopping: bool) -> api.BrokerAccountsV1:
        accounts, read_at = self._accounts()
        block = self.block(stopping)
        return api.BrokerAccountsV1(
            written_at=self._now(), read_at=read_at,
            accounts=tuple(api.BrokerAccount(a.handle, a.label, a.number_last4, a.tradable,
                                             a.in_use, a.handle == self._chosen)
                           for a in accounts or ()),
            chosen_missing=self._missing,
            switch_blocked=None if block is None else block[0],
            switch_blocked_cause=None if block is None else block[1])

    def write(self, stopping: bool) -> None:
        """Write broker-accounts-v1 when what it says changed (a new list read, another
        answer to "may the account change", another choice). A display file: a failed write
        is journaled once per stretch and never ends the loop."""
        if self._path is None or self._reads is None:
            return
        document = self.document(stopping)
        state = (document.read_at, document.accounts, document.chosen_missing,
                 document.switch_blocked, document.switch_blocked_cause)
        if state == self._written:
            return
        try:
            api.write_broker_accounts(self._path, document)
        except OSError as exc:
            if not self._failing:
                with self._engine.store.transaction():
                    self._engine.store.append(ACCOUNTS_WRITE_FAILED, {
                        "error": type(exc).__name__, "detail": str(exc)},
                        run_id=self._engine.run_id)
            self._failing = True
            return
        self._failing = False
        self._written = state

    def choose(self, handle: str | None, stopping: bool) -> str | None:
        """Carry out choose-account; the refusal's cause, or None when done."""
        block = self.block(stopping)
        if block is not None:
            return block[1]
        accounts, _ = self._accounts()
        row = next((a for a in accounts or () if a.handle == handle), None)
        if row is None or handle is None:
            return NOT_LISTED
        if not row.tradable:
            return NOT_TRADABLE.format(label=row.label)
        previous = self._chosen
        try:
            write_choice(self._config, handle)
        except OSError as exc:
            return CHOICE_NOT_WRITTEN.format(error=type(exc).__name__)
        if row.in_use:
            # The requests already name it: recorded for the next start, nothing to restart.
            self._chosen, self._missing = handle, False
            self._engine.account_fence(Fence.BROKER_ACCOUNT, None)
            self._journal(restart=False)
            return None
        # No entry on the old account from here on, before the restart is asked for.
        self._engine.account_fence(Fence.ACCOUNT_CHANGING,
                                   CHANGE_PENDING.format(broker=self._broker))
        try:
            write_request(request_path(self._config), self._now().astimezone(UTC),
                          RESTART_CAUSE)
        except RestartRequestRefused as exc:
            try:
                restore_choice(self._config, previous)
            except OSError as error:
                # The next start trades the new choice: the fence stays, so nothing opens on
                # the old account meanwhile.
                self._chosen, self.changing = handle, True
                return (RESTART_REFUSED.format(cause=exc.cause) + "; the old choice could "
                        f"not be put back ({type(error).__name__}), so it applies at the next "
                        "start and no new entry goes out until then")
            self._engine.account_fence(Fence.ACCOUNT_CHANGING, None)
            return RESTART_REFUSED.format(cause=exc.cause)
        self._chosen, self.changing = handle, True
        self._journal(restart=True)
        return None

    def _journal(self, restart: bool) -> None:
        with self._engine.store.transaction():
            self._engine.store.append(ACCOUNT_CHOSEN, {"restart": restart},
                                      run_id=self._engine.run_id)
