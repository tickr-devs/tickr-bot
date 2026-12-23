"""The bot's step of the Live switch: it changes environments only with nothing open, stops
entries while it waits, and ends a wind-down (runtime/live_switch.py)."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from tickr import cli, config
from tickr.api.__main__ import follow_environment
from tickr.config import GateResult
from tickr.engine.core import Engine
from tickr.live import authorize, control
from tickr.live.control import State, Winding
from tickr.live.environments import open_store
from tickr.lock import SingleInstanceLock
from tickr.runtime import live_switch
from tickr.runtime.live_switch import LiveSwitch
from tickr.runtime.restartrequest import request_path
from tickr.store import Store
from tickr.types import OrderType, Side

from .test_authorize import NOW, commit, repo  # noqa: F401 - the fixture
from .test_fence import PRICE, Sender, arm


class Bot:
    """A bot in the environment `cfg` runs, with the control store of `sender`."""

    def __init__(self, cfg, tmp_path, sender, live):
        self.sender = sender
        self.engine = Engine(Store.open(cfg.database, busy_timeout_seconds=0), sender.broker, cfg,
                             "svc00001", lambda: GateResult(True, "t"), clock=lambda: 0.0)
        self.switch = LiveSwitch(self.engine, sender.fence._store, sender.fence if live else None,
                                 lambda: sender.now)
        self.request = request_path(cfg)
        self.request.parent.mkdir(parents=True, exist_ok=True)

    def step(self, read=True):
        """One loop pass: the switch, then the broker read of the pass."""
        self.sender.tick()
        self.switch.step()
        if read:
            assert self.engine.reconcile()

    def block(self):
        return self.switch._block


@pytest.fixture
def sender(repo):  # noqa: F811
    authorize.write(authorize.draft(repo, repo.environment_name, NOW))
    return Sender(repo, open_store(repo))


@pytest.fixture
def paper(repo, tmp_path, sender):  # noqa: F811
    (repo.root / repo.run.data_dir / repo.live.environment_file).unlink()
    home = replace(repo, run=replace(repo.run, environment=repo.default_environment))
    return Bot(home, tmp_path, sender, live=False)


@pytest.fixture
def live(repo, tmp_path, sender):  # noqa: F811
    bot = Bot(repo, tmp_path, sender, live=True)
    arm(sender)
    bot.switch.start()
    return bot


def state(bot):
    return bot.sender.fence._store.switch(bot.sender.fence.config.environment_name)


def named(bot):
    cfg = bot.engine.config
    path = cfg.root / cfg.run.data_dir / cfg.live.environment_file
    return path.read_text().strip() if path.exists() else None


def moves(bot):
    return [(r.body["from"], r.body["to"])
            for r in bot.engine.store.journal(live_switch.MOVED)]


def test_live_on_moves_the_paper_bot_once_nothing_is_open(paper, repo, monkeypatch):  # noqa: F811
    paper.step()
    assert (paper.block(), named(paper), paper.request.exists()) == (None, None, False)
    arm(paper.sender)
    monkeypatch.setattr(paper.engine, "live_orders", lambda: ["one"])
    paper.step(read=False)
    assert (paper.block(), named(paper)) == (live_switch.STARTING, None)
    assert not config.environment_moved(paper.engine.config)
    monkeypatch.undo()
    paper.step()
    paper.step()  # asked once
    assert named(paper) == repo.environment_name and paper.request.exists()
    assert moves(paper) == [(repo.default_environment, repo.environment_name)]
    assert config.environment_moved(paper.engine.config)
    assert not config.environment_moved(repo)


def test_off_ends_after_a_read_begun_after_the_last_send_and_the_bot_goes_home(live, repo):  # noqa: F811
    sender, store = live.sender, live.sender.fence._store
    live.step()
    assert live.block() is None
    sender.place("ap-e1")
    sender.broker.fill("ap-e1", Decimal(10), PRICE)
    sender.stop("ap-s1")
    store.off(repo.environment_name)
    live.step()
    assert (live.block(), state(live).state) == (live_switch.TURNING_OFF, State.WINDING_DOWN)
    live.step()
    assert state(live).state is State.WINDING_DOWN  # the bot's stop still works
    sender.cancel("ap-s1")
    sender.place("ap-x1", Side.SELL, OrderType.LIMIT)
    sender.broker.fill("ap-x1", Decimal(10), PRICE)
    live.step(read=False)
    assert state(live).state is State.WINDING_DOWN  # the last read is older than the close
    live.step()
    live.step()
    live.step()
    assert (live.block(), state(live).state) == (live_switch.OFF, State.OFF)
    assert named(live) is None and moves(live) == [(repo.environment_name,
                                                    repo.default_environment)]


def test_off_waits_for_a_working_order_under_the_probe_prefix(live, repo):  # noqa: F811
    order = f"{repo.orders.probe_client_order_id_prefix}e1"
    live.sender.place(order)
    live.sender.fence._store.off(repo.environment_name)
    live.step()
    live.step()
    assert state(live).state is State.WINDING_DOWN
    live.sender.cancel(order)
    live.step()
    live.step()
    assert state(live).state is State.OFF


def test_a_changed_money_limit_waits_for_the_owner_and_never_goes_home(live, repo):  # noqa: F811
    risk = replace(repo.risk, max_daily_loss_usd=repo.risk.max_daily_loss_usd - 1)
    live.switch.adopt(replace(repo, risk=risk))
    for _ in range(3):
        live.step()
    assert (live.block(), state(live).winding) == (live_switch.LIMITS_CHANGED, Winding.LIMITS)
    assert moves(live) == []
    arm(live.sender)  # the owner confirms the new limits
    live.step()
    assert (live.block(), state(live).state) == (None, State.ON)


def test_off_ends_the_wait_for_a_confirmation(live, repo):  # noqa: F811
    risk = replace(repo.risk, max_daily_loss_usd=repo.risk.max_daily_loss_usd - 1)
    live.switch.adopt(replace(repo, risk=risk))
    live.step()
    live.sender.fence._store.off(repo.environment_name)
    for _ in range(3):
        live.step()
    assert state(live).state is State.OFF and named(live) is None


def test_a_key_change_ends_live_and_is_not_undone_by_restoring_it(live, repo, monkeypatch):  # noqa: F811
    was = live.sender.fence.authority()
    monkeypatch.setattr(live.sender.fence, "authority", lambda: replace(was, pending=True))
    live.step(read=False)
    assert state(live).winding is Winding.AUTHORITY
    monkeypatch.undo()
    live.step(read=False)
    assert state(live).state is State.WINDING_DOWN


def test_an_unreadable_switch_stops_entries_in_its_own_environment_only(live, paper, monkeypatch):
    def broken(*_):
        raise sqlite3.OperationalError("locked")
    monkeypatch.setattr(control.Store, "authority_changed", broken)
    monkeypatch.setattr(control.Store, "switch", broken)
    for bot, block in ((live, live_switch.UNREADABLE), (paper, None)):
        bot.step()
        bot.step()
        assert bot.block() == block
        assert len(bot.engine.store.journal(live_switch.MOVE_FAILED)) == 1


def test_an_unreadable_switch_keeps_entries_stopped_once_live_was_seen_on(paper, monkeypatch):
    def broken(*_):
        raise sqlite3.OperationalError("locked")
    arm(paper.sender)
    for open_orders in (["one"], []):  # still waiting, then with the restart asked for
        with monkeypatch.context() as patch:
            patch.setattr(paper.engine, "live_orders", lambda: open_orders)  # noqa: B023
            paper.step(read=False)
        with monkeypatch.context() as patch:
            patch.setattr(control.Store, "switch", broken)
            paper.step(read=False)
        assert paper.block() == live_switch.STARTING
    assert len(moves(paper)) == 1
    paper.sender.fence._store.off(paper.sender.fence.config.environment_name)
    paper.step()
    assert paper.block() == live_switch.STARTING  # the restart is still to come


def test_off_before_the_paper_trade_closes_lets_entries_go_on(paper, monkeypatch):
    arm(paper.sender)
    monkeypatch.setattr(paper.engine, "live_orders", lambda: ["one"])
    paper.step(read=False)
    assert paper.block() == live_switch.STARTING
    store, name = paper.sender.fence._store, paper.sender.fence.config.environment_name
    store.off(name)
    store.finish_off(name, control.Flat(paper.sender.fence.authority().account_digest,
                                        paper.sender.now))
    paper.step(read=False)
    assert (paper.block(), moves(paper)) == (None, [])


def test_live_off_in_the_configured_environment_asks_for_no_restart(live, repo):  # noqa: F811
    home = replace(repo, default_environment=repo.environment_name)
    live.engine.config = home
    live.switch = LiveSwitch(live.engine, live.sender.fence._store, live.sender.fence,
                             lambda: live.sender.now)
    live.sender.fence._store.off(repo.environment_name)
    for _ in range(4):
        live.step()
    assert (live.block(), state(live).state) == (live_switch.OFF, State.OFF)
    assert moves(live) == [] and not live.request.exists()


def test_a_store_that_cannot_be_opened_refuses_only_the_environment_live_trades_in(
        paper, repo):  # noqa: F811
    path = repo.root / repo.run.data_dir / repo.live.store_file
    arm(paper.sender)
    path.chmod(0o640)
    with pytest.raises(control.StoreUnusable, match="other accounts"):
        LiveSwitch.of(paper.engine, paper.sender.fence, lambda: NOW)
    paper.switch = LiveSwitch.of(paper.engine, None, lambda: NOW)
    paper.step()
    paper.step()
    assert paper.block() is None
    assert [r.body for r in paper.engine.store.journal(live_switch.MOVE_FAILED)] == [
        {"what": "switch", "error": "StoreUnusable"}]
    path.chmod(0o600)
    paper.step()
    assert named(paper) == repo.environment_name


@pytest.mark.parametrize("spoil", [
    lambda path: path.write_text("not a database" * 100),
    lambda path: (path.unlink(), path.mkdir())])
def test_a_damaged_store_is_one_typed_refusal(tmp_path, spoil):
    path = tmp_path / "live.sqlite3"
    control.Store(path)
    spoil(path)
    with pytest.raises(control.StoreUnusable, match="cannot be opened"):
        control.Store(path)


def test_a_store_of_the_layout_before_is_refused(tmp_path):
    path = tmp_path / "live.sqlite3"
    control.Store(path)
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE switch DROP COLUMN winding")
        db.execute("PRAGMA user_version = 1")
    with pytest.raises(control.StoreUnusable, match="unknown layout"):
        control.Store(path)


def test_a_restart_that_cannot_be_asked_for_is_tried_again(paper):
    arm(paper.sender)
    paper.request.parent.rmdir()
    paper.step()
    assert moves(paper) == []
    paper.request.parent.mkdir()
    paper.step()
    assert len(moves(paper)) == 1


def test_the_file_names_only_an_environment_that_needs_authorization(repo):  # noqa: F811
    path = repo.root / repo.run.data_dir / repo.live.environment_file
    for text in (repo.default_environment, "nowhere", "é"):
        path.write_text(text, "utf-8")
        with pytest.raises(config.ConfigError, match="environment_file"):
            config.load(repo.root / "config" / "bot.toml")
    path.write_text(repo.environment_name)
    found = config.load(repo.root / "config" / "bot.toml")
    assert (found.environment_name, found.default_environment) == (
        repo.environment_name, repo.default_environment)
    assert found.database != replace(found, run=replace(
        found.run, environment=found.default_environment)).database




def pause(engine, on):
    with engine.store.transaction():
        engine.entry_stop_row(on, "operator entry-stop")


def start(cfg, minutes):
    """The start of a run in `cfg`'s environment (cli.run): its fences, once the run is recorded."""
    store = Store.open(cfg.database, busy_timeout_seconds=0,
                       now=lambda: NOW + timedelta(minutes=minutes))
    live_switch.keep_pause(cfg, store)
    store.start_run(environment=cfg.environment_name, config_digest="d", strategy="s",
                    strategy_version="1", code_version="c")
    fences = [(r["name"], r["cause"]) for r in store.query("SELECT name, cause FROM fences")]
    store.close()
    return fences


def test_the_api_ends_once_when_the_bot_moved(paper, repo):  # noqa: F811
    class Ended:
        waits = 0

        def wait(self, seconds):
            assert seconds == repo.live.follow_seconds
            self.waits += 1
            if self.waits == 2:
                arm(paper.sender)
                paper.step()
                paper.step()
            return False

    ended, ends = Ended(), []
    follow_environment(paper.engine.config, ended, lambda: ends.append(ended.waits))
    assert ends == [2]


def test_the_operators_pause_goes_along_to_the_other_environment_and_back(paper, live, repo):  # noqa: F811
    home, paused = paper.engine.config, [("entry-stop", "operator entry-stop")]
    assert start(home, 0) == []
    pause(paper.engine, True)
    assert start(repo, 1) == paused
    assert start(repo, 2) == paused
    pause(live.engine, False)  # resumed there
    assert start(repo, 3) == []  # what the environment before says is old by now
    assert start(home, 4) == []
    assert start(home, 5) == []


def test_a_pause_that_cannot_be_read_stops_entries(paper, repo):  # noqa: F811
    start(paper.engine.config, 0)
    with paper.engine.store.transaction():
        paper.engine.store.execute("DROP TABLE fences")
    assert start(repo, 1) == [("entry-stop", live_switch.PAUSE_UNKNOWN)]


GONE = "cd" * 32  # an account live trading did not run on


@pytest.fixture
def give_up(live, repo, monkeypatch, capsys):  # noqa: F811
    """`tickr give-up-live` with live trading being turned off: its code and what it said.
    `typed` is what the operator answers, or a function of the prompt."""
    live.sender.fence._store.off(repo.environment_name)

    def run(typed=repo.environment_name, environment=repo.environment_name):
        monkeypatch.setattr("builtins.input", typed if callable(typed) else lambda _: typed)
        code = cli.main(["--config", str(repo.root / "config" / "bot.toml"), "give-up-live",
                         environment])
        said = capsys.readouterr()
        return code, said.out + said.err
    return run


@pytest.mark.parametrize("change,cause", [
    ({}, "the bot turns it off itself"), ({"account_digest": GONE, "pending": "0004"}, "changing"),
    ({"account_digest": GONE, "format": 0}, "malformed")])
def test_a_wind_down_whose_account_may_be_read_is_not_given_up(live, repo, give_up, change, cause):  # noqa: F811
    commit(repo, **change)
    code, said = give_up()
    assert (code, state(live).state) == (3, State.WINDING_DOWN) and cause in said
    commit(repo, account_digest=GONE)

    def meanwhile(_):
        commit(repo, **change)  # the site and its key worker run on while the name is typed
        return repo.environment_name
    code, said = give_up(meanwhile)
    assert (code, state(live).state) == (3, State.WINDING_DOWN) and cause in said


def test_only_live_trading_being_turned_off_is_given_up(live, repo, give_up):  # noqa: F811
    assert "cannot be turned on for" in give_up(environment=repo.default_environment)[1]
    commit(repo, account_digest=GONE)
    assert give_up()[0] == 0 and state(live).state is State.OFF
    code, said = give_up()
    assert code == 3 and "not being turned off" in said


def test_a_wait_for_changed_limits_is_for_the_owner_to_end(live, repo, give_up, monkeypatch):  # noqa: F811
    waiting = replace(state(live), winding=Winding.LIMITS)
    monkeypatch.setattr(control.Store, "switch", lambda *_: waiting)
    code, said = give_up()
    assert code == 3 and "confirm them or turn it off in the app" in said


@pytest.mark.parametrize("key", [{"generation": 0}, {"account_digest": GONE}])
@pytest.mark.parametrize("loaded", ["live", "paper"])
def test_the_records_of_a_gone_account_end_with_it_and_the_bot_goes_home(  # noqa: PLR0913
        live, repo, give_up, key, loaded):  # noqa: F811
    commit(repo, **key)
    trade = live.engine.open_trade("AAA", Decimal(10), PRICE, PRICE - 1, Decimal(50))
    assert live.engine.live_orders()
    if loaded == "paper":
        (repo.root / repo.run.data_dir / repo.live.environment_file).unlink()
    code, said = give_up("yes")
    assert (code, state(live).state) == (1, State.WINDING_DOWN) and trade in said
    assert live.engine.trades() and live.engine.live_orders()
    assert give_up()[0] == 0 and state(live).state is State.OFF
    assert not live.engine.trades() and not live.engine.live_orders()
    if loaded == "live":
        live.step(read=False)
        assert moves(live) == [(repo.environment_name, repo.default_environment)]


def test_nothing_is_given_up_while_the_bot_runs(live, repo, give_up):  # noqa: F811
    commit(repo, account_digest=GONE)
    with SingleInstanceLock(cli.data_paths(repo)[1]):
        code, said = give_up()
    assert (code, state(live).state) == (3, State.WINDING_DOWN)
    assert "another tickr process holds the lock" in said


def test_nothing_is_given_up_without_a_terminal_or_a_store(live, repo, give_up, monkeypatch):  # noqa: F811
    commit(repo, account_digest=GONE)

    def no_terminal(_):
        raise EOFError
    assert give_up(no_terminal)[0] == 1 and state(live).state is State.WINDING_DOWN

    def damaged(*_, **__):
        raise sqlite3.DatabaseError
    with monkeypatch.context() as patch:
        patch.setattr(Store, "open", damaged)
        code, said = give_up()
        assert code == 3 and "the records cannot be used (DatabaseError)" in said

    def unusable(_):
        raise control.StoreUnusable("the control store is unreadable")
    monkeypatch.setattr("tickr.live.environments.open_store", unusable)
    code, said = give_up()
    assert code == 3 and "the control store is unreadable" in said
