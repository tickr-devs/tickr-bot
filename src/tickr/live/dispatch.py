"""The admission fence: every broker send of an environment that requires owner authorization
is admitted in the control store, in one transaction with the switch, before it may be handed
to the transport. Off takes the same lock, so each send is wholly before Off (admitted, and then
resolved on the original account like any other) or after it (refused if it opens risk).

An admission is one logical operation: place, amend or cancel of one client order id, with an
operation version (a stop is placed, amended more than once and cancelled under one id). The
same operation is never admitted twice: a redelivery gets `AlreadyAdmitted`, and its outcome is
read from the broker, never sent again.

In winding_down, and in off once Live has been on (a fill that arrived late), only reducing
operations on the bot's own holdings are admitted, and their sell
quantities are reserved together: working stops, working closes and every admitted sell whose
outcome is not resolved, against the freshly reconciled bot-owned quantity.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from tickr.live.control import Authority, State, Store

ZERO = Decimal(0)


class Kind(StrEnum):
    PLACE = "place"
    AMEND = "amend"
    CANCEL = "cancel"


class Role(StrEnum):
    ENTRY = "entry"  # opens or adds to a position (a bracket's parent included)
    STOP = "stop"  # protective sell stop of a bot-owned position
    CLOSE = "close"  # closing sell of a bot-owned position


class AdmissionState(StrEnum):
    ADMITTED = "admitted"  # recorded, may be on its way to the broker
    RESOLVED = "resolved"  # its broker outcome is known (accepted, rejected or absent)


class Refusal(StrEnum):
    """Why a send was not admitted: one recorded cause each."""

    LIVE_OFF = "live_off"  # the switch is off: no opening send, and none at all before Live was on
    ENTRIES_STOPPED = "entries_stopped"  # winding_down: opening sends are refused
    # Another owner, account or key than Live was turned on for. A changed money limit or
    # authorization is `entries_stopped`.
    AUTHORITY_CHANGED = "authority_changed"
    UNKNOWN_AUTHORITY = "authority_unknown"  # not known which broker key this process runs
    OLD_SENDER = "old_sender"  # this process's epoch is not the current one
    UNKNOWN_HOLDING = "exposure_unknown"  # no fresh reconciliation to size a reducing send
    OVER_HOLDING = "over_reconciled_quantity"  # the sells would exceed the bot-owned balance
    NOT_STAGED = "not_a_staged_step"  # a stop or close cancel outside the engine's own step
    NOT_OWN = "not_a_bot_order"  # the target is not a working order of the bot


class NotAdmitted(Exception):
    def __init__(self, refusal: Refusal) -> None:
        super().__init__(refusal.value)
        self.refusal = refusal


class AlreadyAdmitted(Exception):
    """This operation was admitted before: read its outcome from the broker, never resend."""


@dataclass(frozen=True)
class Operation:
    op_id: str  # one logical operation, stable across redelivery and restart
    kind: Kind
    role: Role
    symbol: str
    client_order_id: str  # the order placed, or the order amended or cancelled
    op_version: int  # 0 for a place; each amend or cancel of the same id takes the next
    quantity: Decimal  # shares the order will hold after this operation (0 for a cancel)
    staged: bool = False  # the engine's exit step recorded this cancel (stop before a close,
    # or a close being repriced) and waits for the broker before reusing its quantity


@dataclass(frozen=True)
class Holding:
    """The freshly reconciled bot-owned position in one symbol on the armed account, with the
    bot's working sell orders as the broker listed them (client order id -> open quantity)."""

    symbol: str
    held: Decimal
    read_at: datetime  # when the broker read this holding was built from completed
    stops: dict[str, Decimal] = field(default_factory=dict)
    closes: dict[str, Decimal] = field(default_factory=dict)
    entries: frozenset[str] = frozenset()  # the bot's working entry orders


def opening(op: Operation) -> bool:
    return op.role is Role.ENTRY and op.kind is not Kind.CANCEL


def admit(store: Store, op: Operation, authority: Authority, sender_epoch: int,
          holding: Holding | None, now: datetime) -> None:
    """Admit `op` or refuse it with one cause. The caller sends it only after this returns, and
    records the outcome with `resolve`."""
    refusal = None
    with store.transaction() as db:
        switch = Store.read_switch(db, authority.environment)
        if db.execute("SELECT 1 FROM admissions WHERE op_id = ? OR (client_order_id = ? AND "
                      "kind = ? AND op_version = ?)", (op.op_id, op.client_order_id,
                                                       op.kind.value, op.op_version)).fetchone():
            raise AlreadyAdmitted(op.op_id)
        armed = (switch.owner, switch.account_digest, switch.generation, switch.limits_digest,
                 switch.authorization_revision)
        now_authority = (authority.owner, authority.account_digest, authority.generation,
                         authority.limits_digest, authority.authorization_revision)
        if switch.state is State.ON and (authority.pending or armed != now_authority):
            # Any change of authority stops opening risk at once; this transaction commits it
            # even when the send itself is then refused.
            Store.advance(db, authority.environment, State.WINDING_DOWN)
        state = Store.read_switch(db, authority.environment).state
        if state is State.OFF and (opening(op) or switch.owner is None):
            refusal = Refusal.LIVE_OFF
        elif sender_epoch != switch.sender_epoch:
            refusal = Refusal.OLD_SENDER
        elif armed[:3] != now_authority[:3]:
            # The armed broker authority is gone: nothing is sent; broker stops stay as they are.
            refusal = Refusal.AUTHORITY_CHANGED
        elif state is State.WINDING_DOWN and opening(op):
            refusal = Refusal.ENTRIES_STOPPED
        elif state is not State.ON:
            refusal = _reducing(db, op, holding, authority.environment, switch.account_digest)
        if refusal is None:
            db.execute("INSERT INTO admissions VALUES "
                       "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (op.op_id, authority.environment,
                        Store.read_switch(db, authority.environment).revision, sender_epoch,
                        switch.account_digest, switch.generation, op.kind.value, op.role.value,
                        op.symbol, op.client_order_id, op.op_version, str(op.quantity),
                        int(opening(op)), AdmissionState.ADMITTED.value, now.isoformat(), None))
    if refusal is not None:
        raise NotAdmitted(refusal)


@dataclass(frozen=True)
class Placed:
    """An order the bot placed under this fence, as its admission recorded it."""

    role: Role
    symbol: str
    quantity: Decimal
    next_version: int  # of the next amend or cancel of it


def placed(store: Store, environment: str, client_order_id: str) -> Placed | None:
    """What the fence knows of an order to be amended or cancelled; None: never placed here."""
    with store.transaction() as db:
        rows = db.execute("SELECT kind, role, symbol, quantity, op_version FROM admissions WHERE "
                          "environment = ? AND client_order_id = ? ORDER BY op_version",
                          (environment, client_order_id)).fetchall()
    first = next((row for row in rows if row[0] == Kind.PLACE), None)
    if first is None:
        return None
    return Placed(Role(first[1]), first[2], Decimal(first[3]), rows[-1][4] + 1)


def unresolved_of(store: Store, environment: str, client_order_id: str,
                  before: datetime) -> list[tuple[str, Kind]]:
    """The operations on one order admitted before `before` whose outcome is not known yet."""
    with store.transaction() as db:
        rows = db.execute("SELECT op_id, kind, admitted_at FROM admissions WHERE environment = ? "
                          "AND client_order_id = ? AND state = ?",
                          (environment, client_order_id, AdmissionState.ADMITTED.value)).fetchall()
    return [(op_id, Kind(kind)) for op_id, kind, at in rows
            if datetime.fromisoformat(at) < before]


def _reducing(db, op: Operation, holding: Holding | None, environment: str,
              account_digest: str) -> Refusal | None:
    """Refuse a send outside `on` that is not a bounded reduction of the bot's own holding."""
    if holding is None or holding.symbol != op.symbol:
        return Refusal.UNKNOWN_HOLDING
    if op.role is Role.ENTRY:  # a cancel of the bot's own working entry, never of a stop
        protective = op.client_order_id in holding.stops or op.client_order_id in holding.closes
        if protective or op.client_order_id not in holding.entries:
            return Refusal.NOT_OWN
        return None
    working = holding.stops if op.role is Role.STOP else holding.closes
    if op.kind is Kind.CANCEL:
        if op.client_order_id not in working:
            return Refusal.NOT_OWN
        if not op.staged:
            return Refusal.NOT_STAGED
        return None
    if op.kind is Kind.AMEND and op.client_order_id not in working:
        return Refusal.NOT_OWN
    # A resolved sell is counted only through the holding, so the holding must have been read
    # after the last such resolution: an older read could still show the shares it sold.
    for (resolved_at,) in db.execute(
            "SELECT resolved_at FROM admissions WHERE environment = ? AND account_digest = ? "
            "AND symbol = ? AND state = ? AND role != ? AND kind != ?",
            (environment, account_digest, op.symbol, AdmissionState.RESOLVED.value,
             Role.ENTRY.value, Kind.CANCEL.value)).fetchall():
        if datetime.fromisoformat(resolved_at) >= holding.read_at:
            return Refusal.UNKNOWN_HOLDING
    # Every sell order counts once, at the largest quantity it may hold: the broker's listed
    # quantity, or that of an admitted place or amend whose outcome is unknown (an amend may
    # still land). The operation being admitted counts the same way for its own order. Cancels
    # free nothing until they are resolved and the broker no longer lists the order.
    reserved = {**holding.stops, **holding.closes}
    for coid, quantity in db.execute(
            "SELECT client_order_id, quantity FROM admissions WHERE environment = ? AND "
            "account_digest = ? AND symbol = ? AND state = ? AND role != ? AND kind != ?",
            (environment, account_digest, op.symbol, AdmissionState.ADMITTED.value,
             Role.ENTRY.value, Kind.CANCEL.value)).fetchall():
        reserved[coid] = max(reserved.get(coid, ZERO), Decimal(quantity))
    reserved[op.client_order_id] = max(reserved.get(op.client_order_id, ZERO), op.quantity)
    if sum(reserved.values(), ZERO) > holding.held:
        return Refusal.OVER_HOLDING
    return None


def resolve(store: Store, environment: str, op_id: str, sender_epoch: int,
            now: datetime) -> None:
    """The broker outcome of an admitted operation is known, read on its original account. Only
    its own sender may settle it while that sender can still transmit; anyone may once a newer
    sender epoch has started (the old sender is fenced and admits nothing more)."""
    with store.transaction() as db:
        row = db.execute("SELECT sender_epoch FROM admissions WHERE op_id = ? AND "
                         "environment = ?", (op_id, environment)).fetchone()
        current = Store.read_switch(db, environment).sender_epoch
        if row is None or (row[0] != sender_epoch and row[0] >= current):
            raise NotAdmitted(Refusal.OLD_SENDER)
        db.execute("UPDATE admissions SET state = ?, resolved_at = ? WHERE op_id = ?",
                   (AdmissionState.RESOLVED.value, now.isoformat(), op_id))


def unresolved(store: Store, environment: str) -> list[str]:
    with store.transaction() as db:
        return [row[0] for row in db.execute(
            "SELECT op_id FROM admissions WHERE environment = ? AND state = ? ORDER BY admitted_at",
            (environment, AdmissionState.ADMITTED.value)).fetchall()]
