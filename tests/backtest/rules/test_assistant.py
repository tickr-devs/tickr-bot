"""The AI of the backtest on made-up days: what it is told, what it may do, what it costs."""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import signal
import threading
import time
import types
from datetime import UTC, date, datetime, timedelta

import pytest

from tickr.backtest.__main__ import main
from tickr.backtest.days import write_day
from tickr.backtest.errors import BacktestRefused
from tickr.backtest.rules import ai_tools
from tickr.backtest.rules.ai_client import AnthropicAi, Call, Reply, Stopped, Usage
from tickr.backtest.rules.assistant import Assistant, split, verdict
from tickr.backtest.rules.book import parse_rules, rules_as_mapping
from tickr.backtest.rules.chat import Brief, Chat

from .helpers import ALL_SETTINGS, BOOK, ROOT, RULES
from .test_engine import HEADER, SIGNAL, stock

PARSED = parse_rules(RULES, BOOK)
DAYS = [d for i in range(20) if (d := date(2024, 1, 8) + timedelta(i)).weekday() < 5]
SUNDAY = datetime(2027, 1, 3, 15, 0, tzinfo=UTC)
AI = ALL_SETTINGS.ai
FRESH_PRICE = 13.37
USUAL = Usage(1000, 500, 0, 0)


class Fake:
    """Answers with the prepared replies, in order; keeps what it was sent."""

    def __init__(self, *replies):
        self.replies, self.sent = list(replies), []

    def send(self, system, tools, messages, use_tools, on_text, stopped):
        self.sent.append({"messages": json.loads(json.dumps(messages)), "tools": use_tools,
                          "system": system})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply(stopped) if callable(reply) else reply

    def results(self, i=-1):
        return [json.loads(r["content"]) if not r.get("is_error") else r["content"]
                for r in self.sent[i]["messages"][-1]["content"] if r["type"] == "tool_result"]


def says(text, stop="end_turn", usage=USUAL):
    return Reply([{"type": "text", "text": text}], text, (), stop, usage)


def calls(name, usage=USUAL, **given):
    return Reply([{"type": "tool_use", "id": "t", "name": name, "input": given}], "",
                 (Call("t", name, given),), "tool_use", usage)


def change(rule, value):
    return [{"rule": rule, "value": value}]


@pytest.fixture
def make(tmp_path):
    """The days kept from the model end higher than those it works with."""
    for i, day in enumerate(DAYS):
        kept = i >= len(DAYS) * AI.worked_percent // 100
        price, low = (FRESH_PRICE, 12) if kept else (11, 11.5)
        rows = [*SIGNAL, (576, 12, 12, 12, 12, 10_000), (590, 12, 12, low, low, 10_000),
                (600, price, price, price, price, 10_000)]
        write_day(tmp_path / "days", dataclasses.replace(HEADER, day=day.isoformat(), stocks=1),
                  [stock(rows)])

    def make(*replies, now=SUNDAY, seconds=lambda: 0.0, settings=ALL_SETTINGS):
        quick = dataclasses.replace(settings.ai, ai_poll_seconds=0.001)
        worker = Assistant(tmp_path, ROOT / "config" / "calendar",
                           dataclasses.replace(settings, ai=quick), BOOK, Fake(*replies),
                           lambda: now, seconds)
        worker.start()
        return worker
    return make


def ask(worker, text="Make it better", **more):
    worker.chat.ask(text, PARSED, DAYS[0], DAYS[-1], **more)
    worker.step()
    return worker.chat.read()[-1]


def test_a_question_is_tried_proposed_and_answered(make):
    worker = make(
        calls("try_rules", variants=[{"label": "a", "changes": change("exit.stop_percent", "3")},
                                     {"label": "b", "changes": change("exit.stop_percent", "99")}]),
        calls("propose_rules", title="Tighter stop", about="Sells sooner.",
              changes=change("exit.stop_percent", "3")),
        says("Done."))
    answer = ask(worker)
    assert (answer.state, answer.cause, answer.text) == ("done", None, "Done.")
    assert [(s.kind, s.count, s.done) for s in answer.steps] == [
        ("try_rules", 2, True), ("propose_rules", 0, True)]
    tried = worker.client.results(1)[0]
    assert tried["rules_on_the_screen"]["net_usd"] < tried["variants"][0]["net_usd"] < 0
    assert "must be between" in tried["variants"][1]["refused"]
    proposal, = answer.proposals
    assert proposal.rules["exit"] == {"stop_percent": 3, "flat_time": "15:55"}
    assert proposal.tried == 2 and proposal.verdict == "worse"
    assert (proposal.worked.days, proposal.fresh.days) == (10, 5)
    assert proposal.fresh.net_usd == pytest.approx(proposal.fresh_now.net_usd) and \
        proposal.fresh.net_usd > 0 > proposal.worked.net_usd


def test_the_days_kept_from_the_model_never_reach_it(make):
    worker = make(calls("see_trades", changes=[]),
                  calls("propose_rules", title="T", about="A",
                        changes=change("exit.stop_percent", "3")), says("One."), says("Two."))
    first = ask(worker)
    ask(worker, "And now?")
    told = json.dumps([s["messages"] for s in worker.client.sent])
    assert "Make it better" in json.dumps(worker.client.sent[-1]) and "Proposed" in told
    for day in DAYS[10:-1]:  # the last one is named as the end of the chosen period
        assert day.isoformat() not in told
    assert str(FRESH_PRICE) not in told
    assert f"{first.proposals[0].fresh.net_usd:.0f}" not in told


def test_a_single_trade_is_shown_once(make, tmp_path):
    for day in DAYS[1:10]:
        write_day(tmp_path / "days", dataclasses.replace(HEADER, day=day.isoformat(), stocks=1),
                  [stock([(570, 11, 11, 11, 11, 10_000)])])
    worker = make(calls("see_trades", changes=[]), says("."))
    ask(worker)
    seen = worker.client.results(1)[0]
    assert (seen["buys"], len(seen["best"]), seen["worst"]) == (1, 1, [])


def test_the_stock_on_the_screen_is_explained(make):
    worker = make(calls("see_stock"), says("Because."))
    answer = ask(worker, "Why?", day=DAYS[0], symbol="AAA")
    seen = worker.client.results(1)[0]
    assert answer.state == "done" and seen["trades"][0]["why_sold"] == "last_trade"
    assert all(rule["holds"] for rule in seen["trades"][0]["entry_rules"])
    missing = make(calls("see_stock"), says("No."))
    ask(missing, day=DAYS[0], symbol="ZZZ")
    assert "stock_missing" in missing.client.results(1)[0]


def test_few_days_allow_questions_but_no_search(make):
    worker = make(calls("see_trades", changes=[]), says("Choose more days."))
    worker.chat.ask("Better?", PARSED, DAYS[0], DAYS[2])
    worker.step()
    assert "too_few_days" in worker.client.results(1)[0]
    assert worker.chat.read()[-1].state == "done"


def test_money_is_set_aside_first_and_settled_after(make):
    worker = make(says("Hi.", usage=Usage(1_000, 1_000, 1_000, 1_000)))
    seen = []
    send = worker.client.send
    worker.client.send = lambda *a: (seen.append(worker.chat.spent(SUNDAY)), send(*a))[1]
    ask(worker)
    assert seen[0] > AI.ai_output_tokens * AI.ai_output_usd / 1e6
    assert worker.chat.spent(SUNDAY) == pytest.approx(0.004 + 0.02 + 0.005 + 0.0002)
    assert worker.chat.spent(SUNDAY + timedelta(days=1)) == 0


def test_the_days_money_refuses_the_next_question(make):
    worker = make()
    worker.chat.write_spent(SUNDAY, AI.ai_day_usd - AI.question_usd + 0.01)
    assert ask(worker).cause == "ai_day_usd" and worker.client.sent == []
    (worker.chat.folder / "spend.json").write_text("{")
    assert ask(worker).cause == "spend_unreadable"


@pytest.mark.parametrize("cause", ["question_usd", "question_seconds"])
def test_a_limit_ends_the_tools_and_lets_the_model_answer(make, cause):
    times = iter([0.0, 0.0, *[AI.question_seconds + 1.0] * 9])
    dear = Usage(0, AI.ai_output_tokens, 0, 0)
    rounds = 2 if cause == "question_usd" else 1
    replies = [calls("see_trades", usage=dear, changes=[]) for _ in range(rounds)]
    late = cause == "question_seconds"
    worker = make(*replies, says("Short.", usage=dear),
                  seconds=(lambda: next(times)) if late else lambda: 0.0)
    answer = ask(worker)
    assert worker.client.replies == []
    assert (answer.state, answer.cause) == ("done", cause) and answer.text
    assert [s["tools"] for s in worker.client.sent][-2:] == [True, False]
    assert "No more tools" in worker.client.sent[-1]["messages"][-1]["content"][-1]["text"]
    assert worker.chat.spent(SUNDAY) <= AI.question_usd


def test_a_stop_ends_the_question_even_while_the_model_is_silent(make):
    def waits(stopped):
        worker.chat.stop()
        while not stopped():
            pass
        raise Stopped

    worker = make(waits, says("Next."))
    answer = ask(worker)
    assert answer.state == "stopped" and worker.chat.pending() == []
    assert worker.chat.spent(SUNDAY) > 0  # what it cost is not known: the most stays counted
    assert ask(worker).state == "done"


def test_a_new_chat_forgets_the_old_one(make):
    worker = make(says("Hi."))
    ask(worker)
    worker.chat.clear()
    worker.step()
    assert worker.chat.read() == []


@pytest.mark.parametrize("reply, cause", [
    (BacktestRefused("ai_key_refused"), "ai_key_refused"),
    (says("", stop="refusal"), "ai_declined"),
])
def test_a_failure_is_named(make, reply, cause):
    answer = ask(make(reply))
    assert (answer.state, answer.cause) == ("failed", cause)


def test_void_answers_are_dropped_and_cut_ones_named(make):
    worker = make(says("void", stop="schema_enforcement_failed"), says("Cut", stop="max_tokens"))
    answer = ask(worker)
    assert (answer.text, answer.cause) == ("Cut", "too_long")


def test_nothing_is_asked_during_the_bots_trading_day(make):
    worker = make(now=datetime(2027, 1, 4, 16, 0, tzinfo=UTC))
    assert ask(worker).cause == "trading_day" and worker.client.sent == []


def test_variants_and_proposals_have_a_limit(make):
    few = dataclasses.replace(ALL_SETTINGS, ai=dataclasses.replace(
        AI, variants_per_question=1, proposals_per_question=1))
    variants = [{"label": "a", "changes": change("exit.stop_percent", "3")}]
    card = {"title": "T", "about": "A", "changes": change("exit.stop_percent", "3")}
    worker = make(calls("try_rules", variants=variants), calls("try_rules", variants=variants),
                  calls("propose_rules", **card), calls("propose_rules", **card),
                  calls("propose_rules", title="T", about="A", changes=[]), says("."),
                  settings=few)
    answer = ask(worker)
    assert "variants_limit" in worker.client.results(2)[0]
    assert "proposals_limit" in worker.client.results(4)[0] and len(answer.proposals) == 1


def test_a_tool_that_does_not_exist_is_never_shown(make):
    def then(_):
        seen.append(worker.chat.read()[-1].steps)
        return says("Sorry.")

    seen = []
    worker = make(calls("fly"), then)
    assert ask(worker).state == "done" and seen == [[]]
    assert worker.client.results(1) == ["tool_invalid: no such tool"]


def test_a_question_open_at_a_crash_is_closed_at_the_start(make):
    worker = make(says("x"))
    answer = ask(worker)
    answer.state = "working"
    worker.chat.write([answer])
    with pytest.raises(BacktestRefused, match="ai_busy"):
        worker.chat.ask("?", PARSED, DAYS[0], DAYS[-1])
    worker.start()
    assert worker.chat.read()[0].cause == "ai_restarted"
    # Its request file was still there: the question is not asked a second time.
    worker.chat.ask("?", PARSED, DAYS[0], DAYS[-1])
    path, = worker.chat.pending()
    worker.chat.write([dataclasses.replace(answer, id=path.stem)])
    worker.step()
    assert worker.chat.pending() == [] and len(worker.client.sent) == 1


def test_a_waiting_question_or_new_chat_is_shown_at_once(make):
    worker = make(says("Hi."))
    worker.chat.ask("First?", PARSED, DAYS[0], DAYS[-1])
    shown, = worker.chat.shown()
    assert (shown.question, shown.state) == ("First?", "working")
    worker.step()
    assert [a.state for a in worker.chat.shown()] == ["done"]
    worker.chat.clear()
    assert worker.chat.shown() == [] and len(worker.chat.read()) == 1


def test_the_api_side_knows_whether_anyone_answers(make, tmp_path):
    worker = make()
    assert worker.chat.cause() is None
    os.utime(worker.chat.folder / "state.json", (1, 1))
    assert worker.chat.cause() == "ai_silent"
    with pytest.raises(BacktestRefused, match="ai_silent"):
        worker.chat.ask("?", PARSED, DAYS[0], DAYS[-1])
    worker.chat.write_state("ai_key_missing")
    assert worker.chat.cause() == "ai_key_missing"
    (worker.chat.folder / "state.json").unlink()
    assert worker.chat.cause() == "ai_starting"


@pytest.mark.parametrize("text, more", [
    (" ", {}), ("x" * (AI.question_characters + 1), {}), ("x", {"day": DAYS[0]}),
    ("x", {"day": DAYS[0], "symbol": "../a"}),
])
def test_a_wrong_question_is_refused(make, text, more):
    worker = make()
    with pytest.raises(BacktestRefused, match="question_invalid"):
        worker.chat.ask(text, PARSED, DAYS[0], DAYS[-1], **more)
    assert worker.chat.pending() == []


@pytest.mark.parametrize("letter", ["\U0001f4c8", "\x01"])
def test_a_question_too_large_for_its_file_is_refused(make, letter):
    worker = make(settings=dataclasses.replace(ALL_SETTINGS, runs=dataclasses.replace(
        ALL_SETTINGS.runs, backtest_request_bytes=8000)))
    with pytest.raises(BacktestRefused, match="question_invalid: at most"):
        worker.chat.ask(letter * AI.question_characters, PARSED, DAYS[0], DAYS[-1])
    assert worker.chat.pending() == []


def test_a_new_chat_replaces_one_that_cannot_be_read(make):
    worker = make(says("Hi."), says("Again."))
    ask(worker)
    path = worker.chat.folder / "chat.json"
    path.write_text(path.read_text().replace('"cause"', '"why"'))
    worker.start()
    assert worker.chat.cause() == "chat_unreadable" and worker.chat.shown() == []
    with pytest.raises(BacktestRefused, match="chat_unreadable"):
        worker.chat.ask("?", PARSED, DAYS[0], DAYS[-1])
    worker.chat.clear()
    worker.step()
    assert worker.chat.cause() is None and ask(worker).text == "Again."


def test_a_chat_that_breaks_while_a_question_waits_is_named(make):
    worker = make(says("Hi."))
    worker.chat.ask("?", PARSED, DAYS[0], DAYS[-1])
    (worker.chat.folder / "chat.json").write_text("{")
    worker.step()
    assert worker.chat.cause() == "chat_unreadable" and worker.chat.pending() == []


def test_a_request_that_is_a_link_or_broken_is_dropped(make, tmp_path):
    worker = make()
    worker.chat.requests.mkdir()
    (tmp_path / "other").write_text('{"kind": "clear"}')
    for i, name in enumerate(("a" * 32, "b" * 32)):
        path = worker.chat.requests / f"{name}.json"
        path.symlink_to(tmp_path / "other") if i else path.write_text("{")
    worker.step()
    worker.step()
    assert worker.chat.pending() == [] and (tmp_path / "other").exists()


def test_the_period_is_split_without_overlap():
    days = [date(2024, 1, 1) + timedelta(i) for i in range(250)]
    worked, fresh = split(days, 70, 60, 10)
    assert len(worked) == len(set(worked)) == 60 and worked[0] == days[0]
    assert fresh == days[175:] and max(worked) < fresh[0] and worked[-1] > days[170]
    assert split(days[:9], 70, 60, 10) == ([], [])


@pytest.mark.parametrize("new, word", [
    ((0, 0, 0), "no_buys"), ((5, -1, -9), "loses"), ((5, 50, -1), "lucky"),
    ((5, 50, 10), "worse"), ((5, 150, 90), "better"),
])
def test_the_verdict_comes_from_the_fresh_days(new, word):
    assert verdict(Brief(5, *new), Brief(5, 9, 100, 80)) == word


def test_every_rule_has_a_meaning_and_changes_pass_the_limits():
    assert set(ai_tools.MEANINGS) == {f"{g}.{k}" for g, x in BOOK.limits.items() for k in x}
    assert "exit.stop_percent: sells this far below the buy price; 0.5 to 30 percent or off" in \
        ai_tools.system(BOOK)
    rules = ai_tools.changed(PARSED, [*change("entry.above_vwap", "true"),
                                      *change("entry.to_time", "11:00")], BOOK)
    assert rules_as_mapping(rules, BOOK)["entry"]["above_vwap"] is True
    assert ai_tools.changed(rules, change("entry.above_vwap", "off"), BOOK).entry.above_vwap is None
    for bad in (change("entry.rise_percent", "off"), change("entry.nope", "1"), "x", [{"rule": 1}]):
        with pytest.raises(BacktestRefused, match="rules_invalid"):
            ai_tools.changed(PARSED, bad, BOOK)


class Sdk:
    """The parts of the `anthropic` module the client uses."""

    class APIStatusError(Exception):
        status_code = 529

    class AuthenticationError(APIStatusError): ...
    class PermissionDeniedError(APIStatusError): ...
    class RateLimitError(APIStatusError): ...
    class APIConnectionError(Exception): ...

    def __init__(self, error=None):
        self.error, self.asked = error, {}
        self.messages = self

    def Anthropic(self, timeout):  # noqa: N802 - the SDK's name
        return self

    def stream(self, **asked):
        self.asked = asked
        return self

    def __enter__(self):
        if self.error:
            raise self.error
        return self

    def __exit__(self, *_):
        return False

    def __iter__(self):
        return iter([types.SimpleNamespace(type="text", text=t) for t in ("He", "llo")])

    def get_final_message(self):
        block = types.SimpleNamespace
        return block(content=[block(type="thinking"), block(type="text", text="Hello"),
                              block(type="tool_use", id="1", name="see_stock", input={})],
                     stop_reason="tool_use",
                     usage=block(input_tokens=1, output_tokens=2,
                                 cache_creation_input_tokens=None, cache_read_input_tokens=3))


def test_the_client_sends_one_streamed_request():
    sdk, texts = Sdk(), []
    reply = AnthropicAi(AI, {"ANTHROPIC_API_KEY": "x"}, sdk).send(
        "s", [], [], False, texts.append, lambda: False)
    assert texts == ["He", "Hello"] and reply.text == "Hello" and reply.usage == Usage(1, 2, 0, 3)
    assert reply.calls == (Call("1", "see_stock", {}),)
    assert sdk.asked["model"] == AI.ai_model and sdk.asked["tool_choice"] == {"type": "none"}
    with pytest.raises(Stopped):
        AnthropicAi(AI, {"ANTHROPIC_API_KEY": "x"}, sdk).send(
            "s", [], [], True, texts.append, lambda: True)


@pytest.mark.parametrize("error, cause", [
    (Sdk.AuthenticationError(), "ai_key_refused"), (Sdk.RateLimitError(), "ai_busy_there"),
    (Sdk.APIStatusError(), "ai_error"), (Sdk.APIConnectionError(), "ai_unreachable"),
])
def test_the_clients_failures_have_one_cause_each(error, cause):
    with pytest.raises(BacktestRefused) as caught:
        AnthropicAi(AI, {"ANTHROPIC_API_KEY": "x"}, Sdk(error)).send(
            "s", [], [], True, lambda _: None, lambda: False)
    assert caught.value.cause == cause


def test_without_a_key_the_client_says_so():
    with pytest.raises(BacktestRefused, match="ai_key_missing"):
        AnthropicAi(AI, {}, Sdk())


@pytest.fixture
def command(make, tmp_path, monkeypatch):
    """Runs the command on a copy of the config, `during` beside it, then ends it by a signal."""
    shutil.copytree(ROOT / "config", tmp_path / "config")
    (tmp_path / "data").mkdir()
    folder = tmp_path / "data" / "backtest"
    shutil.copytree(tmp_path / "days", folder / "days")
    monkeypatch.setattr(os, "nice", lambda _: 0)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    before = {name: signal.getsignal(name) for name in (signal.SIGTERM, signal.SIGINT)}
    chat = Chat(folder, AI, ALL_SETTINGS.runs.backtest_request_bytes, BOOK)

    def command(during=lambda chat: None):
        def beside():
            try:
                until(lambda: (chat.folder / "state.json").exists())
                during(chat)
            finally:
                if signal.getsignal(signal.SIGTERM) != before[signal.SIGTERM]:
                    os.kill(os.getpid(), signal.SIGTERM)

        thread = threading.Thread(target=beside)
        thread.start()
        code = main(["--config", str(tmp_path / "config" / "bot.toml"), "rules-assistant"])
        thread.join()
        return code, chat

    yield command
    for name, handler in before.items():
        signal.signal(name, handler)


def until(met, seconds=20):
    end = time.monotonic() + seconds
    while not met() and time.monotonic() < end:
        time.sleep(0.01)
    assert met()


def test_the_command_without_a_key_stays_up_and_says_why(command, capsys):
    code, chat = command()
    assert (code, chat.cause()) == (0, "ai_key_missing")
    assert "off: ai_key_missing" in capsys.readouterr().out


def test_the_command_answers_until_it_is_stopped(command, monkeypatch):
    client = Fake(says("Hello."))
    monkeypatch.setattr("tickr.backtest.rules.ai_client.AnthropicAi", lambda _: client)
    monkeypatch.setattr("tickr.backtest.rules.assistant.trading_until", lambda *_: None)

    def during(chat):
        os.utime(chat.folder / "state.json", (1, 1))
        until(lambda: chat.cause() is None)  # touched while it waits
        chat.ask("?", PARSED, DAYS[0], DAYS[-1])
        until(lambda: [a.state for a in chat.read()] == ["done"])

    code, chat = command(during)
    assert (code, chat.read()[0].text, len(client.sent)) == (0, "Hello.", 1)
