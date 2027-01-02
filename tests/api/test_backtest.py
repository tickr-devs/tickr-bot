"""The /backtest routes: past days, runs of a set of rules in a child process, saved sets."""

from __future__ import annotations

import contextlib
import gzip
import json
import shutil
import threading
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from tickr import config
from tickr.api import contract
from tickr.api.backtest import RULES, BacktestUnavailable
from tickr.api.contract import BacktestOrder, BacktestRunState
from tickr.api.server import make_remote_server, make_server, settings_from_config
from tickr.backtest.days import day_path, read_stock
from tickr.backtest.errors import BacktestRefused
from tickr.backtest.rules import chat
from tickr.backtest.rules.book import rules_as_mapping
from tickr.backtest.rules.chat import FORMAT, Answer, Brief, Proposal
from tickr.calendar import NEW_YORK

from .backtest_samples import (
    CONFIG,
    FIRST,
    LAST,
    ROOT,
    SATURDAY,
    Finished,
    backtest,
    words,
    write_days,
)
from .samples import T0
from .schema_check import errors
from .test_server import Clock, doc, request

BODY = {"rules": [dict(zip(("group", "rule", "value"), w, strict=True)) for w in words()],
        "from": FIRST.isoformat(), "to": LAST.isoformat()}


class Child:
    """A child that works until the test ends it."""

    made: list[Child]

    def __init__(self, command, env, **_) -> None:
        self.command, self.names = command, frozenset(env)
        self.ended, self.code, self.stopped = threading.Event(), 0, False
        Child.made.append(self)

    def wait(self) -> int:
        self.ended.wait(5)
        return self.code

    def terminate(self) -> None:
        self.stopped = True
        self.ended.set()

    def finish(self, made, code: int = 0) -> None:
        self.code = code
        self.ended.set()
        for _ in range(500):
            if made._running is None:
                return
            threading.Event().wait(.01)
        raise AssertionError("the end of the child was not seen")


@pytest.fixture(autouse=True)
def children():
    Child.made = []
    yield Child.made
    for child in Child.made:
        child.ended.set()


def test_what_can_be_backtested(tmp_path):
    state = backtest(tmp_path).state()
    assert [(d.day, d.rose, d.fell, d.stocks) for d in state.days] == [
        (FIRST, 4210, 3980, 3), (LAST, 4210, 3980, 3)]
    limits = {(x.group.value, x.rule): x for x in state.limits}
    assert limits["entry", "from_time"].start == "09:35"
    assert limits["entry", "rise_percent"].low == "5"
    assert limits["entry", "above_vwap"].low is None and limits["entry", "above_vwap"].optional
    assert all(s.built_in and s.rules for s in state.sets) and state.available_at is None


def test_a_run_is_calculated_once_and_adds_up(tmp_path, children):
    made = backtest(tmp_path)
    run = made.start(words(), FIRST, LAST)
    assert (run.state, run.days_done, run.days_total) == (BacktestRunState.DONE, 2, 2)
    assert run.summary.buys == 4
    cent = Decimal("0.01")  # each number is rounded on its own
    assert abs(sum(d.net_usd for d in run.days) - run.summary.net_usd) <= cent
    assert sum(e.trades for e in run.exits) == 4
    assert abs(run.closed_up_usd + run.closed_down_usd - run.summary.net_usd) <= cent
    assert run.curve[-1].total_usd == run.summary.net_usd
    assert {(r.group.value, r.rule): r.value for r in run.rules}["entry", "volume_times"] == "2"
    # The second time, and any time later, nothing is started.
    again = backtest(tmp_path, spawn=Child)
    assert again.start(words(), FIRST, LAST) == run == again.run(run.key, FIRST, LAST)
    assert not children


def test_the_curve_has_a_point_a_day_when_there_are_many_trades(tmp_path):
    made = backtest(tmp_path)
    full = made.start(words(), FIRST, LAST).curve
    made.settings = replace(made.settings, runs=replace(made.settings.runs, curve_trades=3))
    short = made.start(words(), FIRST, LAST).curve
    assert len(full) == 4 and short == (full[1], full[3])


def test_trades_in_every_order_and_no_more_than_asked(tmp_path):
    made = backtest(tmp_path)
    key = made.start(words(), FIRST, LAST).key

    def nets(order, limit=None):
        found = made.trades(key, FIRST, LAST, order, limit)
        assert found.total == 4
        return [t.net_usd for t in found.trades]

    best = nets(BacktestOrder.BEST)
    assert best == sorted(best, reverse=True) and nets(BacktestOrder.WORST, 1) == [min(best)]
    days = [t.day for t in made.trades(key, FIRST, LAST, BacktestOrder.TIME, None).trades]
    assert days == [FIRST, FIRST, LAST, LAST]
    made.settings = replace(made.settings, runs=replace(made.settings.runs, trades_per_answer=3))
    assert len(nets(BacktestOrder.TIME, 100)) == 3


def test_a_day_lists_every_stock_with_what_the_rules_did(tmp_path):
    made = backtest(tmp_path)
    plain = made.day(FIRST, None)
    assert [s.symbol for s in plain.stocks] == ["ABCD", "EFGH", "WXYZ"]
    assert not plain.counted and plain.trades == () and plain.stocks[0].net_usd is None
    key = made.start(words(), FIRST, LAST).key
    day = made.day(FIRST, key)
    assert day.counted and [s.buys for s in day.stocks] == [1, 1, 0]
    assert day.stocks[0].net_usd > 0 > day.stocks[1].net_usd and day.stocks[2].net_usd is None
    assert day.trades[0].stops and day.stocks[0].line[0] == 10
    assert day.stocks[0].line[-1] == day.stocks[0].close
    assert plain.stocks[0].marks == () and day.stocks[2].marks == ()
    (mark,), line = day.stocks[0].marks, day.stocks[0].line
    assert 0 < mark.bought < mark.sold < len(line)
    # Rules with a result only for the other day.
    other = made.start(words(exit={"stop_percent": 5}), LAST, LAST).key
    assert not made.day(FIRST, other).counted


@pytest.mark.parametrize("points", [5, 23, 24, 40])
def test_a_trade_is_marked_at_the_point_of_the_line_nearest_to_its_minutes(tmp_path, points):
    made = backtest(tmp_path)
    key = made.start(words(), FIRST, LAST).key
    minutes = [b.minute for b in read_stock(made.days_folder, FIRST, "ABCD").bars]
    made.settings = replace(made.settings, runs=replace(made.settings.runs, line_points=points))
    day = made.day(FIRST, key)
    trade = next(t for t in day.trades if t.symbol == "ABCD")
    (mark,), line = day.stocks[0].marks, day.stocks[0].line
    bars = [minutes.index(at.hour * 60 + at.minute) for at in (trade.bought_at, trade.sold_at)]
    assert len(minutes) == 24 and bars == [13, 23] and len(line) == min(points, 24)
    # Five points stand on the bars 0, 6, 12, 17 and 23; 23 points leave one bar out, the 12th.
    assert (mark.bought, mark.sold) == {5: (2, 4), 23: (12, 22)}.get(points, (13, 23))


@pytest.mark.parametrize("field", ["buy_minute", "sell_minute"])
def test_a_trade_at_a_minute_without_a_bar_is_refused(tmp_path, monkeypatch, field):
    made = backtest(tmp_path)
    key = made.start(words(), FIRST, LAST).key
    result = made._of_day(key, FIRST)
    lost = replace(result, trades=(replace(result.trades[0], **{field: 1}), *result.trades[1:]))
    monkeypatch.setattr(made, "_of_day", lambda *_: lost)
    with pytest.raises(BacktestRefused, match="day_unreadable: .*: a trade without its bar"):
        made.day(FIRST, key)


def test_a_buy_that_was_refused_is_named(tmp_path):
    made = backtest(tmp_path)
    key = made.start(words(money={"positions": 1}), FIRST, FIRST).key
    assert [s.refusal and s.refusal.value for s in made.day(FIRST, key).stocks] == [
        None, "positions", None]
    moment, = made.stock(FIRST, "EFGH", key).moments
    assert moment.refusal == "positions" and all(c.holds for c in moment.checks)


def test_a_stock_for_the_chart(tmp_path):
    made = backtest(tmp_path)
    key = made.start(words(entry={"above_vwap": True}), FIRST, LAST).key
    bought = made.stock(FIRST, "ABCD", key)
    bars = len(bought.bars)
    assert {len(x) for x in (bought.vwap, bought.fast_average, bought.slow_average)} == {bars}
    assert bought.bars[0].extended and not bought.bars[5].extended
    assert [t.astimezone(NEW_YORK).strftime("%H:%M") for t in (
        bought.regular_open, bought.regular_close)] == ["09:30", "16:00"]
    assert len(bought.trades) == len(bought.moments) == 1
    moment = bought.moments[0]
    assert moment.at == bought.trades[0].signal_at and all(c.holds for c in moment.checks)
    signals = {s.rule: s for s in bought.signals}
    assert {k for k, s in signals.items() if s.used} == {
        "rise_percent", "price_usd", "traded_usd", "above_vwap", "volume_times"}
    assert {"macd_up", "min_adx", "above_band", "max_rsi"} <= set(signals)
    assert signals["volume_times"].value == "2" and signals["above_vwap"].value is None
    # Every rule in use held on the minute of the signal: it lies in one of its spans.
    for s in signals.values():
        assert not s.used or any(x.since <= moment.at < x.until for x in s.spans), s.rule
    missed, = made.stock(FIRST, "WXYZ", key).moments
    assert missed.refusal is None and not all(c.holds for c in missed.checks)
    plain = made.stock(FIRST, "ABCD", None)
    assert plain.moments == plain.trades == () and not any(s.used for s in plain.signals)


def test_the_child_gets_the_range_and_no_credential(tmp_path, children, monkeypatch):
    made = backtest(tmp_path, spawn=Child)
    name = sorted(made.settings.scrub)[0]
    monkeypatch.setenv(name, "x")
    run = made.start(words(), FIRST, LAST)
    assert (run.state, run.days_done) == (BacktestRunState.RUNNING, 0)
    child, = children
    assert child.command[:3] == ["nice", "-n", str(made.settings.runs.run_niceness)]
    assert child.command[-4:] == ["--from", FIRST.isoformat(), "--to", LAST.isoformat()]
    assert name not in child.names
    # The same rules again join the run; a part of its range too.
    made.start(words(), FIRST, LAST)
    made.start(words(), LAST, LAST)
    assert len(children) == 1


def test_other_rules_end_the_run_before_them(tmp_path, children):
    made = backtest(tmp_path, spawn=Child)
    first = made.start(words(), FIRST, LAST).key
    second = made.start(words(exit={"stop_percent": 5}), FIRST, LAST).key
    assert children[0].stopped and not children[1].stopped
    assert made.run(first, FIRST, LAST).state is BacktestRunState.IDLE
    assert made.run(second, FIRST, LAST).state is BacktestRunState.RUNNING


def test_a_cancelled_run_keeps_its_days_and_leaves_others_alone(tmp_path, children):
    made = backtest(tmp_path, spawn=Child)
    other = made.start(words(exit={"stop_percent": 5}), FIRST, LAST).key
    key = made.start(words(), FIRST, LAST).key
    made.cancel(other, FIRST, LAST)
    assert not children[1].stopped
    assert made.cancel(key, FIRST, LAST).state is BacktestRunState.IDLE
    assert children[1].stopped


def test_a_run_that_failed_says_why_until_it_is_started_again(tmp_path, children):
    made = backtest(tmp_path, spawn=Child)
    key = made.start(words(), FIRST, LAST).key
    (made.settings.folder / "run.log").write_text("refused: day_unreadable: 2024-01-05: stock\n")
    children[0].finish(made, 2)
    run = made.run(key, FIRST, LAST)
    assert (run.state, run.cause) == (BacktestRunState.FAILED,
                                      "day_unreadable: 2024-01-05: stock")
    assert contract.to_jsonable(run)["cause_codes"][0]["code"] == "backtest_day_unreadable"
    assert made.start(words(), FIRST, LAST).state is BacktestRunState.RUNNING


def test_a_child_that_cannot_start_is_told(tmp_path):
    def missing(*_, **__):
        raise FileNotFoundError("nice")
    with pytest.raises(BacktestUnavailable, match="cannot start"):
        backtest(tmp_path, spawn=missing).start(words(), FIRST, LAST)


def test_the_trading_day_refuses_a_calculation_and_shows_kept_results(tmp_path, children):
    done = backtest(tmp_path).start(words(), FIRST, LAST)
    made = backtest(tmp_path, T0, Child)
    kept = made.start(words(), FIRST, LAST)
    assert kept.summary == done.summary and kept.available_at > T0
    with pytest.raises(BacktestUnavailable, match="bot's trading day"):
        made.start(words(exit={"stop_percent": 5}), FIRST, LAST)
    assert not children
    made.settings = replace(made.settings, runs=replace(
        made.settings.runs, backtest_outside_session_only=False))
    made.start(words(exit={"stop_percent": 5}), FIRST, LAST)
    assert len(children) == 1


@pytest.mark.parametrize("key", ["0" * 32, "../days", ""])
def test_an_unknown_key_is_refused(tmp_path, key):
    made = backtest(tmp_path)
    for ask in (lambda: made.run(key, FIRST, LAST), lambda: made.day(FIRST, key),
                lambda: made.trades(key, FIRST, LAST, BacktestOrder.TIME, None)):
        with pytest.raises(BacktestRefused, match="rules_missing"):
            ask()


@pytest.mark.parametrize("kept", [[], {"money": {"cash_usd": -1}}])
def test_rules_kept_under_other_limits_are_gone(tmp_path, kept):
    made = backtest(tmp_path)
    key = made.start(words(), FIRST, LAST).key
    (made.store.folder / key / RULES).write_text(json.dumps(kept))
    for ask in (lambda: made.run(key, FIRST, LAST), lambda: made.day(FIRST, key),
                lambda: made.cancel(key, FIRST, LAST)):
        with pytest.raises(BacktestRefused, match="rules_missing"):
            ask()


def test_a_day_file_with_a_stock_twice_is_refused(tmp_path):
    made = backtest(tmp_path)
    path = day_path(made.days_folder, FIRST)
    lines = gzip.decompress(path.read_bytes()).splitlines()
    path.write_bytes(gzip.compress(b"\n".join([*lines, lines[-1]])))
    with pytest.raises(BacktestRefused, match="day_unreadable"):
        made.day(FIRST, None)


@contextlib.contextmanager
def serving(tmp_path, now=SATURDAY):
    shutil.copytree(ROOT / "config" / "calendar", tmp_path / "config" / "calendar")
    settings = replace(settings_from_config(config.load(CONFIG, root=tmp_path), CONFIG), port=0,
                       remote_port=0)
    server = make_server(settings, Clock(now))
    server.backtest.spawn = Finished
    thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_the_routes(tmp_path):
    with serving(tmp_path) as server:
        def ask(method, path, body=None, code=200, name=None):
            resp, payload = request(server, method, path, body)
            assert resp.status == code, payload
            if name:
                assert errors(contract.json_schema(contract.SCHEMA_TYPES[name]),
                              doc(payload)) == []
            return doc(payload)

        assert ask("GET", "/backtest", name="backtest-v1")["days"] == []
        ask("POST", "/backtest/run", BODY, 404)
        write_days(server.backtest.days_folder)
        key = ask("POST", "/backtest/run", BODY, 202, "backtest-run-v1")["key"]
        span = f"key={key}&from={FIRST}&to={LAST}"
        assert ask("GET", f"/backtest/run?{span}", name="backtest-run-v1")["state"] == "done"
        trades = ask("GET", f"/backtest/trades?{span}&order=best&limit=1",
                     name="backtest-trades-v1")
        assert (len(trades["trades"]), trades["total"]) == (1, 4)
        ask("GET", f"/backtest/trades?{span}", name="backtest-trades-v1")
        ask("GET", f"/backtest/day?day={FIRST}&key={key}", name="backtest-day-v1")
        ask("GET", f"/backtest/stock?day={FIRST}&symbol=ABCD", name="backtest-stock-v1")

        assert ask("DELETE", f"/backtest/run?{span}", name="backtest-run-v1")["state"] == "done"
        for path, code in ((f"run?key={key}&from={LAST}&to={FIRST}", 400),
                           (f"run?key=x&from={FIRST}&to={LAST}", 404),
                           (f"trades?{span}&order=up", 400), (f"trades?{span}&limit=0", 400),
                           (f"day?day={FIRST + timedelta(days=9)}", 404), ("day", 400),
                           (f"day?day={date(2026, 7, 1)}", 404),
                           (f"stock?day={FIRST}&symbol=NONE", 404),
                           (f"stock?day={FIRST}&symbol=../x", 400)):
            ask("GET", f"/backtest/{path}", code=code)
        for change in ({"to": 5}, {"more": 1}, {"rules": {}}, {"rules": [{"group": "entry"}]},
                       {"rules": BODY["rules"][1:]}, {"from": "x"}):
            ask("POST", "/backtest/run", {**BODY, **change}, 400)
        ask("POST", "/backtest/run", {**BODY, "from": "x" * 20_000}, 413)


def test_saved_sets(tmp_path):
    with serving(tmp_path) as server:
        def ask(method, path, body=None):
            resp, payload = request(server, method, path, body)
            return resp.status, doc(payload)
        mine = {"title": "Mine", "about": "", "from_ai": False, "rules": BODY["rules"]}
        code, state = ask("POST", "/backtest/sets", mine)
        assert code == 200 and state["sets"][-1]["title"] == "Mine"
        name, seen = state["sets"][-1]["id"], state["sets"][-1]["saved_at"]
        assert ask("POST", "/backtest/sets", mine)[0] == 409
        code, state = ask("POST", "/backtest/sets", {**mine, "id": name, "title": "New",
                                                          "saved_at": seen})
        assert code == 200 and state["sets"][-1]["title"] == "New"
        assert ask("POST", "/backtest/sets", {**mine, "title": ""})[0] == 400
        assert ask("POST", "/backtest/sets", {**mine, "from_ai": "yes"})[0] == 400
        assert ask("POST", "/backtest/sets", {**mine, "id": name})[0] == 400
        old = {**mine, "id": name, "saved_at": "2026-01-01T00:00:00.000Z"}
        code, refused = ask("POST", "/backtest/sets", old)
        assert code == 409 and refused["cause"] == "set_changed"
        assert ask("DELETE", "/backtest/sets")[0] == 400
        code, state = ask("DELETE", f"/backtest/sets?id={name}")
        assert code == 200 and all(s["built_in"] for s in state["sets"])
        assert ask("DELETE", f"/backtest/sets?id={name}")[0] == 404


def test_the_chat_with_the_ai(tmp_path):
    with serving(tmp_path) as server:
        chat = server.backtest.chat

        def ask(method, body=None, path="/backtest/ai"):
            resp, payload = request(server, method, path, body)
            value = doc(payload)
            if resp.status < 400:
                assert not errors(
                    contract.json_schema(contract.SCHEMA_TYPES["backtest-ai-v1"]), value)
            return resp.status, value
        asked = {**BODY, "question": "Why?", "day": FIRST.isoformat(), "symbol": "ABCD"}
        assert ask("GET")[1]["cause_codes"][0]["code"] == "backtest_ai_silent"
        assert ask("POST", asked)[0] == 409 == ask("DELETE")[0]
        chat.write_state("ai_key_missing")
        for refused in (ask("POST", asked), ask("DELETE"), ask("POST", {}, "/backtest/ai/stop")):
            assert refused[0] == 409 and refused[1]["cause"] == "ai_key_missing"
        chat.write_state(None)
        assert ask("GET")[1]["cause"] is None
        code, state = ask("POST", asked)
        assert code == 202 and state["answers"][0]["state"] == "working"
        kept = {(r["group"], r["rule"]): r["value"] for r in state["answers"][0]["rules"]}
        assert set(kept) == {w[:2] for w in words()} and kept["exit", "flat_time"] == "15:55"
        taken = chat.take(chat.pending()[0])
        assert (taken.text, taken.symbol, taken.day) == ("Why?", "ABCD", FIRST)
        assert ask("POST", asked)[1]["cause"] == "ai_busy"
        assert ask("POST", {}, "/backtest/ai/stop")[0] == 200 and chat.ended()
        assert ask("POST", {"x": 1}, "/backtest/ai/stop")[0] == 400
        assert ask("DELETE")[1]["answers"] == []
        chat.taken(taken)
        for path in chat.pending():
            path.unlink()
        for change in ({"question": " "}, {"question": 5}, {"more": 1}, {"symbol": "../x"},
                       {"day": "x"}, {"rules": []}):
            assert ask("POST", {**asked, **change})[0] == 400, change
        del asked["day"]
        assert ask("POST", asked)[0] == 400


def test_the_ai_answers_no_question_during_the_trading_day(tmp_path):
    made = backtest(tmp_path, now=T0)
    made.chat.write_state(None)
    assert made.ai().cause == "trading_day"
    with pytest.raises(BacktestUnavailable, match="trading day"):
        made.ask("Why?", words(), FIRST, LAST, None, None)


def test_a_new_chat_can_be_started_when_the_bot_says_so(tmp_path):
    made = backtest(tmp_path)
    made.chat.write_state(None)
    assert not made.ai().renewable
    made.chat.write([Answer("0f" * 16, T0.isoformat(), "Why?", {}, "done")])
    assert made.ai().renewable
    made.chat.write_state("ai_key_missing")
    assert not made.ai().renewable  # no one would take the request
    (made.chat.folder / "chat.json").write_text("{")
    made.chat.write_state("chat_unreadable")
    read = made.ai()
    assert (read.cause, read.renewable, read.answers) == ("chat_unreadable", True, ())
    assert made.new_chat().cause == "chat_unreadable" and len(made.chat.pending()) == 1


ASKED = {"id": "0f" * 16, "asked_at": T0.isoformat(), "question": "Why?", "rules": {},
         "steps": [], "proposals": [], "state": "done"}


@pytest.mark.parametrize("wrong", [
    {"more": 1}, {"state": "asleep"}, {"asked_at": "noon"},
    {"steps": [{"kind": "fly", "count": 0, "done": False}]}])
def test_a_chat_that_breaks_while_the_assistant_runs_can_be_renewed(tmp_path, wrong):
    made = backtest(tmp_path)
    made.chat.write_state(None)
    path = made.chat.folder / "chat.json"
    path.write_text(json.dumps({"format": FORMAT, "answers": [ASKED]}))
    assert made.ai().cause is None
    path.write_text(json.dumps({"format": FORMAT, "answers": [{**ASKED, **wrong}]}))
    for read in (made.ai(), made.new_chat()):
        assert (read.cause, read.renewable, read.answers) == ("chat_unreadable", True, ())


def test_the_chat_and_the_contract_know_the_same_words():
    assert set(contract.BacktestAiStep) == chat.TOOLS
    assert set(contract.BacktestAnswerState) == chat.STATES
    assert set(contract.BacktestVerdict) == chat.VERDICTS


def test_rules_of_the_chat_outside_the_limits_are_null(tmp_path):
    made = backtest(tmp_path)
    made.chat.write_state(None)
    sums = Brief(1, 1, 1.0, 1.0)
    fits = rules_as_mapping(made.settings.book.sets[0].rules, made.settings.book)
    made.chat.write([Answer("0f" * 16, T0.isoformat(), "Why?", fits, "done", proposals=[
        Proposal("T", "A", {**fits, "exit": {"stop_percent": 99}}, 0, sums, sums, sums, sums,
                 "better")])])
    answer, = made.ai().answers
    assert answer.rules and answer.proposals[0].rules is None


def test_both_listeners_share_the_run(tmp_path):
    with serving(tmp_path) as server:
        remote = make_remote_server(server)
        assert remote.backtest is server.backtest
        remote.server_close()


@pytest.mark.parametrize(("path", "cause"), [
    (None, "config file path"), ("bot.toml", "settings_invalid: backtest.toml")])
def test_without_its_settings_only_these_routes_refuse(tmp_path, path, cause):
    cfg = config.load(CONFIG, root=tmp_path)
    settings = settings_from_config(cfg, path and tmp_path / path)
    assert cause in settings.backtest
    server = make_server(replace(settings, port=0), Clock(SATURDAY))
    thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
    thread.start()
    try:
        for method, body in (("GET", None), ("POST", BODY)):
            resp, payload = request(server, method, "/backtest" + "/run" * (method == "POST"),
                                    body)
            assert resp.status == 409 and cause in doc(payload)["cause"]
    finally:
        server.shutdown()
        server.server_close()
