"""Live control store: the switch, its intents, and the admission fence, on a temporary store
with an injected sender (no broker, no API)."""

from __future__ import annotations

import base64
import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from tickr.live import control, dispatch
from tickr.live.control import Authority, Cause, LiveRefused, Session, State, Store
from tickr.live.dispatch import Holding, Kind, NotAdmitted, Operation, Refusal, Role

ENV = "production"
OWNER = "1"
NOW = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
LIFETIME = timedelta(seconds=60)
KEEP = timedelta(seconds=5)
READ = NOW + timedelta(seconds=1)  # a broker read after the admissions at NOW
AUTHORITY = Authority(ENV, OWNER, "a" * 64, 3, "b" * 64, 2, pending=False)


def _key():
    private = ec.generate_private_key(ec.SECP256R1())
    point = private.public_key().public_bytes(serialization.Encoding.X962,
                                              serialization.PublicFormat.UncompressedPoint)
    return private, point


def _sign(private, data: bytes) -> str:
    return base64.b64encode(private.sign(data, ec.ECDSA(hashes.SHA256()))).decode()


@pytest.fixture
def live(tmp_path):
    store = Store(tmp_path / "live-control.sqlite3")
    private, point = _key()
    session = Session("f1", OWNER, 4, hashlib.sha256(point).hexdigest())
    return store, private, point, session


def _arm(store, private, point, session, authority=AUTHORITY, now=NOW):
    intent, _ = store.issue(authority, session, now, LIFETIME)
    return store.commit_native(intent.intent_id, session, point,
                               _sign(private, intent.message()), authority, now, KEEP)


def test_a_verified_confirmation_turns_live_on_once(live):
    store, private, point, session = live
    intent, _ = store.issue(AUTHORITY, session, NOW, LIFETIME)
    signature = _sign(private, intent.message())
    receipt = store.commit_native(intent.intent_id, session, point, signature, AUTHORITY, NOW, KEEP)
    assert receipt.outcome == "on" and receipt.current.state is State.ON
    assert receipt.revision == intent.expected_revision + 1  # active != expected revision
    assert store.switch(ENV).security_version == session.security_version
    with pytest.raises(LiveRefused) as refused:
        store.commit_native(intent.intent_id, session, point, signature, AUTHORITY, NOW, KEEP)
    assert refused.value.cause is Cause.INTENT_CLOSED
    assert store.receipt(intent.intent_id, OWNER, ENV).outcome == "on"
    with pytest.raises(LiveRefused):  # receipts are scoped to their owner
        store.receipt(intent.intent_id, "2", ENV)


def test_a_bad_confirmation_leaves_the_intent_intact(live):
    store, private, point, session = live
    intent, _ = store.issue(AUTHORITY, session, NOW, LIFETIME)
    other, other_point = _key()
    for key, signature in ((point, _sign(other, intent.message())),
                           (other_point, _sign(other, intent.message())),
                           (point, _sign(private, b"something else"))):
        with pytest.raises(LiveRefused) as refused:
            store.commit_native(intent.intent_id, session, key, signature, AUTHORITY, NOW, KEEP)
        assert refused.value.cause is Cause.PROOF_MISMATCH
    receipt = store.commit_native(intent.intent_id, session, point,
                                  _sign(private, intent.message()), AUTHORITY, NOW, KEEP)
    assert receipt.outcome == "on"


def test_off_while_off_voids_a_confirmation_on_its_way_even_after_restart(live, tmp_path):
    store, private, point, session = live
    intent, _ = store.issue(AUTHORITY, session, NOW, LIFETIME)
    signature = _sign(private, intent.message())
    assert store.off(ENV).revision == intent.expected_revision + 1
    reopened = Store(tmp_path / "live-control.sqlite3")
    with pytest.raises(LiveRefused) as refused:
        reopened.commit_native(intent.intent_id, session, point, signature, AUTHORITY, NOW, KEEP)
    assert refused.value.cause is Cause.INTENT_CLOSED
    assert reopened.switch(ENV).state is State.OFF
    with pytest.raises(LiveRefused):  # no receipt: nothing was activated
        reopened.receipt(intent.intent_id, OWNER, ENV)
    revision = reopened.switch(ENV).revision
    assert reopened.off(ENV).revision == revision  # nothing open: a second Off writes nothing


def test_a_newer_intent_voids_the_older(live):
    store, private, point, session = live
    first, _ = store.issue(AUTHORITY, session, NOW, LIFETIME)
    second, _ = store.issue(AUTHORITY, session, NOW, LIFETIME)
    with pytest.raises(LiveRefused) as refused:
        store.commit_native(first.intent_id, session, point, _sign(private, first.message()),
                            AUTHORITY, NOW, KEEP)
    assert refused.value.cause is Cause.INTENT_CLOSED
    assert store.commit_native(second.intent_id, session, point,
                               _sign(private, second.message()), AUTHORITY, NOW,
                               KEEP).outcome == "on"


def test_an_expired_intent_is_recorded_and_never_recreated(live):
    store, private, point, session = live
    intent, _ = store.issue(AUTHORITY, session, NOW, LIFETIME)
    late = NOW + LIFETIME
    receipt = store.commit_native(intent.intent_id, session, point,
                                  _sign(private, intent.message()), AUTHORITY, late, KEEP)
    assert receipt.outcome == Cause.EXPIRED.value and receipt.current.state is State.OFF
    with pytest.raises(LiveRefused) as refused:
        store.commit_native(intent.intent_id, session, point, _sign(private, intent.message()),
                            AUTHORITY, NOW, KEEP)
    assert refused.value.cause is Cause.INTENT_CLOSED


@pytest.mark.parametrize(("change", "outcome"), [
    ({"family": "f2"}, Cause.STALE), ({"security_version": 5}, Cause.BELOW_FLOOR)])
def test_only_the_sign_in_that_asked_can_confirm(live, change, outcome):
    store, private, point, session = live
    intent, _ = store.issue(AUTHORITY, session, NOW, LIFETIME)
    receipt = store.commit_native(intent.intent_id, replace(session, **change), point,
                                  _sign(private, intent.message()), AUTHORITY, NOW, KEEP)
    assert (receipt.outcome, receipt.current.state) == (outcome.value, State.OFF)


def test_a_raised_floor_winds_down_and_an_older_notice_never_does(live):
    store, private, point, session = live
    _arm(store, private, point, session)
    store.raise_floor(OWNER, session.security_version + 1)
    assert store.switch(ENV).state is State.WINDING_DOWN
    with pytest.raises(LiveRefused) as refused:  # the old session cannot turn it on again
        store.issue(AUTHORITY, session, NOW, LIFETIME)
    assert refused.value.cause is Cause.BELOW_FLOOR
    newer = replace(session, security_version=session.security_version + 1)
    assert _arm(store, private, point, newer).outcome == "on"
    for version in (session.security_version + 1, session.security_version):  # duplicate, older
        store.raise_floor(OWNER, version)
        assert store.switch(ENV).state is State.ON
    with pytest.raises(LiveRefused) as refused:
        store.issue(AUTHORITY, session, NOW, LIFETIME)  # below the floor


def test_a_staged_authority_change_blocks_arming_and_winds_down(live):
    store, private, point, session = live
    pending = replace(AUTHORITY, pending=True)
    with pytest.raises(LiveRefused) as refused:
        store.issue(pending, session, NOW, LIFETIME)
    assert refused.value.cause is Cause.PENDING
    intent, _ = store.issue(AUTHORITY, session, NOW, LIFETIME)
    store.authority_changed(pending)  # publication interrupted after this step
    with pytest.raises(LiveRefused):
        store.commit_native(intent.intent_id, session, point, _sign(private, intent.message()),
                            AUTHORITY, NOW, KEEP)
    _arm(store, private, point, session)
    assert store.authority_changed(pending).state is State.WINDING_DOWN
    # A restored or reissued authority with identical content does not turn Live back on.
    assert store.authority_changed(AUTHORITY).state is State.WINDING_DOWN


def test_a_changed_money_limit_stops_opening_until_it_is_confirmed(live):
    store, private, point, session = live
    _arm(store, private, point, session)
    epoch = store.start_sender(ENV)
    raised = replace(AUTHORITY, limits_digest="c" * 64)
    with pytest.raises(NotAdmitted) as refused:
        dispatch.admit(store, _op("o1", Kind.PLACE, Role.ENTRY, 10), raised, epoch, None, NOW)
    assert refused.value.refusal is Refusal.ENTRIES_STOPPED
    assert store.switch(ENV).state is State.WINDING_DOWN
    receipt = _arm(store, private, point, session, authority=raised)  # not flat yet
    assert receipt.outcome == "on" and receipt.current.limits_digest == "c" * 64
    dispatch.admit(store, _op("o2", Kind.PLACE, Role.ENTRY, 10), raised, epoch, None, NOW)


def test_the_next_days_limits_are_confirmed_ahead_and_take_over_when_they_come(live):
    store, private, point, session = live
    waiting = replace(AUTHORITY, next_limits_digest="c" * 64)
    _arm(store, private, point, session)
    assert _arm(store, private, point, session, authority=waiting).current.state is State.ON
    with pytest.raises(LiveRefused) as refused:
        store.issue(waiting, session, NOW, LIFETIME)
    assert refused.value.cause is Cause.NOT_OFF  # nothing is left to confirm
    assert store.authority_changed(AUTHORITY).state is State.ON  # today's still count
    began = store.authority_changed(replace(AUTHORITY, limits_digest="c" * 64))
    assert (began.state, began.limits_digest, began.next_limits_digest) == (
        State.ON, "c" * 64, None)
    assert store.authority_changed(AUTHORITY).winding is control.Winding.LIMITS


@pytest.mark.parametrize("change", [{"account_digest": "c" * 64}, {"generation": 4},
                                    {"owner": "2"}])
def test_winding_down_never_arms_another_owner_account_or_key(live, change):
    store, private, point, session = live
    _arm(store, private, point, session)
    issue = store.issue
    with pytest.raises(LiveRefused) as refused:  # already on
        issue(AUTHORITY, session, NOW, LIFETIME)
    assert refused.value.cause is Cause.NOT_OFF
    store.off(ENV)
    session = replace(session, account=change.get("owner", OWNER))
    with pytest.raises(LiveRefused) as refused:
        issue(replace(AUTHORITY, **change), session, NOW, LIFETIME)
    assert refused.value.cause is Cause.STILL_ENDING
    store.finish_off(ENV, control.Flat(AUTHORITY.account_digest, NOW))
    assert _arm(store, private, point, session,
                authority=replace(AUTHORITY, **change)).outcome == "on"


def test_a_web_proof_must_carry_the_intents_binding(tmp_path):
    store = Store(tmp_path / "live.sqlite3")
    session = Session("f2", OWNER, 4, "tickr-web")
    intent, _ = store.issue(AUTHORITY, session, NOW, LIFETIME)

    def commit(binding, client="tickr-web", jti="j1"):
        return store.commit_web(intent.intent_id, session, OWNER, client, binding, jti, 4,
                                NOW + LIFETIME, AUTHORITY, NOW, KEEP)
    good = intent.binding()
    wrong = good[:-1] + ("B" if good.endswith("A") else "A")
    for binding, client in ((wrong, "tickr-web"),
                            (intent.binding(), "tickr-ios")):
        with pytest.raises(LiveRefused) as refused:
            commit(binding, client)
        assert refused.value.cause is Cause.PROOF_MISMATCH
    assert commit(intent.binding()).outcome == "on"


def test_the_confirmed_bytes_are_fixed():
    """The vector the apps and the site check against: same fields, same bytes."""
    intent = control.Intent("aWQ", ENV, OWNER, "a" * 64, 3, "b" * 64, None, 2, 5, "f1", 4, "c",
                            NOW, NOW + LIFETIME)
    assert intent.message() == ("tickr-live-on/v2\naWQ\nproduction\n" + "a" * 64 +
                                "\n3\n" + "b" * 64 + "\n-\n2\n5\n1\nf1\n4").encode()
    assert intent.binding() == base64.urlsafe_b64encode(
        hashlib.sha256(intent.message()).digest()).rstrip(b"=").decode()
    with pytest.raises(LiveRefused):
        replace(intent, session_family="two words").message()


# --- the admission fence ----------------------------------------------------------------------

def _op(op_id, kind, role, quantity, coid=None, version=0, staged=False):
    return Operation(op_id, kind, role, "ABC", coid or op_id, version, Decimal(quantity), staged)


@pytest.fixture
def armed(live):
    store, private, point, session = live
    _arm(store, private, point, session)
    return store, store.start_sender(ENV)


def test_off_at_final_dispatch_stops_opening_sends_only(armed):
    store, epoch = armed
    dispatch.admit(store, _op("e1", Kind.PLACE, Role.ENTRY, 10), AUTHORITY, epoch, None, NOW)
    store.off(ENV)
    with pytest.raises(NotAdmitted) as refused:
        dispatch.admit(store, _op("e2", Kind.PLACE, Role.ENTRY, 10), AUTHORITY, epoch, None, NOW)
    assert refused.value.refusal is Refusal.ENTRIES_STOPPED
    holding = Holding("ABC", Decimal(10), READ, entries=frozenset({"e1"}))
    dispatch.admit(store, _op("c1", Kind.CANCEL, Role.ENTRY, 0, "e1", 1), AUTHORITY, epoch,
                   holding, NOW)
    dispatch.admit(store, _op("s1", Kind.PLACE, Role.STOP, 10), AUTHORITY, epoch, holding, NOW)
    with pytest.raises(dispatch.AlreadyAdmitted):  # a redelivery is never a second send
        dispatch.admit(store, _op("s1", Kind.PLACE, Role.STOP, 10), AUTHORITY, epoch, holding,
                       NOW)


def test_reducing_sells_are_reserved_together(armed):
    store, epoch = armed
    store.off(ENV)
    held = Holding("ABC", Decimal(100), READ, stops={"s1": Decimal(100)})
    # A same-quantity price amend of the one stop is allowed; another sell is not.
    dispatch.admit(store, _op("a1", Kind.AMEND, Role.STOP, 100, "s1", 1), AUTHORITY, epoch,
                   held, NOW)
    for op in (_op("s2", Kind.PLACE, Role.STOP, 1), _op("x1", Kind.PLACE, Role.CLOSE, 100)):
        with pytest.raises(NotAdmitted) as refused:
            dispatch.admit(store, op, AUTHORITY, epoch, held, NOW)
        assert refused.value.refusal is Refusal.OVER_HOLDING
    # The exit step: cancel the stop (staged), then after the broker confirms, close.
    with pytest.raises(NotAdmitted) as refused:
        dispatch.admit(store, _op("k0", Kind.CANCEL, Role.STOP, 0, "s1", 2), AUTHORITY, epoch,
                       held, NOW)
    assert refused.value.refusal is Refusal.NOT_STAGED
    dispatch.admit(store, _op("k1", Kind.CANCEL, Role.STOP, 0, "s1", 2, staged=True),
                   AUTHORITY, epoch, held, NOW)
    cleared = Holding("ABC", Decimal(100), READ)
    # Until the broker confirms the amend and the cancel, the old stop still reserves its 100.
    with pytest.raises(NotAdmitted):
        dispatch.admit(store, _op("x1", Kind.PLACE, Role.CLOSE, 60), AUTHORITY, epoch, cleared,
                       NOW)
    for op_id in ("a1", "k1"):
        dispatch.resolve(store, ENV, op_id, epoch, NOW)
    dispatch.admit(store, _op("x2", Kind.PLACE, Role.CLOSE, 60), AUTHORITY, epoch, cleared, NOW)
    # The close is admitted but not yet listed by the broker: it still reserves its 60.
    with pytest.raises(NotAdmitted):
        dispatch.admit(store, _op("x3", Kind.PLACE, Role.CLOSE, 41), AUTHORITY, epoch, cleared,
                       NOW)
    dispatch.admit(store, _op("s3", Kind.PLACE, Role.STOP, 40), AUTHORITY, epoch, cleared, NOW)
    with pytest.raises(NotAdmitted) as refused:  # no fresh holding, no reducing sell
        dispatch.admit(store, _op("x4", Kind.PLACE, Role.CLOSE, 1), AUTHORITY, epoch, None, NOW)
    assert refused.value.refusal is Refusal.UNKNOWN_HOLDING


def test_a_late_partial_fill_is_protected_within_its_quantity(armed):
    store, epoch = armed
    store.off(ENV)
    first = Holding("ABC", Decimal(30), READ, stops={"s1": Decimal(30)})
    with pytest.raises(NotAdmitted):
        dispatch.admit(store, _op("a1", Kind.AMEND, Role.STOP, 50, "s1", 1), AUTHORITY, epoch,
                       first, NOW)
    later = Holding("ABC", Decimal(50), READ, stops={"s1": Decimal(30)})  # 20 more filled late
    dispatch.admit(store, _op("a2", Kind.AMEND, Role.STOP, 50, "s1", 1), AUTHORITY, epoch,
                   later, NOW)


def test_another_account_manages_nothing_of_the_old_exposure(armed):
    store, epoch = armed
    other = replace(AUTHORITY, account_digest="b" * 64)
    with pytest.raises(NotAdmitted) as refused:
        dispatch.admit(store, _op("k1", Kind.CANCEL, Role.STOP, 0, "s1", 1, staged=True), other,
                       epoch, Holding("ABC", Decimal(10), READ, stops={"s1": Decimal(10)}), NOW)
    assert refused.value.refusal is Refusal.AUTHORITY_CHANGED
    assert store.switch(ENV).state is State.WINDING_DOWN  # committed despite the refusal


def test_off_only_after_every_admission_is_resolved_and_flat_is_read(armed):
    store, epoch = armed
    dispatch.admit(store, _op("e1", Kind.PLACE, Role.ENTRY, 10), AUTHORITY, epoch, None, NOW)
    store.off(ENV)
    flat = control.Flat(AUTHORITY.account_digest, NOW + LIFETIME)
    with pytest.raises(LiveRefused) as refused:
        store.finish_off(ENV, flat)
    assert refused.value.cause is Cause.UNRESOLVED
    # A restart before the broker confirmed: the new sender may settle the old one's send only
    # because the old epoch is fenced; the old sender settles its own.
    new = store.start_sender(ENV)
    with pytest.raises(NotAdmitted):
        dispatch.admit(store, _op("x", Kind.CANCEL, Role.ENTRY, 0, "e1", 1), AUTHORITY, epoch,
                       None, NOW)
    dispatch.resolve(store, ENV, "e1", new, NOW + KEEP)
    assert dispatch.unresolved(store, ENV) == []
    with pytest.raises(LiveRefused) as refused:
        store.finish_off(ENV, control.Flat("b" * 64, NOW + LIFETIME))
    assert refused.value.cause is Cause.NOT_FLAT
    # A flat read taken before the entry's outcome was known proves nothing: it may have filled.
    for stale in (NOW, NOW + KEEP):
        with pytest.raises(LiveRefused) as refused:
            store.finish_off(ENV, control.Flat(AUTHORITY.account_digest, stale))
        assert refused.value.cause is Cause.NOT_FLAT
    assert store.finish_off(ENV, flat).state is State.OFF
    with pytest.raises(NotAdmitted) as refused:
        dispatch.admit(store, _op("e9", Kind.PLACE, Role.ENTRY, 1), AUTHORITY, new, None, NOW)
    assert refused.value.refusal is Refusal.LIVE_OFF


def test_an_account_no_key_reads_is_given_up_and_a_readable_one_never(armed):
    store, epoch = armed

    written_off = []

    def refused(digest):
        with pytest.raises(LiveRefused) as caught:
            store.give_up(ENV, digest, NOW + LIFETIME, lambda: written_off.append(digest))
        assert not written_off
        return caught.value.cause

    dispatch.admit(store, _op("e1", Kind.PLACE, Role.ENTRY, 10), AUTHORITY, epoch, None, NOW)
    assert refused(None) is Cause.NOT_WINDING  # it is on
    store.off(ENV)
    assert refused(AUTHORITY.account_digest) is Cause.STILL_READ
    assert dispatch.unresolved(store, ENV) == ["e1"]
    with pytest.raises(ZeroDivisionError):
        store.give_up(ENV, None, NOW + LIFETIME, lambda: 1 / 0)
    assert store.switch(ENV).state is State.WINDING_DOWN  # records not ended: given up again
    assert dispatch.unresolved(store, ENV) == ["e1"]
    off = store.give_up(ENV, "c" * 64, NOW + LIFETIME, lambda: written_off.append("c"))
    assert (off.state, written_off) == (State.OFF, ["c"])
    assert dispatch.unresolved(store, ENV) == []


def test_a_live_sender_settles_only_its_own_admissions(armed):
    store, epoch = armed
    dispatch.admit(store, _op("e1", Kind.PLACE, Role.ENTRY, 10), AUTHORITY, epoch, None, NOW)
    with pytest.raises(NotAdmitted):
        dispatch.resolve(store, ENV, "e1", epoch + 1, NOW)  # not a started epoch, not its own
    dispatch.resolve(store, ENV, "e1", epoch, NOW)


def test_an_unresolved_amend_reserves_its_larger_quantity(armed):
    store, epoch = armed
    store.off(ENV)
    held = Holding("ABC", Decimal(50), READ, stops={"s1": Decimal(30)})
    dispatch.admit(store, _op("a1", Kind.AMEND, Role.STOP, 50, "s1", 1), AUTHORITY, epoch,
                   held, NOW)
    # The amend may still land at 50: a close of 20 would make 70 against 50 held.
    with pytest.raises(NotAdmitted) as refused:
        dispatch.admit(store, _op("x1", Kind.PLACE, Role.CLOSE, 20), AUTHORITY, epoch, held, NOW)
    assert refused.value.refusal is Refusal.OVER_HOLDING


def test_admissions_of_another_environment_reserve_nothing_here(live, tmp_path):
    store, private, point, session = live
    other = replace(AUTHORITY, environment="sandbox")
    for authority in (AUTHORITY, other):
        _arm(store, private, point, session, authority)
    epochs = {a.environment: store.start_sender(a.environment) for a in (AUTHORITY, other)}
    held = Holding("ABC", Decimal(50), READ)
    for authority in (other, AUTHORITY):
        store.off(authority.environment)
        dispatch.admit(store, _op(f"x-{authority.environment}", Kind.PLACE, Role.CLOSE, 50),
                       authority, epochs[authority.environment], held, NOW)


def test_a_stop_is_never_cancelled_as_an_entry(armed):
    store, epoch = armed
    store.off(ENV)
    held = Holding("ABC", Decimal(10), READ, stops={"stop1": Decimal(10)},
                   entries=frozenset({"e1"}))
    for holding, refusal in ((None, Refusal.UNKNOWN_HOLDING), (held, Refusal.NOT_OWN)):
        with pytest.raises(NotAdmitted) as refused:
            dispatch.admit(store, _op("k1", Kind.CANCEL, Role.ENTRY, 0, "stop1", 1), AUTHORITY,
                           epoch, holding, NOW)
        assert refused.value.refusal is refusal
    disguised = replace(held, entries=frozenset({"e1", "stop1"}))  # listed as both: refused
    with pytest.raises(NotAdmitted):
        dispatch.admit(store, _op("k1", Kind.CANCEL, Role.ENTRY, 0, "stop1", 1), AUTHORITY,
                       epoch, disguised, NOW)


def test_a_holding_read_before_a_resolved_sell_sizes_nothing(armed):
    store, epoch = armed
    store.off(ENV)
    before = Holding("ABC", Decimal(10), READ)
    dispatch.admit(store, _op("c1", Kind.PLACE, Role.CLOSE, 10), AUTHORITY, epoch, before, NOW)
    dispatch.resolve(store, ENV, "c1", epoch, READ + KEEP)  # filled: 10 sold
    with pytest.raises(NotAdmitted) as refused:  # the old read still shows 10 held
        dispatch.admit(store, _op("c2", Kind.PLACE, Role.CLOSE, 10), AUTHORITY, epoch, before,
                       NOW)
    assert refused.value.refusal is Refusal.UNKNOWN_HOLDING
    after = Holding("ABC", Decimal(0), READ + LIFETIME)
    with pytest.raises(NotAdmitted) as refused:
        dispatch.admit(store, _op("c2", Kind.PLACE, Role.CLOSE, 10), AUTHORITY, epoch, after,
                       NOW)
    assert refused.value.refusal is Refusal.OVER_HOLDING
