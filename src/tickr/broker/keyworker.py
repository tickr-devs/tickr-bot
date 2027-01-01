"""What the credentials worker does with a request the API relays (docs/broker-keys.md).

One `KeyWorker` serves one environment. It trusts nothing about the relay: every request carries
a broker grant that is checked here, and a grant that changes something acts once. It checks a
new key through `enrollment.AttemptBook` and, once the owner picked an account, stores the key
under a generation of its own and names that generation in the key state. The change then stays
pending, with entries closed, until a restarted bot has shown that it runs the new key. A
removal goes the same way, to no key at all; only then are stored keys deleted.

`broker/keyprocess.py` runs it for an environment that names a `credential_state_file`; none
does yet.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from tickr.api import brokergrant, signin
from tickr.api.brokergrant import Action, BrokerGrant, BrokerGrantRefused, RemoveMode, Rules
from tickr.api.contract import BrokerChangeKind
from tickr.broker.enrollment import (
    Activation,
    AttemptBook,
    AttemptView,
    Candidate,
    EnrollmentRefused,
)
from tickr.broker.keyentry import Opener
from tickr.broker.keystate import KeyState

REMOVALS = {RemoveMode.NOW: BrokerChangeKind.REMOVE_NOW,
            RemoveMode.WHEN_FLAT: BrokerChangeKind.REMOVE_WHEN_FLAT}


@dataclass(frozen=True)
class Reading:
    """What a read answers. The attempt alone cannot tell how a choice or a removal ended: it says
    `selected` even if storing the key failed, and a removal drops it. The key state can."""

    attempt: AttemptView | None
    generation: int | None  # the committed key; None = none
    pending: str | None  # the change under way


class KeyStore(Protocol):
    """Where the bot's start reads its key from."""

    def put(self, generation: int, candidate: Candidate, account_id: str,
            token: str | None) -> None:
        """Keep the key for `generation`, whole or not at all. Never touches the key of another
        generation, so the active one works until the bot restarts. A generation is stored once
        at most: a key whose change failed keeps its number, and no later key gets it."""
        ...

    def keep_only(self, generation: int) -> None:
        """Delete every key but that of `generation`; 0 deletes them all. Raises unless they are
        gone, and may be called again."""
        ...


class KeyWorker:
    """`book` and `state` are this environment's, and `rules.environments` holds only it."""

    def __init__(self, environment: str, *, opener: Opener, grant_key: signin.PublicKey,
                 rules: Rules, book: AttemptBook, state: KeyState, store: KeyStore) -> None:
        if rules.environments != frozenset({environment}):
            raise ValueError("the grant rules must accept this worker's environment only")
        self._environment = environment
        self._opener = opener
        self._grant_key = grant_key
        self._rules = rules
        self._book = book
        self._state = state
        self._store = store
        self._lock = threading.Lock()
        # Used grants, by digest, until they expire. In memory only (docs/broker-keys.md says why
        # a repeat after a restart does no harm).
        self._spent: dict[str, datetime] = {}

    def create(self, token: str, envelope: str, now: datetime) -> AttemptView:
        """Start checking the sealed key; replaces an earlier attempt."""
        with self._lock:
            grant = self._grant(token, Action.CREATE, now)
            self._unchanged(grant)
            candidate = self._opener.open(envelope, grant.envelope or "", grant.owner,
                                          self._environment, grant.generation)
            return self._book.create(grant.owner, self._environment, candidate, now)

    def read(self, token: str, now: datetime) -> Reading:
        """The key state, and the owner's latest attempt as `poll` last left it. Asks
        the broker nothing, so a read grant may be used again until it expires."""
        with self._lock:
            grant = self._grant(token, Action.READ, now)
            record = self._state.read()
            return Reading(self._book.latest(grant.owner, self._environment),
                           record.generation or None, record.pending)

    def poll(self, now: datetime) -> None:
        """Ask the broker once about each attempt under way. The worker's own loop calls this;
        no request does, so nobody outside sets how often the broker is asked."""
        with self._lock:
            for owner in self._rules.owners:
                view = self._book.latest(owner, self._environment)
                if view is not None:
                    self._book.advance(view.attempt_id, now)

    def select(self, token: str, handle: str, now: datetime) -> int:
        """Make the checked key the committed one for the account behind `handle`. Returns its
        generation; the change stays pending until the bot runs it."""
        with self._lock:
            grant = self._grant(token, Action.SELECT, now)
            self._unchanged(grant)
            chosen = self._book.select(grant.owner, self._environment, grant.attempt or "",
                                       handle, grant.generation, now)
            return self._commit(chosen, now)

    def check_moved(self, owner: str, candidate: Candidate, now: datetime) -> AttemptView:
        """Start checking a key that the server already holds (`keyprocess move-in`), as `create`
        does for one from the site. No request reaches this: it takes no grant. Only for an
        environment with no key connected."""
        with self._lock:
            self._no_key()
            return self._book.create(owner, self._environment, candidate, now)

    def moved(self, owner: str, now: datetime) -> AttemptView:
        """Ask the broker once about the key being moved."""
        self.poll(now)
        view = self._book.latest(owner, self._environment)
        if view is None:
            raise EnrollmentRefused("no key is being moved")
        return view

    def select_moved(self, owner: str, attempt_id: str, handle: str, now: datetime) -> int:
        """Commit the moved key for the account behind `handle`, as `select` does."""
        with self._lock:
            self._no_key()
            return self._commit(self._book.select(
                owner, self._environment, attempt_id, handle, None, now), now)

    def _no_key(self) -> None:
        """A move never replaces a key. One whose storing failed may be tried again."""
        record = self._state.read()
        if record.generation != 0 or record.pending is not None:
            raise EnrollmentRefused("a key is connected already, or a key change is under way")

    def _commit(self, chosen: Activation, now: datetime) -> int:
        """Store the checked key under a generation of its own and name it in the key state."""
        generation = self._state.begin(BrokerChangeKind.REPLACE, chosen.expected_generation, now)
        try:
            self._store.put(generation, chosen.candidate, chosen.account_id, chosen.token)
        except Exception:  # noqa: BLE001 - whatever failed, the active key was not touched
            stored = False
        else:
            stored = True
        if not stored:  # raised out here so the store's error, key and all, is not its context
            self._state.settle()
            raise EnrollmentRefused("the key could not be stored; the active key is unchanged")
        return self._state.install(chosen.owner, chosen.account_digest,
                                   chosen.candidate.last4, chosen.account_label)

    def remove(self, token: str, now: datetime) -> None:
        """Start removing the active key, and drop any key being checked. The pending
        change closes entries at once. `now` takes the key out of the key state here, which ends
        every send; `when_flat` leaves that to `advance_removal`, and until then
        `trading_gate(protective=True)` lets the bot protect and sell what it holds."""
        with self._lock:
            grant = self._grant(token, Action.REMOVE, now)
            if grant.generation is None or grant.mode is None:
                raise EnrollmentRefused("no key is connected")
            self._state.begin(REMOVALS[grant.mode], grant.generation, now)
            for owner in self._rules.owners:
                self._book.supersede(owner, self._environment)
            if grant.mode is RemoveMode.NOW:
                self._state.clear()

    def advance_removal(self, flat: Callable[[int], bool]) -> None:
        """Take the key out of the key state once its removal is due; the worker's own loop calls
        this. `flat` is given the change's number and called only after entries have closed: True
        means that the broker, read after this change began, showed no position and no working
        order, and that no order's outcome is unknown. A removal at once that
        a crash interrupted is finished without asking."""
        with self._lock:
            record = self._state.read()
            if record.generation == 0:
                return
            if record.pending == BrokerChangeKind.REMOVE_NOW or (
                    record.pending == BrokerChangeKind.REMOVE_WHEN_FLAT and flat(record.issued)):
                self._state.clear()

    def show(self, committed: Callable[[int], None]) -> None:
        """Call `committed` with the committed generation (0: none) while no request is changing
        it, so what it does is never overtaken by an account choice halfway."""
        with self._lock:
            committed(self._state.read().generation)

    def adopted(self, generation: int) -> bool:
        """End the pending change once a bot runs on `generation` (0: it runs without a key) and
        its account read succeeded; the caller has checked both. Deletes the other stored keys
        first, so a failed deletion leaves the change pending and is tried again. False: the
        change is not over. A change a crash interrupted before the key state named its key ends
        here too, with the key the bot still runs."""
        with self._lock:
            record = self._state.read()
            if record.pending is None or record.generation != generation:
                return False
            if record.pending in REMOVALS.values() and generation != 0:
                return False
            self._store.keep_only(generation)
            self._state.settle()
            return True

    def _grant(self, token: str, action: Action, now: datetime) -> BrokerGrant:
        grant = brokergrant.check(token, self._grant_key, self._rules, action, now)
        if action is Action.READ:
            return grant
        self._spent = {digest: until for digest, until in self._spent.items() if until > now}
        digest = brokergrant.jti_digest(grant.jti)
        if digest in self._spent:
            raise BrokerGrantRefused("the grant was already used")
        self._spent[digest] = grant.expires_at + timedelta(seconds=self._rules.clock_skew_seconds)
        return grant

    def _unchanged(self, grant: BrokerGrant) -> None:
        """Refuse a change made from an old view of the key, or while another is under way."""
        record = self._state.read()
        if record.pending is not None:
            raise EnrollmentRefused(f"another key change is under way ({record.pending})")
        if record.generation != (grant.generation or 0):
            raise EnrollmentRefused("the active key changed since the owner looked")
