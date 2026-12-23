"""GET /broker (broker-v1): the bot's own file, and for an environment whose keys are entered on
the site what the credentials worker's key state says (docs/broker-keys.md).

The key state is the truth about which key is connected and what change is under way, and it can
be read while no bot runs; the bot's file adds what only a running bot knows, whether its reads
with the key succeed. So the row of such an environment is put together here, on every request.

Display only: nothing is decided on it. A key state that cannot be read is an error, never an
older picture.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import replace
from pathlib import Path

from tickr.api.contract import (
    BrokerChangeKind,
    BrokerChangeState,
    BrokerChangeV1,
    BrokerEnvironmentV1,
    BrokerKeyState,
    BrokerKeyV1,
    BrokerV1,
    LiveState,
    parse_time,
)
from tickr.api.livetrading import LiveTrading, View
from tickr.broker.keystate import KeyState, KeyStateRefused, Record


def without_bot(states: Mapping[str, Path], real_money: Collection[str]) -> BrokerV1:
    """The rows of the environments in `states` where no bot wrote its file yet: it cannot start
    before the first key is connected. What an env file holds only a bot knows, so other
    environments have no row. Raises KeyStateRefused."""
    rows = []
    for name in states:
        off = False if name in real_money else None
        rows.append(BrokerEnvironmentV1(name, name in real_money, None, None, off, off))
    return with_entered_keys(BrokerV1(tuple(rows)), states)


def with_live(shown: BrokerV1, switch: LiveTrading | None) -> BrokerV1:
    """`shown` with where the live trading switch stands (api/livetrading.py), which the API
    knows also while no bot runs. Raises like `LiveTrading.view`."""
    if switch is None:
        return shown
    return replace(shown, environments=tuple(
        _with_view(row, switch.view(row.environment))
        if row.environment in switch.environments else row for row in shown.environments))


def _with_view(row: BrokerEnvironmentV1, view: View) -> BrokerEnvironmentV1:
    return replace(row, live_ready=view.ready, live_state=view.state,
                   live_on=view.state in (LiveState.ON, LiveState.LIMITS_CHANGED),
                   limits_to_confirm=view.limits_to_confirm)


def with_entered_keys(written: BrokerV1, states: Mapping[str, Path]) -> BrokerV1:
    """`written` with the rows of the environments in `states` (name to key state file) as the
    key state has them. Raises KeyStateRefused."""
    return replace(written, environments=tuple(
        _row(row, _read(states[row.environment], row.environment))
        if row.environment in states else row for row in written.environments))


def _read(path: Path, environment: str) -> Record:
    record = KeyState(path, environment).read()
    if record.pending is not None and record.pending not in set(BrokerChangeKind):
        raise KeyStateRefused("the key state names an unknown change")
    return record


def _row(row: BrokerEnvironmentV1, record: Record) -> BrokerEnvironmentV1:
    runs = (row.active is not None and record.generation != 0
            and row.active.generation == record.generation)  # the bot was started with it
    settled = runs and record.pending is None
    return replace(row, active=_active(row.active, record, runs), change=_change(record, runs),
                   live_ready=row.live_ready if settled or not row.real_money else False,
                   live_on=row.live_on if settled or not row.real_money else False)


def _active(shown: BrokerKeyV1 | None, record: Record, runs: bool) -> BrokerKeyV1 | None:
    if record.generation == 0:
        return None
    if runs and shown is not None:
        return replace(shown, account_label=record.account_label or "",
                       account_digest=record.account_digest)
    if record.pending == BrokerChangeKind.REPLACE and record.generation == record.issued:
        # The committed key is the new one. What still protects positions is the key the bot was
        # started with, if that one was entered here too.
        return shown if shown is not None and shown.generation != 0 else None
    return BrokerKeyV1(record.key_last4 or "", record.account_label or "", record.generation,
                       None, BrokerKeyState.CHECKING, None, account_digest=record.account_digest)


def _change(record: Record, runs: bool) -> BrokerChangeV1 | None:
    if record.pending is None or record.changing_since is None:
        return None
    kind, state = BrokerChangeKind(record.pending), BrokerChangeState.APPLYING
    new = kind is BrokerChangeKind.REPLACE and record.generation == record.issued
    if new and not runs:
        state = BrokerChangeState.RESTART_PENDING
    elif kind is BrokerChangeKind.REMOVE_WHEN_FLAT and record.generation != 0:
        state = BrokerChangeState.WAITING_FLAT
    return BrokerChangeV1(kind, state, record.key_last4 if new else None,
                          record.account_label if new else None,
                          parse_time(record.changing_since), None)
