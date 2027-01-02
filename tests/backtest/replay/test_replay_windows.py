"""The replay over the bot's whole trading day: pre-market, regular session and post-market."""

from __future__ import annotations

from datetime import date, time
from decimal import Decimal

from tickr.backtest.replay.engine import SignalOutcome, replay
from tickr.backtest.replay.steps import session_clock
from tickr.strategy.base import Decision, Verdict
from tickr.types import ExitReason

from .conftest import BOT_TOML, FLAT, at, enter, series

LIVE = session_clock(BOT_TOML)
RECORDED = session_clock(BOT_TOML, recorded=True)
ENTER = enter("10.00", "10.10", "9.80")
FILLS = ("10.05", "10.12", "10.02", "10.08")
ABOVE = ("10.50", "10.60", "10.40", "10.55")


class ByMinute:
    """Decides by the New York minute of the last bar; records every context."""

    version = "1"

    def __init__(self, script, name="price-action-v3"):
        self.name = name
        self.script = {at(minute): spec for minute, spec in script.items()}
        self.contexts = []

    def evaluate(self, context):
        self.contexts.append(context)
        spec = dict(self.script.get(context.bars[-1].start, {"verdict": Verdict.IGNORE}))
        return Decision(self.name, self.version, context.symbol, spec.pop("verdict"), (), **spec)


def run(settings, strategy, bars, clock=LIVE):
    return replay(lambda: strategy, {"ABC": bars}, settings, clock, None)


def test_a_position_goes_through_the_hand_overs_and_is_flattened_in_the_evening(settings):
    bars = (*series("08:00", [FLAT, FILLS]), *series("09:30", [FLAT]), *series("15:50", [FLAT]),
            *series("16:00", [FLAT]), *series("19:48", [FLAT, ("10.20", "10.25", "10.15",
                                                               "10.20")]))
    (trade,) = run(settings, ByMinute({"08:00": ENTER}), bars).trades
    assert trade.entry_time == at("08:01")
    assert (trade.exit_reason, trade.exit_time) == (ExitReason.FLATTEN, at("19:49"))
    assert trade.exit_price == Decimal("10.20") - settings.slippage(Decimal("10.20"))


def test_an_entry_still_pending_at_a_hand_over_is_cancelled(settings):
    bars = (*series("15:58", [FLAT, ABOVE]), *series("16:00", [FILLS]))
    (signal,) = run(settings, ByMinute({"15:58": ENTER}), bars).signals
    assert (signal.outcome, signal.cause) == (SignalOutcome.MISSED, "the session ended")


def test_entries_are_taken_until_the_hand_over_and_until_the_evening_s_last_entry(settings):
    script = dict.fromkeys(("15:58", "15:59", "19:41", "19:42"), ENTER)
    bars = (*series("15:58", [FLAT, ABOVE]), *series("19:41", [ABOVE, ABOVE, ABOVE]))
    signals = run(settings, ByMinute(script), bars).signals
    assert {s.bar_start: (s.outcome, s.cause) for s in signals} == {
        at("15:58"): (SignalOutcome.MISSED, "the session ended"),
        at("15:59"): (SignalOutcome.IGNORED, "entry pending"),
        at("19:41"): (SignalOutcome.MISSED, "last entry time"),
        at("19:42"): (SignalOutcome.IGNORED, "entry pending")}


def test_each_window_sees_its_own_bars_and_the_regular_sessions_before_the_day(settings):
    before = date(2026, 11, 9)
    past = (series("08:00", [FLAT], day=before), series("10:00", [FLAT, FLAT], day=before),
            series("17:00", [FLAT], day=before))
    today = (series("08:00", [FLAT, FLAT]), series("09:30", [FLAT]), series("16:00", [FLAT]))
    strategy = ByMinute({})
    run(settings, strategy, sum((*past, *today), ()))
    seen = [(c.extended, c.session_open.timetz().replace(tzinfo=None), c.bars, c.prior_sessions)
            for c in strategy.contexts[-4:]]
    history = (past[1],)
    assert seen == [
        (True, time(4), past[1] + today[0][:1], history),
        (True, time(4), past[1] + today[0], history),
        (False, time(9, 30), past[1] + today[1], history),
        (True, time(16), past[1] + today[2], history)]


def test_outside_the_regular_session_only_the_listed_strategies_are_asked(settings):
    bars = (*series("08:00", [FLAT, FILLS]), *series("09:30", [FLAT]), *series("16:00", [FLAT]))
    other = ByMinute({"08:00": ENTER}, name="another")
    assert run(settings, other, bars).signals == ()
    assert [c.bars[-1].start for c in other.contexts] == [at("09:30")]
    # A recorded decision is the bot's own: it is replayed where it was taken.
    (signal,) = run(settings, ByMinute({"08:00": ENTER}, name="another"), bars, RECORDED).signals
    assert signal.outcome is SignalOutcome.FILLED


def test_bars_outside_the_trading_day_are_not_decided_on(settings):
    strategy = ByMinute({})
    run(settings, strategy, (*series("03:59", [FLAT, FLAT]), *series("20:00", [FLAT])))
    assert [c.bars[-1].start for c in strategy.contexts] == [at("04:00")]
