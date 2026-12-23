"""The Live fence around a sender: what is sent, what is refused, and how lost answers settle.
The adapter is played by `Sender`, which wraps the fake broker the way the Webull adapter does."""


from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from tickr import config
from tickr.broker.base import OrderNotFound, OutcomeUnknown, RateLimited, Refused
from tickr.broker.fake import FakeBroker
from tickr.live import authorize, control, dispatch, fence
from tickr.live.dispatch import Kind
from tickr.types import OrderRequest, OrderType, Position, Side, TimeInForce, TradingSession

from .test_authorize import NOW, commit, repo  # noqa: F401 - the fixture

PRICE = Decimal(10)
WAIT = timedelta(seconds=40)


class Sender:
    def __init__(self, cfg, store):
        self.broker = FakeBroker()
        self.now = NOW
        self.fence = fence.LiveFence(store, cfg, lambda: self.now, WAIT)
        self.reads = 0

    def _read(self):
        self.reads += 1
        return self.broker.positions(), self.broker.open_orders()

    def tick(self, seconds=1):
        self.now += timedelta(seconds=seconds)

    def place(self, cid, side=Side.BUY, kind=OrderType.LIMIT, quantity=10):
        self.tick()
        request = OrderRequest(cid, "AAA", side, kind, Decimal(quantity), TimeInForce.DAY,
                               TradingSession.REGULAR, limit_price=PRICE,
                               stop_price=PRICE if kind is OrderType.STOP_LOSS else None)
        with self.fence.admitting(Kind.PLACE, cid, request, self._read):
            self.broker.place(request)

    def stop(self, cid, quantity=10):
        self.place(cid, Side.SELL, OrderType.STOP_LOSS, quantity)

    def cancel(self, cid):
        self.tick()
        with self.fence.admitting(Kind.CANCEL, cid, None, self._read):
            self.broker.cancel(cid)

    def trail(self, cid, quantity=10):
        self.tick()
        with self.fence.admitting(Kind.AMEND, cid, None, self._read):
            self.broker.replace_stop_price(cid, Decimal(quantity), PRICE + 1)

    def detail(self, cid):
        self.tick()
        with self.fence.reading(cid) as found:
            found.append(self.broker.order_detail(cid))


@pytest.fixture
def sender(repo, tmp_path):  # noqa: F811
    authorize.write(authorize.draft(repo, repo.environment_name, NOW))
    return Sender(repo, control.Store(tmp_path / "live.sqlite3"))


def arm(sender):
    """Turn the switch on, as a confirmed intent does (tests/live/test_control.py)."""
    now = sender.fence.authority()
    with sender.fence._store.transaction() as db:
        control.Store.read_switch(db, now.environment)
        control.Store.advance(db, now.environment, control.State.ON, (
            now.owner, now.account_digest, now.generation, 1, now.limits_digest, None,
            now.authorization_revision))


def open_position(sender):
    arm(sender)
    sender.place("ap-e1")
    sender.broker.fill("ap-e1", Decimal(10), PRICE)
    sender.stop("ap-s1")


def waiting(sender):
    return dispatch.unresolved(sender.fence._store, sender.fence.config.environment_name)


def refused(act, code):
    with pytest.raises(Refused) as caught:
        act()
    assert caught.value.code == code


def test_before_live_is_on_nothing_is_sent(sender):
    refused(lambda: sender.place("ap-e1"), "live_off")
    refused(lambda: sender.stop("ap-s1"), "live_off")
    refused(lambda: sender.cancel("ap-s1"), "not_a_bot_order")
    assert sender.broker.sent == []


def test_while_on_sends_pass_without_another_broker_read(sender):
    open_position(sender)
    sender.trail("ap-s1")
    sender.cancel("ap-s1")
    assert (sender.reads, waiting(sender)) == (0, [])


def test_after_off_the_position_is_still_protected_and_closed(sender):
    open_position(sender)
    sender.fence._store.off(sender.fence.config.environment_name)
    refused(lambda: sender.place("ap-e2"), "entries_stopped")
    sender.trail("ap-s1")
    refused(lambda: sender.place("ap-x1", Side.SELL), "over_reconciled_quantity")
    sender.cancel("ap-s1")
    sender.place("ap-x1", Side.SELL)
    assert [r.client_order_id for r in sender.broker.sent] == ["ap-e1", "ap-s1", "ap-x1"]


def test_a_fill_that_comes_after_the_switch_is_off_gets_its_stop(sender):
    open_position(sender)
    store, name = sender.fence._store, sender.fence.config.environment_name
    store.off(name)
    store.finish_off(name, control.Flat("ab" * 32, sender.now + timedelta(seconds=1)))
    sender.tick(5)
    sender.cancel("ap-s1")
    sender.stop("ap-s2")
    refused(lambda: sender.place("ap-e2"), "live_off")


def test_a_changed_money_limit_stops_opening_only(sender):
    open_position(sender)
    cfg = sender.fence.config
    sender.fence.config = replace(cfg, risk=replace(cfg.risk, max_open_positions=1))
    refused(lambda: sender.place("ap-e2"), "entries_stopped")
    sender.trail("ap-s1")


def test_a_key_change_under_way_stops_opening_only(sender):
    open_position(sender)
    commit(sender.fence.config, pending="replace", generation=4, issued=4)
    refused(lambda: sender.place("ap-e2"), "entries_stopped")
    sender.trail("ap-s1")


def test_a_process_that_never_read_its_key_sends_nothing(sender):
    commit(sender.fence.config, pending="replace")
    refused(lambda: sender.stop("ap-s1"), "authority_unknown")


def restarted(sender):
    """The bot's next process: nothing of the last one is known to it."""
    sender.fence = fence.LiveFence(sender.fence._store, sender.fence.config, lambda: sender.now,
                                   WAIT)
    return sender.fence


@pytest.mark.parametrize("pending", ["replace", "remove_when_flat"])
def test_a_restart_during_a_key_change_still_protects_the_position(sender, pending):
    open_position(sender)
    commit(sender.fence.config, pending=pending, generation=3, issued=4)
    restarted(sender)
    refused(lambda: sender.place("ap-e2"), "entries_stopped")
    sender.trail("ap-s1")
    sender.cancel("ap-s1")
    sender.stop("ap-s2")


@pytest.mark.parametrize(("running", "change"), [("4", "replace"), ("3", config.REMOVED_NOW)])
def test_a_restart_on_another_key_or_one_taken_out_sends_nothing(sender, monkeypatch, running,
                                                                 change):
    open_position(sender)
    commit(sender.fence.config, pending=change)
    monkeypatch.setenv(sender.fence.config.environment.generation_variable, running)
    restarted(sender)
    refused(lambda: sender.trail("ap-s1"), "authority_unknown")


def test_the_first_reads_of_a_new_process_settle_what_the_last_one_left(sender):
    arm(sender)
    sender.broker.outcomes.append("unknown")
    with pytest.raises(OutcomeUnknown):
        sender.place("ap-e1")
    restarted(sender)
    sender.detail("ap-e1")
    assert len(waiting(sender)) == 1  # a process that only reads settles nothing
    sender.fence.begin()
    sender.detail("ap-e1")
    assert waiting(sender) == []


def test_a_store_that_is_busy_at_the_start_is_asked_again_at_the_first_send(sender, monkeypatch):
    open_position(sender)
    store = sender.fence._store
    real = store.start_sender

    def locked(*_args):
        raise fence.sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(store, "start_sender", locked)
    restarted(sender).begin()
    monkeypatch.setattr(store, "start_sender", real)
    sender.trail("ap-s1")


def test_a_store_that_is_busy_at_the_start_is_asked_again_at_the_next_read(sender, monkeypatch):
    arm(sender)
    sender.broker.outcomes.append("unknown")
    with pytest.raises(OutcomeUnknown):
        sender.place("ap-e1")
    store = sender.fence._store
    real = store.start_sender

    def locked(*_args):
        raise fence.sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(store, "start_sender", locked)
    restarted(sender).begin()
    sender.detail("ap-e1")  # still busy: the read itself goes on
    assert len(waiting(sender)) == 1
    monkeypatch.setattr(store, "start_sender", real)
    sender.detail("ap-e1")
    assert waiting(sender) == []


def test_a_sell_is_never_sized_on_an_old_read(sender):
    open_position(sender)
    sender.fence._store.off(sender.fence.config.environment_name)
    refused(lambda: sender.place("ap-x1", Side.SELL), "over_reconciled_quantity")
    assert sender.reads == 1  # it shows the ten shares
    sender.broker.holdings["AAA"] = Position("AAA", Decimal(4), PRICE)  # sold elsewhere
    sender.tick(sender.fence.config.live.holding_max_age_seconds)
    refused(lambda: sender.trail("ap-s1"), "over_reconciled_quantity")


def test_orders_under_the_probe_prefix_are_the_bots(sender):
    arm(sender)
    prefix = sender.fence.config.orders.probe_client_order_id_prefix
    assert not prefix.startswith(sender.fence.config.orders.client_order_id_prefix)
    sender.place(f"{prefix}e1")
    sender.fence._store.off(sender.fence.config.environment_name)
    sender.cancel(f"{prefix}e1")


def test_a_newer_sender_ends_the_older_one(sender):
    open_position(sender)
    newer = fence.LiveFence(sender.fence._store, sender.fence.config, lambda: sender.now, WAIT)
    sender.trail("ap-s1")  # building a reader fences nobody
    newer.start()
    refused(lambda: sender.trail("ap-s1"), "old_sender")


@pytest.mark.parametrize("outcome", ["refuse", "rate-limited"])
def test_an_order_that_was_not_made_is_settled(sender, outcome):
    arm(sender)
    sender.broker.outcomes.append(outcome)
    with pytest.raises((Refused, RateLimited)):
        sender.place("ap-e1")
    assert waiting(sender) == []


def test_a_lost_answer_is_settled_by_detail_and_never_sent_again(sender):
    arm(sender)
    sender.broker.outcomes.append("unknown")
    for _ in range(2):  # the second time it is refused as sent before
        with pytest.raises(OutcomeUnknown):
            sender.place("ap-e1")
    assert len(sender.broker.sent) == 1 and len(waiting(sender)) == 1
    sender.detail("ap-e1")
    assert waiting(sender) == []


def test_a_lost_order_counts_as_absent_only_once_it_cannot_arrive(sender):
    arm(sender)
    sender.broker.outcomes.append("unknown-lost")
    with pytest.raises(OutcomeUnknown):
        sender.place("ap-e1")
    for wait, left in ((0, 1), (WAIT.total_seconds(), 0)):
        sender.tick(wait)
        with pytest.raises(OrderNotFound):
            sender.detail("ap-e1")
        assert len(waiting(sender)) == left


def test_a_lost_change_waits_for_a_late_read(sender):
    open_position(sender)
    sender.broker.replace_outcomes.append("unknown-lost")
    with pytest.raises(OutcomeUnknown):
        sender.trail("ap-s1")
    sender.detail("ap-s1")
    assert len(waiting(sender)) == 1
    sender.tick(WAIT.total_seconds())
    sender.detail("ap-s1")
    assert waiting(sender) == []


def test_a_locked_store_or_a_failed_read_means_not_sent(sender, monkeypatch):
    open_position(sender)
    sender.fence._store.off(sender.fence.config.environment_name)
    monkeypatch.setattr(sender, "_read", lambda: (_ for _ in ()).throw(RateLimited("429")))
    with pytest.raises(RateLimited):
        sender.trail("ap-s1")

    def locked(*_args):
        raise fence.sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(dispatch, "admit", locked)
    with pytest.raises(RateLimited):
        sender.trail("ap-s1")
    assert sender.broker.replaced == [] and len(sender.broker.sent) == 2


def test_an_answer_the_store_did_not_take_is_kept_and_settled_later(sender, monkeypatch):
    arm(sender)
    real = dispatch.resolve

    def locked(*_args):
        raise fence.sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(dispatch, "resolve", locked)
    sender.place("ap-e1")  # the engine still hears that the order was made
    assert len(waiting(sender)) == 1
    monkeypatch.setattr(dispatch, "resolve", real)
    sender.place("ap-e2")
    assert waiting(sender) == []


def test_the_adapter_has_a_fence_exactly_where_authorization_is_required(repo, monkeypatch):  # noqa: F811
    from tickr.broker.webull import live_fence

    assert live_fence(repo) is not None
    other = next(n for n, e in repo.environments.items() if not e.requires_owner_authorization)
    assert live_fence(replace(repo, run=replace(repo.run, environment=other))) is None


def test_a_store_other_accounts_can_open_is_refused(tmp_path):
    path = tmp_path / "live.sqlite3"
    control.Store(path)
    path.chmod(0o640)
    with pytest.raises(RuntimeError, match="other accounts"):
        control.Store(path)


def test_old_records_are_forgotten_and_open_ones_kept(sender):
    arm(sender)
    sender.place("ap-e1")
    sender.broker.outcomes.append("unknown")
    with pytest.raises(OutcomeUnknown):
        sender.place("ap-e2")
    store, name = sender.fence._store, sender.fence.config.environment_name
    store.prune(sender.now + timedelta(days=1))
    assert dispatch.placed(store, name, "ap-e1") is None
    assert len(waiting(sender)) == 1


