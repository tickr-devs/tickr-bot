"""choose-account in the running bot: refused while the bot holds anything, applied through the
choice file and a restart, and the start's fence when the chosen account is gone."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
from baseline import load_baseline

from tickr.api import contract as api
from tickr.api import reasons
from tickr.broker.base import AccountChoice, BrokerError
from tickr.broker.choice import read_choice, write_choice
from tickr.broker.fake import FakeBroker
from tickr.calendar import NEW_YORK, SessionCalendar
from tickr.config import GateResult
from tickr.engine.core import Engine, Fence
from tickr.runtime import account_choice, service
from tickr.runtime.account import AccountReads
from tickr.runtime.alerts import AlertKind
from tickr.runtime.restartrequest import RequestCause, request_path
from tickr.runtime.watch import ALERT_AT_ONCE, FENCE_ALERTS
from tickr.store import Store

ROOT = Path(__file__).resolve().parents[2]
CFG = load_baseline()
CALENDAR = SessionCalendar.load((ROOT / CFG.session.calendar_file).parent)
MONDAY_11 = datetime(2026, 11, 16, 11, 0, tzinfo=NEW_YORK)
IN_USE, MARGIN, CASH = "a" * 64, "b" * 64, "c" * 64


class Chooser(FakeBroker):
    """A fake broker whose key lists three accounts: the one traded, another margin account and
    a cash account."""

    def __init__(self, missing: bool = False) -> None:
        super().__init__()
        self.missing = missing
        self.list_fails = False

    def account_choices(self) -> list[AccountChoice]:
        if self.list_fails:
            raise BrokerError("list down")
        return [AccountChoice(IN_USE, "Individual Margin", "4821", True, True),
                AccountChoice(MARGIN, "Individual Margin", "5502", True, False),
                AccountChoice(CASH, "Individual Cash", "7310", False, False)]

    @property
    def chosen_missing(self) -> bool:
        return self.missing


class Bot:
    def __init__(self, tmp_path: Path, broker: Chooser | None = None, cfg=None,
                 control: bool = True) -> None:
        self.cfg = cfg or replace(CFG, root=tmp_path)
        self.broker = broker or Chooser()
        self.now = MONDAY_11
        self.store = Store.open(tmp_path / "db.sqlite3", busy_timeout_seconds=0,
                                now=lambda: self.now)
        self.engine = Engine(self.store, self.broker, self.cfg, "svc00001",
                             lambda: GateResult(True, "t"), clock=lambda: 0.0)
        self.reads = AccountReads(self.broker, 60.0, lambda: self.now)
        self.paths = service.ServicePaths(tmp_path / "status.json", tmp_path / "cmd" / "inbox",
                                          tmp_path / "cmd" / "processed",
                                          broker_accounts=tmp_path / "broker-accounts.json")
        self.service = service.Service(self.engine, now=lambda: self.now, calendar=CALENDAR,
                                       strategy=service.strategy_id(CFG), paths=self.paths,
                                       account_reads=self.reads)
        if control:
            Path(request_path(self.cfg)).parent.mkdir(parents=True, exist_ok=True)

    def choose(self, handle: str) -> api.CommandRecord:
        self.now += timedelta(seconds=1)
        cmd = api.new_command(api.CommandKind.CHOOSE_ACCOUNT, self.now, "test", account=handle)
        api.write_command(self.paths.inbox, cmd)
        self.service.process_commands()
        return next(r for r in self.service.status().recent_commands
                    if r.command_id == cmd.command_id)

    def accounts(self) -> api.BrokerAccountsV1:
        self.service.account_choices.write(False)
        return api.read_broker_accounts(self.paths.broker_accounts)


def test_before_the_list_is_read_a_choice_is_refused(tmp_path):
    bot = Bot(tmp_path)
    rec = bot.choose(MARGIN)
    assert (rec.outcome, rec.cause) == (api.CommandOutcome.REFUSED, account_choice.NOT_READ)
    doc = bot.accounts()
    assert doc.accounts == () and doc.switch_blocked is api.AccountSwitchBlock.LIST_NOT_READ


def test_a_failed_list_read_is_journaled_once_and_keeps_the_last_good_list(tmp_path):
    bot = Bot(tmp_path)
    bot.reads.read_once()
    bot.broker.list_fails = True
    bot.reads.read_once()
    bot.reads.read_once()
    assert len(bot.accounts().accounts) == 3
    bot.reads.journal_failures(bot.engine)
    assert len(bot.store.journal("accounts-read-failed")) == 1


def test_choosing_another_account_records_it_fences_entries_and_asks_for_a_restart(tmp_path):
    bot = Bot(tmp_path)
    bot.reads.read_once()
    doc = bot.accounts()
    assert [(a.label, a.number_last4, a.tradable, a.in_use, a.chosen) for a in doc.accounts] == [
        ("Individual Margin", "4821", True, True, False),
        ("Individual Margin", "5502", True, False, False),
        ("Individual Cash", "7310", False, False, False)]
    assert doc.switch_blocked is None and not doc.chosen_missing
    rec = bot.choose(MARGIN)
    assert (rec.outcome, rec.cause) == (api.CommandOutcome.DONE, None)
    assert read_choice(bot.cfg) == MARGIN
    request = json.loads(Path(request_path(bot.cfg)).read_text("utf-8"))
    assert request["cause"] == account_choice.RESTART_CAUSE
    assert str(Fence.ACCOUNT_CHANGING) in bot.engine.fences()
    cause = dict((n, c) for n, c, _ in bot.engine.fence_rows())[str(Fence.ACCOUNT_CHANGING)]
    assert reasons.fence_reason(str(Fence.ACCOUNT_CHANGING), cause).code == \
        "account_change_pending"
    after = bot.accounts()
    assert after.switch_blocked is api.AccountSwitchBlock.STOPPING
    assert [a.chosen for a in after.accounts] == [False, True, False]
    assert bot.choose(IN_USE).outcome is api.CommandOutcome.REFUSED  # one change per restart


def test_the_next_start_clears_the_changing_fence(tmp_path):
    bot = Bot(tmp_path)
    bot.reads.read_once()
    bot.choose(MARGIN)
    again = Bot(tmp_path / "x", cfg=bot.cfg)  # another run on the same choice
    again.engine = bot.engine
    choices = account_choice.AccountChoices(bot.cfg, bot.engine, again.reads, None,
                                            lambda: bot.now)
    choices.start()
    assert str(Fence.ACCOUNT_CHANGING) not in bot.engine.fences()


def test_a_choice_is_refused_while_the_bot_has_an_open_trade(tmp_path):
    bot = Bot(tmp_path)
    bot.reads.read_once()
    bot.engine.open_trade("ABC", D(2), D(10), D("9.80"), D(1))
    rec = bot.choose(MARGIN)
    assert rec.outcome is api.CommandOutcome.REFUSED
    assert rec.cause == account_choice.TRADES_OPEN.format(trades=1, orders=1)
    assert bot.accounts().switch_blocked is api.AccountSwitchBlock.TRADES_OPEN
    assert read_choice(bot.cfg) is None and not Path(request_path(bot.cfg)).exists()


def test_an_account_the_bot_does_not_trade_or_not_listed_is_refused(tmp_path):
    bot = Bot(tmp_path)
    bot.reads.read_once()
    cash = bot.choose(CASH)
    assert cash.cause == account_choice.NOT_TRADABLE.format(label="Individual Cash")
    gone = bot.choose("d" * 64)
    assert gone.cause == account_choice.NOT_LISTED
    assert read_choice(bot.cfg) is None


def test_choosing_the_account_in_use_records_it_without_a_restart(tmp_path):
    bot = Bot(tmp_path)
    bot.reads.read_once()
    assert bot.choose(IN_USE).outcome is api.CommandOutcome.DONE
    assert read_choice(bot.cfg) == IN_USE
    assert not Path(request_path(bot.cfg)).exists()
    assert str(Fence.ACCOUNT_CHANGING) not in bot.engine.fences()


def test_a_restart_that_cannot_be_asked_for_puts_the_old_choice_back(tmp_path):
    cfg = replace(CFG, root=tmp_path)
    write_choice(cfg, IN_USE)  # chosen before this run started
    bot = Bot(tmp_path, cfg=cfg, control=False)
    bot.reads.read_once()
    rec = bot.choose(MARGIN)
    assert rec.outcome is api.CommandOutcome.REFUSED
    assert rec.cause.startswith("the restart that applies the choice could not be asked for")
    assert read_choice(bot.cfg) == IN_USE
    assert str(Fence.ACCOUNT_CHANGING) not in bot.engine.fences()


def test_an_authorized_environment_never_changes_its_account_here(tmp_path):
    base = replace(CFG, root=tmp_path)
    env = replace(base.environment, requires_owner_authorization=True)
    cfg = replace(base, environments={**base.environments, base.environment_name: env})
    bot = Bot(tmp_path, cfg=cfg)
    bot.reads.read_once()
    assert bot.choose(MARGIN).cause == account_choice.AUTHORIZED
    assert bot.accounts().switch_blocked is api.AccountSwitchBlock.AUTHORIZED_ENVIRONMENT


def test_a_chosen_account_missing_at_the_start_fences_entries_until_one_is_chosen(tmp_path):
    bot = Bot(tmp_path, broker=Chooser(missing=True))
    bot.service.account_choices.start()
    rows = {n: c for n, c, _ in bot.engine.fence_rows()}
    assert reasons.fence_reason(str(Fence.BROKER_ACCOUNT), rows[str(Fence.BROKER_ACCOUNT)]
                                ).code == "account_chosen_missing"
    bot.reads.read_once()
    assert bot.accounts().chosen_missing
    assert bot.choose(IN_USE).outcome is api.CommandOutcome.DONE  # the account traded now
    assert str(Fence.BROKER_ACCOUNT) not in bot.engine.fences()
    assert not bot.accounts().chosen_missing


def test_a_broker_without_accounts_to_choose_writes_an_empty_list(tmp_path):
    cfg = replace(CFG, root=tmp_path)
    store = Store.open(tmp_path / "db.sqlite3", busy_timeout_seconds=0, now=lambda: MONDAY_11)
    engine = Engine(store, FakeBroker(), cfg, "svc00001", lambda: GateResult(True, "t"),
                    clock=lambda: 0.0)
    reads = AccountReads(engine.broker, 60.0, lambda: MONDAY_11)
    reads.read_once()
    choices = account_choice.AccountChoices(cfg, engine, reads, tmp_path / "b.json",
                                            lambda: MONDAY_11)
    choices.start()
    assert not engine.fences()
    doc = choices.document(False)
    assert doc.accounts == () and doc.switch_blocked is api.AccountSwitchBlock.LIST_NOT_READ


def test_the_cause_is_rewritten_when_the_open_trades_change(tmp_path, monkeypatch):
    bot = Bot(tmp_path)
    bot.reads.read_once()
    bot.engine.open_trade("ABC", D(2), D(10), D("9.80"), D(1))
    first = bot.accounts().switch_blocked_cause
    live = bot.engine.live_orders()
    monkeypatch.setattr(bot.engine, "live_orders", lambda: live * 2)  # a stop joins the entry
    assert bot.accounts().switch_blocked_cause != first
    assert bot.accounts().switch_blocked_cause == account_choice.TRADES_OPEN.format(
        trades=1, orders=2)


def test_a_choice_is_refused_while_a_stop_or_close_and_stop_runs(tmp_path):
    bot = Bot(tmp_path)
    bot.reads.read_once()
    bot.service._closing = (api.new_command(api.CommandKind.STOP_BOT, bot.now, "test"),
                            frozenset())
    assert bot.choose(MARGIN).cause == account_choice.STOPPING
    bot.service._closing = None
    bot.service.stopped_by = "stop-1"
    assert bot.service.account_choices.choose(MARGIN, bot.service._stopping()) == \
        account_choice.STOPPING
    assert read_choice(bot.cfg) is None


def test_a_choice_that_cannot_be_written_is_refused_with_nothing_changed(tmp_path, monkeypatch):
    bot = Bot(tmp_path)
    bot.reads.read_once()

    def refuse(config, handle):
        raise PermissionError("read-only")

    monkeypatch.setattr(account_choice, "write_choice", refuse)
    rec = bot.choose(MARGIN)
    assert rec.cause == account_choice.CHOICE_NOT_WRITTEN.format(error="PermissionError")
    assert not Path(request_path(bot.cfg)).exists()
    assert str(Fence.ACCOUNT_CHANGING) not in bot.engine.fences()


def test_when_the_old_choice_cannot_be_put_back_the_fence_stays_until_the_restart(
        tmp_path, monkeypatch):
    bot = Bot(tmp_path, control=False)
    bot.reads.read_once()

    def refuse(config, previous):
        raise OSError("disk")

    monkeypatch.setattr(account_choice, "restore_choice", refuse)
    rec = bot.choose(MARGIN)
    assert rec.outcome is api.CommandOutcome.REFUSED
    assert "could not be put back (OSError), so it applies at the next start" in rec.cause
    assert read_choice(bot.cfg) == MARGIN  # what the next start trades
    assert str(Fence.ACCOUNT_CHANGING) in bot.engine.fences()
    assert bot.accounts().switch_blocked is api.AccountSwitchBlock.STOPPING


def test_a_failed_broker_accounts_write_is_journaled_once_per_stretch(tmp_path):
    bot = Bot(tmp_path)
    os.makedirs(bot.paths.broker_accounts)  # a folder where the file goes: every write fails
    choices = bot.service.account_choices
    bot.reads.read_once()
    choices.write(False)
    bot.now += timedelta(minutes=1)
    bot.reads.read_once()
    choices.write(False)
    assert len(bot.store.journal(account_choice.ACCOUNTS_WRITE_FAILED)) == 1
    os.rmdir(bot.paths.broker_accounts)
    choices.write(False)
    assert api.read_broker_accounts(bot.paths.broker_accounts).accounts
    os.remove(bot.paths.broker_accounts)
    os.makedirs(bot.paths.broker_accounts)
    bot.now += timedelta(minutes=1)
    bot.reads.read_once()
    choices.write(False)
    assert len(bot.store.journal(account_choice.ACCOUNTS_WRITE_FAILED)) == 2


def test_a_missing_chosen_account_alerts_at_once():
    assert FENCE_ALERTS[Fence.BROKER_ACCOUNT] is AlertKind.BROKER_READS_FAILING
    assert Fence.BROKER_ACCOUNT in ALERT_AT_ONCE
    assert Fence.ACCOUNT_CHANGING not in FENCE_ALERTS  # an asked-for change is no alarm


def test_a_missing_chosen_account_with_open_trades_refuses_the_start(tmp_path):
    first = Bot(tmp_path)
    first.engine.open_trade("ABC", D(2), D(10), D("9.80"), D(1))
    with pytest.raises(account_choice.AccountChoiceRefused, match="1 open trade"):
        account_choice.AccountChoices(first.cfg, Engine(
            first.store, Chooser(missing=True), first.cfg, "svc00002",
            lambda: GateResult(True, "t"), clock=lambda: 0.0), None, None, lambda: MONDAY_11)


def _orders_only(engine: Engine, monkeypatch) -> None:
    """One live order and no open trade, as after a trade closed whose cancel is unconfirmed."""
    orders = engine.live_orders()[:1]
    assert orders
    monkeypatch.setattr(engine, "trades", lambda: [])
    monkeypatch.setattr(engine, "live_orders", lambda: orders)


def test_a_live_order_without_an_open_trade_refuses_a_choice(tmp_path, monkeypatch):
    bot = Bot(tmp_path)
    bot.reads.read_once()
    bot.engine.open_trade("ABC", D(2), D(10), D("9.80"), D(1))
    _orders_only(bot.engine, monkeypatch)
    rec = bot.choose(MARGIN)
    assert rec.outcome is api.CommandOutcome.REFUSED
    assert rec.cause == account_choice.TRADES_OPEN.format(trades=0, orders=1)
    assert read_choice(bot.cfg) is None


def test_a_missing_chosen_account_with_a_live_order_refuses_the_start(tmp_path, monkeypatch):
    first = Bot(tmp_path)
    first.engine.open_trade("ABC", D(2), D(10), D("9.80"), D(1))
    engine = Engine(first.store, Chooser(missing=True), first.cfg, "svc00002",
                    lambda: GateResult(True, "t"), clock=lambda: 0.0)
    _orders_only(engine, monkeypatch)
    with pytest.raises(account_choice.AccountChoiceRefused, match="0 open trade.*1 live order"):
        account_choice.AccountChoices(first.cfg, engine, None, None, lambda: MONDAY_11)


@pytest.mark.parametrize(("text", "expected"), (
    (account_choice.AUTHORIZED, (("account_authorized_environment", {}),)),
    (account_choice.NOT_READ, (("account_list_not_read", {}),)),
    (account_choice.STOPPING, (("bot_stopping", {}),)),
    (account_choice.TRADES_OPEN.format(trades=1, orders=2),
     (("account_trades_open", {"trades": "1", "orders": "2"}),)),
    (account_choice.NOT_LISTED, (("account_not_listed", {}),)),
    (account_choice.NOT_TRADABLE.format(label="Individual Cash"),
     (("account_not_tradable", {"label": "Individual Cash"}),)),
    (account_choice.CHOICE_NOT_WRITTEN.format(error="PermissionError"),
     (("account_choice_not_written", {"error": "PermissionError"}),)),
    *((account_choice.RESTART_REFUSED.format(cause=cause),
       (("account_restart_not_asked", {"cause": str(cause)}),)) for cause in RequestCause),
    (account_choice.RESTART_REFUSED.format(cause=RequestCause.WRITE_FAILED)
     + "; the old choice could not be put back (OSError), so it applies at the next start and "
       "no new entry goes out until then",
     (("account_restart_not_asked", {"cause": "write-failed"}),
      ("account_choice_kept", {"error": "OSError"}))),
))
def test_every_refusal_of_a_choice_reads_as_its_code(text, expected):
    """The apps say a refused choice in the reader's language, never in the bot's words."""
    assert tuple((r.code, r.params) for r in reasons.prose_reasons(text)) == expected
