"""The admission fence as the broker adapter uses it: `admitting` around every trading request of
an environment that requires owner authorization (docs/live-control.md). It asks `dispatch.admit`
right before the request is sent, and settles the admission from the broker's answer, or from a
later Detail read when the answer was lost.

What it raises is what the engine already knows: `Refused` (not sent, and its cause), `RateLimited`
(not sent, tried again next step: the store or the broker read it needs did not answer) and
`OutcomeUnknown` (this very order was sent before: Detail decides).
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal

from tickr.broker.base import (
    BrokerError,
    OrderNotFound,
    OutcomeUnknown,
    RateLimited,
    Refused,
)
from tickr.config import (
    Config,
    CredentialState,
    authorization_revision,
    config_digests,
    credential_state,
    protective_key,
    trading_gate,
)
from tickr.live import dispatch
from tickr.live.control import Authority, Store
from tickr.live.dispatch import Holding, Kind, NotAdmitted, Operation, Refusal, Role
from tickr.types import OrderDetail, OrderRequest, OrderType, Position, Side

log = logging.getLogger(__name__)

# Refusals a newer read of the broker may lift.
_READ_AGAIN = frozenset({Refusal.UNKNOWN_HOLDING, Refusal.OVER_HOLDING, Refusal.NOT_OWN})


def role_of(request: OrderRequest) -> Role:
    """The bot is long only: a buy opens, a sell protects (a stop) or closes."""
    if request.side is Side.BUY:
        return Role.ENTRY
    return Role.STOP if request.order_type is OrderType.STOP_LOSS else Role.CLOSE


class LiveFence:
    def __init__(self, store: Store, config: Config, clock: Callable[[], datetime],
                 absent_after: timedelta) -> None:
        self._store = store
        self.config = config  # replaced when the running bot adopts a tightened limit
        self._environment = config.environment_name
        self._clock = clock
        # How long a request may still be on its way after its admission: only a read begun later
        # proves that a lost one never arrived or that a lost change will not come.
        self._absent_after = absent_after
        self._key: CredentialState | None = None  # the broker key this process runs
        self._epoch: int | None = None  # None: this process sends nothing (`start`)
        self._begun = False  # the bot asked to be the sender (`begin`)
        self._read: tuple[datetime, list[Position], list[OrderDetail]] | None = None
        self._unsettled: set[str] = set()  # answered, but the store did not take it yet

    def begin(self) -> None:
        """`start` before the bot's first broker read, so that its reads settle what an earlier
        process left open. A store that does not answer is asked again at the next Detail read
        and at the first send."""
        self._begun = True
        try:
            self.start()
        except (sqlite3.Error, OSError) as exc:
            log.warning("live control store unavailable at the start (%s)", type(exc).__name__)

    def start(self) -> int:
        """Become the environment's one sender; the older one can admit nothing more. Called by
        the bot at its start and by a command at its first send, both under the bot's lock, so the
        older sender is gone. A process that only reads never calls it."""
        if self._epoch is None:
            self._store.prune(self._clock() - timedelta(days=self.config.live.record_keep_days))
            self._epoch = self._store.start_sender(self._environment)
        return self._epoch

    def authority(self) -> Authority:
        """What this process may trade under now. The key is the one it runs: while a change is
        under way it still protects the positions that key opened."""
        owner, account_digest, generation = self._running_key()
        return Authority(
            self._environment, owner, account_digest, generation,
            config_digests(self.config).limits,
            authorization_revision(self.config, self.config.environment),
            pending=not trading_gate(self.config).open)

    def _running_key(self) -> tuple[str, str, int]:
        """Owner, account digest and generation of the broker key this process runs. A process
        started while a change is under way cannot read them from the key state; when Live was
        turned on for the generation it runs, the switch names them."""
        environment = self.config.environment
        found = credential_state(self.config, environment)
        if isinstance(found, CredentialState):
            self._key = found
        if self._key is not None:
            return self._key.owner, self._key.account_digest, self._key.generation
        armed = self._store.switch(self._environment)
        running = protective_key(self.config, environment)
        if running is None or running != armed.generation:
            raise Refused(Refusal.UNKNOWN_AUTHORITY.value)
        return armed.owner, armed.account_digest, running

    @contextmanager
    def admitting(self, kind: Kind, client_order_id: str, request: OrderRequest | None,
                  read: Callable[[], tuple[list[Position], list[OrderDetail]]]) -> Iterator[None]:
        """Admit one request, let the caller send it, settle it from what the caller raises.
        `request`: the order of a place. `read`: the broker's positions and open orders, asked
        only when the switch is not on and the last read is too old."""
        try:
            op, epoch = self._admit(kind, client_order_id, request, read)
        except (sqlite3.Error, OSError) as exc:
            log.warning("live control store unavailable (%s): %s not sent", type(exc).__name__,
                        kind)
            raise RateLimited(f"live control store unavailable ({type(exc).__name__})") from None
        try:
            yield
        except OutcomeUnknown:
            raise  # a later Detail read settles it (`seen`, `absent`)
        except BrokerError:
            self._settle(op, epoch)
            raise
        self._settle(op, epoch)

    def _admit(self, kind: Kind, client_order_id: str, request: OrderRequest | None,
               read: Callable[[], tuple[list[Position], list[OrderDetail]]],
               ) -> tuple[str, int]:
        epoch = self.start()
        self._settle_waiting(epoch)
        op = self._operation(kind, client_order_id, request)
        authority = self.authority()
        oldest = self._clock() - timedelta(seconds=self.config.live.holding_max_age_seconds)
        if self._read is not None and self._read[0] < oldest:
            self._read = None
        for fresh in (False, True):
            if fresh:
                began = self._clock()
                try:
                    positions, orders = read()
                except BrokerError as exc:
                    raise RateLimited(f"the holding was not read ({type(exc).__name__})") from None
                self._read = (began, positions, orders)
            try:
                dispatch.admit(self._store, op, authority, epoch, self._holding(op.symbol),
                               self._clock())
            except dispatch.AlreadyAdmitted:
                raise OutcomeUnknown(f"{op.op_id} was sent before") from None
            except NotAdmitted as exc:
                if not fresh and exc.refusal in _READ_AGAIN:
                    continue
                log.warning("live fence refused %s %s: %s", kind, op.role, exc.refusal)
                raise Refused(exc.refusal.value) from None
            return op.op_id, epoch
        raise AssertionError("unreachable")

    def _operation(self, kind: Kind, client_order_id: str,
                   request: OrderRequest | None) -> Operation:
        if request is not None:
            return Operation(f"{kind}:{client_order_id}:0", kind, role_of(request),
                             request.symbol, client_order_id, 0, request.quantity)
        known = dispatch.placed(self._store, self._environment, client_order_id)
        if known is None:
            raise Refused(Refusal.NOT_OWN.value)
        cancel = kind is Kind.CANCEL
        # The engine cancels a stop or a close only as the recorded first step of its exit.
        return Operation(f"{kind}:{client_order_id}:{known.next_version}", kind, known.role,
                         known.symbol, client_order_id, known.next_version,
                         Decimal(0) if cancel else known.quantity, staged=cancel)

    def _holding(self, symbol: str) -> Holding | None:
        """The last read, for one symbol. The held quantity is the account's: it bounds what the
        bot may sell, and the engine's own records bound it further to the bot's shares."""
        if self._read is None:
            return None
        began, positions, orders = self._read
        known = self.config.orders
        prefixes = (known.client_order_id_prefix, known.probe_client_order_id_prefix)
        own = [o for o in orders if o.symbol == symbol and o.client_order_id.startswith(prefixes)]
        sells = [o for o in own if o.side is Side.SELL]
        return Holding(
            symbol, sum((p.quantity for p in positions if p.symbol == symbol), Decimal(0)), began,
            stops={o.client_order_id: o.quantity - o.filled_quantity for o in sells
                   if o.order_type is OrderType.STOP_LOSS},
            closes={o.client_order_id: o.quantity - o.filled_quantity for o in sells
                    if o.order_type is not OrderType.STOP_LOSS},
            entries=frozenset(o.client_order_id for o in own if o.side is Side.BUY))

    # --- outcomes -----------------------------------------------------------------------------

    def _settle(self, op_id: str, epoch: int) -> None:
        """Never raises: the request is answered, and the engine must record that answer. What
        the store does not take now is settled before the next send, and keeps Live from
        finishing its wind-down until then."""
        try:
            dispatch.resolve(self._store, self._environment, op_id, epoch, self._clock())
            self._unsettled.discard(op_id)
        except (sqlite3.Error, OSError, NotAdmitted) as exc:
            log.warning("live fence: outcome of %s not recorded (%s)", op_id, type(exc).__name__)
            self._unsettled.add(op_id)

    def _settle_waiting(self, epoch: int) -> None:
        for op_id in sorted(self._unsettled):
            self._settle(op_id, epoch)

    @contextmanager
    def reading(self, client_order_id: str) -> Iterator[list[OrderDetail]]:
        """Around one Detail read (the caller appends what it read): settles a send whose answer
        was lost. A place is proven by its order, or by its absence once it could no longer be on
        its way; a change by a finished order, or by any read that late."""
        began = self._clock()
        found: list[OrderDetail] = []
        try:
            yield found
        except OrderNotFound:
            self._prove(client_order_id, began, None)
            raise
        if found:
            self._prove(client_order_id, began, found[0])

    def _prove(self, client_order_id: str, began: datetime, detail: OrderDetail | None) -> None:
        if self._epoch is None and self._begun:
            self.begin()  # the store did not answer at the start
        if self._epoch is None:
            return  # a reader settles nothing
        try:
            waiting = dispatch.unresolved_of(self._store, self._environment, client_order_id, began)
            if not waiting:
                return
            late = {op_id for op_id, _ in dispatch.unresolved_of(
                self._store, self._environment, client_order_id, began - self._absent_after)}
        except (sqlite3.Error, OSError) as exc:
            log.warning("live fence: a lost answer is not settled yet (%s)", type(exc).__name__)
            return
        for op_id, kind in waiting:
            if op_id in late or (detail is not None and (kind is Kind.PLACE
                                                         or detail.state.terminal)):
                self._settle(op_id, self._epoch)
