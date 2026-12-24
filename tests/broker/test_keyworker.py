"""The credentials worker's decisions (broker/keyworker.py), with real grants and envelopes, a
real key state file, and a scripted broker check and key store."""

from __future__ import annotations

import base64
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from tickr.api import signin
from tickr.api.brokergrant import BrokerGrantRefused, Rules
from tickr.api.contract import parse_time
from tickr.broker import keyentry
from tickr.broker.enrollment import (
    AttemptBook,
    AttemptState,
    BrokerAccount,
    EnrollmentRefused,
    TokenState,
)
from tickr.broker.keyentry import EnvelopeRefused, Opener
from tickr.broker.keystate import KeyState, KeyStateRefused
from tickr.broker.keyworker import KeyWorker

NOW = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
PAIR = {"app_key": "k" * 28 + "8K2Q", "app_secret": "s" * 64}
ISSUER = rsa.generate_private_key(public_exponent=65537, key_size=2048)
WORKER = rsa.generate_private_key(public_exponent=65537, key_size=3072)
OPENER = Opener(WORKER.private_bytes(serialization.Encoding.PEM,
                                     serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()))
RULES = Rules(issuer="https://api.tickr.bot/auth", audience="https://api.tickr.bot/broker",
              owners=frozenset({"1"}), environments=frozenset({"paper"}),
              max_lifetime_seconds=60, max_read_lifetime_seconds=720, clock_skew_seconds=5)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class Desk:
    """The site and tickr-auth: seals keys and signs grants."""

    def __init__(self) -> None:
        self.grants = 0

    def grant(self, action: str, **claims: object) -> str:
        self.grants += 1
        body = {"iss": RULES.issuer, "aud": RULES.audience, "sub": "1", "scope": "broker",
                "action": action, "environment": "paper", "iat": int(NOW.timestamp()),
                "exp": int(NOW.timestamp()) + 60, "jti": f"g-{self.grants}", **claims}
        text = ".".join(_b64(json.dumps(part).encode()) for part in (
            {"alg": "RS256", "typ": "tickr-broker+jwt"}, body))
        return f"{text}.{_b64(ISSUER.sign(text.encode(), padding.PKCS1v15(), hashes.SHA256()))}"

    def seal(self, generation: int | None = None) -> str:
        return base64.b64encode(WORKER.public_key().encrypt(
            json.dumps(PAIR).encode(), padding.OAEP(
                mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(),
                label=keyentry.label("1", "paper", generation)))).decode()

    def create(self, envelope: str, generation: int | None = None) -> str:
        return self.grant("create", generation=generation, envelope=keyentry.digest(envelope))


class Check:
    """The broker's answer to a key: waits once, then approves."""

    def begin(self) -> TokenState:
        return TokenState.PENDING

    def poll(self) -> TokenState:
        return TokenState.APPROVED

    def accounts(self) -> list[BrokerAccount]:
        return [BrokerAccount("ACC-0001-4821", "5XA14821", "Margin", True)]

    def token(self) -> str:
        return "TOKEN-1"


class Store:
    def __init__(self) -> None:
        self.kept: dict[int, tuple[str, str, str | None]] = {}
        self.fails = False

    def put(self, generation, candidate, account_id, token) -> None:
        if self.fails:
            raise OSError(f"could not write {candidate.app_secret}")
        self.kept[generation] = (candidate.app_key, account_id, token)

    def keep_only(self, generation) -> None:
        if self.fails:
            raise OSError("could not delete")
        self.kept = {g: key for g, key in self.kept.items() if g == generation}


@pytest.fixture
def state(tmp_path):
    made = KeyState(tmp_path / "keys.json", "paper")
    made.create()
    return made


@pytest.fixture
def store():
    return Store()


@pytest.fixture
def desk():
    return Desk()


@pytest.fixture
def worker(state, store):
    return _worker(state, store)


def _worker(state, store):
    book = AttemptBook(lambda _candidate: Check(),
                       lambda _owner, _env: state.read().generation or None,
                       pending_seconds=300, choose_seconds=300, handle_bytes=16, shown_digits=4,
                       digest_key=b"digest")
    key = signin.load_key(ISSUER.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode())
    return KeyWorker("paper", opener=OPENER, grant_key=key, rules=RULES, book=book, state=state,
                     store=store)


def _offered(worker, desk, generation=None):
    envelope = desk.seal(generation)
    assert worker.create(desk.create(envelope, generation), envelope, NOW).state \
        is AttemptState.PENDING
    worker.poll(NOW)
    view = worker.read(desk.grant("read"), NOW).attempt
    assert view.state is AttemptState.VALID
    return view


def _select(worker, desk, view, generation=None):
    token = desk.grant("select", generation=generation, attempt=view.attempt_id)
    return worker.select(token, view.choices[0].handle, NOW)


def test_a_first_key_is_stored_then_committed_and_waits_for_the_bot(worker, desk, state, store):
    assert _select(worker, desk, _offered(worker, desk)) == 1
    assert store.kept == {1: (PAIR["app_key"], "ACC-0001-4821", "TOKEN-1")}
    record = state.read()
    assert (record.owner, record.generation, record.pending) == ("1", 1, "replace")
    assert (record.key_last4, record.account_label) == (PAIR["app_key"][-4:], "••••4821")
    assert parse_time(record.changing_since) == NOW


def test_a_new_key_leaves_the_old_generation_in_the_store(worker, desk, state, store):
    _select(worker, desk, _offered(worker, desk))
    state.settle()
    assert _select(worker, desk, _offered(worker, desk, 1), 1) == 2
    assert set(store.kept) == {1, 2}
    assert state.read().pending == "replace"


def test_a_grant_acts_once(worker, desk):
    envelope = desk.seal()
    token = desk.create(envelope)
    worker.create(token, envelope, NOW)
    with pytest.raises(BrokerGrantRefused, match="already used"):
        worker.create(token, envelope, NOW + timedelta(seconds=59))


def test_a_repeated_select_stores_nothing_more(worker, desk, state, store):
    view = _offered(worker, desk)
    token = desk.grant("select", generation=None, attempt=view.attempt_id)
    worker.select(token, view.choices[0].handle, NOW)
    after, kept = state.read(), dict(store.kept)
    with pytest.raises(BrokerGrantRefused, match="already used"):
        worker.select(token, view.choices[0].handle, NOW)
    assert (state.read(), store.kept) == (after, kept)


def test_a_repeated_read_never_asks_the_broker(worker, desk):
    envelope = desk.seal()
    worker.create(desk.create(envelope), envelope, NOW)
    token = desk.grant("read")
    for _ in range(3):
        assert worker.read(token, NOW).attempt.state is AttemptState.PENDING
    worker.poll(NOW)
    assert worker.read(token, NOW).attempt.state is AttemptState.VALID


def test_the_relay_cannot_swap_the_key(worker, desk):
    with pytest.raises(EnvelopeRefused, match="another envelope"):
        worker.create(desk.create(desk.seal()), desk.seal(), NOW)
    assert worker.read(desk.grant("read"), NOW).attempt is None


def test_a_change_under_way_or_an_old_view_starts_nothing(worker, desk, state):
    view = _offered(worker, desk)
    envelope = desk.seal(1)
    with pytest.raises(EnrollmentRefused, match="changed since"):
        worker.create(desk.create(envelope, 1), envelope, NOW)
    state.begin("replace", None, NOW)
    envelope = desk.seal()
    with pytest.raises(EnrollmentRefused, match="under way"):
        worker.create(desk.create(envelope), envelope, NOW)
    with pytest.raises(EnrollmentRefused, match="under way"):
        _select(worker, desk, view)


def test_a_select_from_an_old_view_changes_nothing(worker, desk, state, store):
    view = _offered(worker, desk)
    before = state.read()
    with pytest.raises(EnrollmentRefused, match="changed since"):
        _select(worker, desk, view, 1)
    assert (state.read(), store.kept) == (before, {})


def test_a_key_stored_but_not_committed_never_shares_its_number(
        worker, desk, state, store, monkeypatch):
    def fails(*_args):
        raise KeyStateRefused("the key state could not be written")

    view = _offered(worker, desk)
    with monkeypatch.context() as broken:
        broken.setattr(state, "install", fails)
        with pytest.raises(KeyStateRefused, match="written"):
            _select(worker, desk, view)
    assert (state.read().pending, state.read().generation) == ("replace", 0)  # entries closed
    state.settle()
    assert _select(worker, desk, _offered(worker, desk)) == 2
    assert set(store.kept) == {1, 2}


def test_a_failed_store_keeps_the_active_key_and_says_nothing_of_the_new_one(
        worker, desk, state, store):
    before = state.read()
    store.fails = True
    with pytest.raises(EnrollmentRefused, match="unchanged") as refused:
        _select(worker, desk, _offered(worker, desk))
    assert refused.value.__context__ is None
    assert state.read() == replace(before, issued=before.issued + 1)


def test_the_worker_takes_grants_for_its_environment_only(worker, desk, state, store):
    with pytest.raises(BrokerGrantRefused, match="environment"):
        worker.read(desk.grant("read", environment="other"), NOW)
    with pytest.raises(ValueError, match="only"):
        KeyWorker("other", opener=OPENER, grant_key=worker._grant_key, rules=RULES,
                  book=worker._book, state=state, store=store)


def _connected(worker, desk):
    _select(worker, desk, _offered(worker, desk))
    assert worker.adopted(1)


def _never_asked(_change: int) -> bool:
    raise AssertionError("the broker must not be asked")


def test_a_replaced_key_is_deleted_only_once_the_bot_runs_the_new_one(worker, desk, state, store):
    _connected(worker, desk)
    _select(worker, desk, _offered(worker, desk, 1), 1)
    assert not worker.adopted(1)  # the bot still runs the old key
    assert (set(store.kept), state.read().pending) == ({1, 2}, "replace")
    assert worker.adopted(2)
    assert (set(store.kept), state.read().pending) == ({2}, None)
    assert not worker.adopted(2)  # nothing is under way


def test_a_removal_at_once_deletes_the_key_when_the_bot_runs_without_it(
        worker, desk, state, store):
    _connected(worker, desk)
    _offered(worker, desk, 1)
    worker.remove(desk.grant("remove", generation=1, mode="now"), NOW)
    record = state.read()
    assert (record.generation, record.account_digest, record.pending) == (0, None, "remove_now")
    assert worker.read(desk.grant("read"), NOW).attempt is None  # the key being checked is dropped
    assert not worker.adopted(1)
    assert set(store.kept) == {1}
    assert worker.adopted(0)
    assert (store.kept, state.read().pending) == ({}, None)


def test_a_removal_when_flat_waits_for_the_broker(worker, desk, state):
    _connected(worker, desk)
    worker.advance_removal(_never_asked)  # no removal is under way
    worker.remove(desk.grant("remove", generation=1, mode="when_flat"), NOW)
    worker.advance_removal(lambda _change: False)
    assert (state.read().generation, state.read().pending) == (1, "remove_when_flat")
    assert not worker.adopted(1)  # a restart while it waits does not end it
    worker.advance_removal(lambda _change: True)
    assert (state.read().generation, state.read().pending) == (0, "remove_when_flat")
    worker.advance_removal(_never_asked)
    assert worker.adopted(0)


def test_a_waiting_removal_can_be_hastened_but_not_slowed(worker, desk, state):
    _connected(worker, desk)
    worker.remove(desk.grant("remove", generation=1, mode="when_flat"), NOW)
    with pytest.raises(KeyStateRefused, match="under way"):
        worker.remove(desk.grant("remove", generation=1, mode="when_flat"), NOW)
    worker.remove(desk.grant("remove", generation=1, mode="now"), NOW)
    assert (state.read().generation, state.read().pending) == (0, "remove_now")
    with pytest.raises(KeyStateRefused, match="under way"):
        worker.remove(desk.grant("remove", generation=1, mode="when_flat"), NOW)


def test_a_removal_a_crash_interrupted_is_finished(worker, desk, state):
    _connected(worker, desk)
    state.begin("remove_now", 1, NOW)
    worker.advance_removal(_never_asked)
    assert (state.read().generation, state.read().pending) == (0, "remove_now")


def test_a_removal_that_does_not_fit_changes_nothing(worker, desk, state, store):
    with pytest.raises(EnrollmentRefused, match="no key"):
        worker.remove(desk.grant("remove", generation=None, mode="now"), NOW)
    _connected(worker, desk)
    view = _offered(worker, desk, 1)
    before = state.read()
    with pytest.raises(KeyStateRefused, match="changed since"):
        worker.remove(desk.grant("remove", generation=2, mode="now"), NOW)
    with pytest.raises(BrokerGrantRefused, match="not for remove"):
        worker.remove(desk.grant("select", generation=1, attempt=view.attempt_id), NOW)
    assert (state.read(), set(store.kept)) == (before, {1})
    assert worker.read(desk.grant("read"), NOW).attempt.state is AttemptState.VALID


def test_a_failed_deletion_leaves_the_change_pending_and_is_tried_again(
        worker, desk, state, store):
    _connected(worker, desk)
    worker.remove(desk.grant("remove", generation=1, mode="now"), NOW)
    store.fails = True
    with pytest.raises(OSError, match="delete"):
        worker.adopted(0)
    assert state.read().pending == "remove_now"
    store.fails = False
    assert worker.adopted(0)


def test_a_change_a_crash_interrupted_ends_with_the_key_the_bot_runs(worker, desk, state, store):
    _connected(worker, desk)
    state.begin("replace", 1, NOW)
    store.kept[2] = ("half-made change", "ACC")
    assert worker.adopted(1)
    assert (state.read().generation, state.read().pending, set(store.kept)) == (1, None, {1})


@pytest.mark.parametrize("mode", ["now", "when_flat"])
@pytest.mark.parametrize("generation", [1, 2])
def test_no_removal_starts_while_a_new_key_waits_for_the_bot(
        worker, desk, state, store, mode, generation):
    _connected(worker, desk)
    _select(worker, desk, _offered(worker, desk, 1), 1)
    before, kept = state.read(), dict(store.kept)
    with pytest.raises(KeyStateRefused, match="under way"):
        worker.remove(desk.grant("remove", generation=generation, mode=mode), NOW)
    assert (state.read(), store.kept) == (before, kept)


def test_a_removal_that_already_took_the_key_out_is_not_hastened(worker, desk, state):
    _connected(worker, desk)
    worker.remove(desk.grant("remove", generation=1, mode="when_flat"), NOW)
    worker.advance_removal(lambda _change: True)
    before = state.read()
    with pytest.raises(KeyStateRefused, match="changed since"):
        worker.remove(desk.grant("remove", generation=1, mode="now"), NOW)
    assert state.read() == before


@pytest.mark.parametrize("mode", ["now", "when_flat"])
def test_a_removal_repeated_after_a_restart_changes_nothing(worker, desk, state, store, mode):
    _connected(worker, desk)
    token = desk.grant("remove", generation=1, mode=mode)
    worker.remove(token, NOW)
    before, restarted = state.read(), _worker(state, store)
    with pytest.raises(KeyStateRefused):
        restarted.remove(token, NOW)
    assert state.read() == before
    worker.advance_removal(lambda _change: True)
    assert worker.adopted(0)
    _select(restarted, desk, _offered(restarted, desk))
    assert restarted.adopted(state.read().generation)
    with pytest.raises(KeyStateRefused, match="changed since"):
        _worker(state, store).remove(token, NOW)
