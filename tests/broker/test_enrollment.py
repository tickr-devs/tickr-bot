from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tickr.broker.enrollment import (
    AttemptBook,
    AttemptState,
    BrokerAccount,
    Candidate,
    EnrollmentConfigError,
    EnrollmentRefused,
    TokenState,
    Validator,
    account_digest,
)
from tickr.broker.fake import FakeValidator

T0 = datetime(2026, 11, 30, 14, 0, tzinfo=UTC)
PENDING, CHOOSE = 300, 600
OWNER, ENV = "1", "sandbox"
MARGIN = BrokerAccount("ACC-0000-4821", "5XA14821", "Margin", tradable=True)
CASH = BrokerAccount("ACC-0000-1190", "5XA11190", "Cash", tradable=False)
SECOND = BrokerAccount("ACC-0000-5562", "5XA15562", "Margin 2", tradable=True)
DIGEST_KEY = b"server-held-test-key"
KEY = Candidate("APPKEY-1234-7Q2F", "SECRET-very-long-value")


class Book:
    """An AttemptBook whose validators come from a queue and whose active generation is set."""

    def __init__(self, *validators: FakeValidator) -> None:
        self.queue = list(validators)
        self.made: list[Candidate] = []
        self.generation: int | None = None
        self.book = AttemptBook(self._make, lambda owner, env: self.generation,
                                pending_seconds=PENDING, choose_seconds=CHOOSE,
                                handle_bytes=32, shown_digits=4, digest_key=DIGEST_KEY)

    def _make(self, candidate: Candidate) -> Validator:
        self.made.append(candidate)
        return self.queue.pop(0)


def approved(*accounts: BrokerAccount) -> FakeValidator:
    return FakeValidator([TokenState.APPROVED], list(accounts))


def test_candidate_never_shows_its_parts():
    text = repr(KEY) + str(KEY)
    assert "APPKEY" not in text and "SECRET" not in text
    assert KEY.last4 == "7Q2F"
    with pytest.raises(EnrollmentRefused):
        Candidate(" ", "x")


@pytest.mark.parametrize("bad", ["a'b", "a\nb", "a\0b", "\u043a\u043b\u044e\u0447"])
def test_a_key_the_bots_start_could_not_read_back_is_refused(bad):
    for parts in ((bad, "secret"), ("key", bad)):
        with pytest.raises(EnrollmentRefused, match="a character no key has"):
            Candidate(*parts)


def test_approved_key_offers_only_tradable_accounts_masked():
    b = Book(approved(CASH, MARGIN, SECOND))
    view = b.book.create(OWNER, ENV, KEY, T0)
    assert view.state is AttemptState.VALID
    assert [c.label for c in view.choices] == ["Margin · •••• 4821", "Margin 2 · •••• 5562"]
    shown = repr(view)
    assert "ACC-0000" not in shown and "SECRET" not in shown and "APPKEY" not in shown
    assert len({c.handle for c in view.choices}) == 2


def test_pending_then_approved_then_select_hands_out_one_activation():
    b = Book(FakeValidator([TokenState.PENDING, TokenState.PENDING, TokenState.APPROVED],
                           [MARGIN]))
    view = b.book.create(OWNER, ENV, KEY, T0)
    assert view.state is AttemptState.PENDING
    assert b.book.advance(view.attempt_id, T0 + timedelta(seconds=5)).state \
        is AttemptState.PENDING
    view = b.book.advance(view.attempt_id, T0 + timedelta(seconds=10))
    assert view.state is AttemptState.VALID
    handle = view.choices[0].handle
    act = b.book.select(OWNER, ENV, view.attempt_id, handle, None, T0 + timedelta(seconds=20))
    assert act.account_id == MARGIN.account_id and act.candidate is KEY
    assert act.account_digest == account_digest(DIGEST_KEY, OWNER, ENV, MARGIN.account_id)
    assert act.account_digest != account_digest(b"other-key", OWNER, ENV, MARGIN.account_id)
    assert act.expected_generation is None
    assert "ACC-0000" not in repr(act) and "SECRET" not in repr(act)
    # The handle is consumed: a second use (a duplicate callback) is refused.
    with pytest.raises(EnrollmentRefused, match="selected"):
        b.book.select(OWNER, ENV, view.attempt_id, handle, None, T0 + timedelta(seconds=21))


def test_the_activation_shows_the_account_that_was_chosen():
    for index, shown in enumerate(["••••4821", "••••5562"]):
        b = Book(approved(CASH, MARGIN, SECOND))
        view = b.book.create(OWNER, ENV, KEY, T0)
        act = b.book.select(OWNER, ENV, view.attempt_id, view.choices[index].handle, None, T0)
        assert act.account_label == shown


def test_not_approved_in_time_expires_and_drops_the_key():
    b = Book(FakeValidator([TokenState.PENDING]))
    view = b.book.create(OWNER, ENV, KEY, T0)
    view = b.book.advance(view.attempt_id, T0 + timedelta(seconds=PENDING))
    assert view.state is AttemptState.EXPIRED
    assert view.cause == "not approved in the broker app in time"
    assert b.book._attempts[view.attempt_id].candidate is None


def test_an_approved_key_whose_accounts_never_come_is_not_called_unapproved():
    b = Book(FakeValidator([TokenState.PENDING, TokenState.LISTING, TokenState.LISTING]))
    view = b.book.create(OWNER, ENV, KEY, T0)
    assert b.book.advance(view.attempt_id, T0).state is AttemptState.PENDING
    view = b.book.advance(view.attempt_id, T0 + timedelta(seconds=PENDING))
    assert (view.state, view.cause) \
        == (AttemptState.EXPIRED, "approved, but the broker gave no account list in time")


def test_valid_attempt_expires_when_nobody_chooses():
    b = Book(approved(MARGIN))
    view = b.book.create(OWNER, ENV, KEY, T0)
    handle = view.choices[0].handle
    late = T0 + timedelta(seconds=CHOOSE)
    with pytest.raises(EnrollmentRefused, match="expired"):
        b.book.select(OWNER, ENV, view.attempt_id, handle, None, late)


def test_refused_key_and_key_without_tradable_account():
    b = Book(FakeValidator([TokenState.REFUSED]), approved(CASH))
    assert b.book.create(OWNER, ENV, KEY, T0).cause == "the broker refused the key"
    assert b.book.create(OWNER, ENV, KEY, T0).cause == \
        "the key reaches no account the bot can trade"


def test_a_newer_attempt_supersedes_and_a_late_approval_is_ignored():
    first = FakeValidator([TokenState.PENDING, TokenState.APPROVED], [MARGIN])
    b = Book(first, FakeValidator([TokenState.PENDING]))
    old = b.book.create(OWNER, ENV, KEY, T0)
    new = b.book.create(OWNER, ENV, Candidate("OTHER-KEY-AAAA", "other"), T0)
    late = b.book.advance(old.attempt_id, T0 + timedelta(seconds=5))
    assert late.state is AttemptState.SUPERSEDED and not late.choices
    assert first.calls == 1  # never polled again after it was replaced
    assert b.book.latest(OWNER, ENV).attempt_id == new.attempt_id


def test_two_replacements_at_once_only_the_latest_can_select():
    b = Book(approved(MARGIN), approved(SECOND))
    one = b.book.create(OWNER, ENV, KEY, T0)
    two = b.book.create(OWNER, ENV, Candidate("OTHER-KEY-BBBB", "other"), T0)
    with pytest.raises(EnrollmentRefused, match="newer attempt"):
        b.book.select(OWNER, ENV, one.attempt_id, one.choices[0].handle, None, T0)
    act = b.book.select(OWNER, ENV, two.attempt_id, two.choices[0].handle, None, T0)
    assert act.account_id == SECOND.account_id


def test_removal_supersedes_so_a_late_result_cannot_activate():
    b = Book(approved(MARGIN))
    view = b.book.create(OWNER, ENV, KEY, T0)
    b.book.supersede(OWNER, ENV)
    with pytest.raises(EnrollmentRefused):
        b.book.select(OWNER, ENV, view.attempt_id, view.choices[0].handle, None, T0)
    assert b.book.latest(OWNER, ENV) is None


def test_handle_from_another_attempt_owner_or_environment_is_refused():
    b = Book(approved(MARGIN), approved(MARGIN))
    paper = b.book.create(OWNER, ENV, KEY, T0)
    live = b.book.create(OWNER, "production", KEY, T0)
    with pytest.raises(EnrollmentRefused, match="not one this attempt offered"):
        b.book.select(OWNER, ENV, paper.attempt_id, live.choices[0].handle, None, T0)
    with pytest.raises(EnrollmentRefused, match="another owner"):
        b.book.select("2", ENV, paper.attempt_id, paper.choices[0].handle, None, T0)
    with pytest.raises(EnrollmentRefused, match="no such attempt"):
        b.book.select(OWNER, ENV, "made-up", paper.choices[0].handle, None, T0)


def test_selection_refused_when_the_active_generation_changed():
    b = Book(approved(MARGIN))
    b.generation = 3
    view = b.book.create(OWNER, ENV, KEY, T0)
    handle = view.choices[0].handle
    with pytest.raises(EnrollmentRefused, match="active key changed"):
        b.book.select(OWNER, ENV, view.attempt_id, handle, 2, T0)
    b.generation = 4  # changed underneath, e.g. another activation finished meanwhile
    with pytest.raises(EnrollmentRefused, match="active key changed"):
        b.book.select(OWNER, ENV, view.attempt_id, handle, 3, T0)
    b.generation = 3
    assert b.book.select(OWNER, ENV, view.attempt_id, handle, 3, T0).expected_generation == 3


def test_the_validator_has_no_order_operation():
    names = {n for n in dir(Validator) if not n.startswith("_")}
    assert names == {"begin", "poll", "accounts", "token"}


class Broken(FakeValidator):
    def __init__(self, where: str) -> None:
        super().__init__([TokenState.PENDING, TokenState.APPROVED], [MARGIN])
        self.where = where

    def begin(self) -> TokenState:
        if self.where == "begin":
            raise RuntimeError("SDK said: token abc123 for ACC-0000-4821")
        return super().begin()

    def poll(self) -> TokenState:
        if self.where == "poll":
            raise RuntimeError("SDK said: token abc123")
        return super().poll()

    def accounts(self):
        if self.where == "accounts":
            raise RuntimeError("SDK said: ACC-0000-4821")
        return super().accounts()


@pytest.mark.parametrize("where", ["begin", "poll", "accounts"])
def test_a_validator_failure_ends_the_attempt_refused_and_drops_the_key(where):
    b = Book(Broken(where))
    view = b.book.create(OWNER, ENV, KEY, T0)
    if view.state is AttemptState.PENDING:
        view = b.book.advance(view.attempt_id, T0 + timedelta(seconds=5))
    assert view.state is AttemptState.REFUSED
    assert view.cause == "the broker check failed"
    assert b.book._attempts[view.attempt_id].candidate is None


def test_an_account_id_too_short_to_mask_is_refused_not_shown():
    b = Book(approved(BrokerAccount("4821", "4821", "Margin", tradable=True)))
    view = b.book.create(OWNER, ENV, KEY, T0)
    assert view.state is AttemptState.REFUSED and "4821" not in repr(view)


@pytest.mark.parametrize("bad", [
    {"pending_seconds": 0}, {"choose_seconds": -1}, {"handle_bytes": 0},
    {"shown_digits": 0}, {"shown_digits": True}, {"pending_seconds": 1.5},
    {"digest_key": b""},
])
def test_bad_durations_sizes_and_key_are_refused(bad):
    args = {"pending_seconds": PENDING, "choose_seconds": CHOOSE, "handle_bytes": 32,
            "shown_digits": 4, "digest_key": DIGEST_KEY, **bad}
    with pytest.raises(EnrollmentConfigError):
        AttemptBook(lambda c: approved(MARGIN), lambda o, e: None, **args)


def test_ended_attempts_are_forgotten_when_a_new_one_starts():
    b = Book(FakeValidator([TokenState.REFUSED]), approved(MARGIN), approved(MARGIN))
    first = b.book.create(OWNER, ENV, KEY, T0)
    b.book.create(OWNER, ENV, KEY, T0)
    b.book.create(OWNER, ENV, KEY, T0)
    assert first.attempt_id not in b.book._attempts
    assert len(b.book._attempts) == 2  # the superseded second one and the latest
