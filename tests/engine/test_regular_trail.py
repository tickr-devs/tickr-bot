"""The regular-session stop trail (`Engine._trail_broker`): the bot-watched stop's rule applied
to a regular trade's broker STOP_LOSS, moved by one in-place replace per decision and taken
into our records only once Detail shows the new price."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr.broker.base import OutcomeUnknown
from tickr.engine.core import Fence, Leg
from tickr.risk.timers import WindowKind
from tickr.runtime.extended_watch import ExtendedWatchFeed
from tickr.runtime.massive_feed import IdleFeed

from .test_watched_stop_engine import CFG, POLL, Rig, guard, open_regular, stops

INTERVAL = float(CFG.session.regular_trail_min_interval_seconds)
CONFIRM = float(CFG.session.regular_trail_confirm_seconds)
ESCALATE = float(CFG.session.regular_trail_escalate_seconds)
NS = 10**9


@pytest.fixture
def rig(tmp_path: Path):
    r = Rig(tmp_path)
    yield r
    r.store.close()


def regular(rig: Rig) -> str:
    t = open_regular(rig)  # filled at 10.00, stop 9.80: risk distance 0.20
    guard(rig, WindowKind.REGULAR)
    rig.run()
    return t


def kinds(rig: Rig, t: str) -> list[str]:
    [stop] = stops(rig, t)
    return [r["kind"] for r in rig.store.query(
        "SELECT kind FROM journal WHERE key = ? AND kind LIKE 'replace-%' ORDER BY seq",
        (stop.client_order_id,))]


def with_session(rig: Rig, monkeypatch: pytest.MonkeyPatch, **values) -> None:
    cfg = rig.engine.config
    monkeypatch.setattr(rig.engine, "config",
                        replace(cfg, session=replace(cfg.session, **values)))


def test_the_broker_stop_rises_behind_the_bid_once_detail_shows_it(rig: Rig) -> None:
    t = regular(rig)
    [stop] = stops(rig, t)
    rig.bid = D("10.50")
    rig.run()
    assert rig.broker.replaced == [(stop.client_order_id, D(2), D("10.30"))]
    rig.run(2)  # the stop's Detail is read: it shows 10.30
    [stop] = stops(rig, t)
    assert (stop.stop_price, rig.engine.trade(t).stop_price) == (D("10.30"), D("10.30"))
    assert kinds(rig, t) == ["replace-intent", "replace-attempted", "replace-acknowledged",
                             "replace-confirmed"]
    assert not rig.engine.fences()


def sub_dollar(rig: Rig) -> str:
    """377 shares filled at 0.52, broker stop sent at 0.3967 (risk distance 0.1233); the broker's
    rows show prices rounded to the cent, as Webull's do."""
    rig.broker.cent_rows = True
    rig.bid = D("0.52")
    rig.engine.recover()
    t = rig.engine.open_trade("ABC", D(377), D("0.5263"), D("0.3967"), D(50))
    entry = [o for o in rig.engine.orders(t) if o.leg is Leg.ENTRY][0]
    rig.broker.fill(entry.client_order_id, D(377), D("0.52"))
    rig.run(3)
    assert any(rig.engine.protects(s) for s in stops(rig, t))
    guard(rig, WindowKind.REGULAR)
    rig.run()
    return t


def test_a_sub_dollar_stop_trails_in_cents_and_its_rounded_row_confirms_it(rig: Rig) -> None:
    t = sub_dollar(rig)
    [stop] = stops(rig, t)
    rig.bid = D("0.5287")  # 0.4054 is the cent 0.41 rounds from, but down in cents 0.40: as shown
    rig.run(2)
    assert rig.broker.replaced == []
    rig.bid = D("0.54")  # 0.4167: sent as 0.41, the row shows 0.41
    rig.run()
    assert rig.broker.replaced == [(stop.client_order_id, D(377), D("0.41"))]
    rig.run(2)
    [stop] = stops(rig, t)
    assert (stop.stop_price, rig.engine.trade(t).stop_price) == (D("0.41"), D("0.41"))
    assert kinds(rig, t)[-1] == "replace-confirmed"
    assert rig.engine.protects(stop) and not rig.engine.fences()


def test_a_broker_showing_finer_prices_trails_on_its_own_row_step(rig: Rig) -> None:
    """The trail target is cut to the broker's `row_price_step`, not to a fixed cent: rows
    that show four decimals let the stop rise to 0.4054, which Webull's cent rows cannot show
    apart from 0.41 (so the cent test above sends nothing at this bid)."""
    rig.broker.capabilities = replace(rig.broker.capabilities, row_price_step=D("0.0001"))
    t = sub_dollar(rig)
    [stop] = stops(rig, t)
    rig.bid = D("0.5287")
    rig.run()
    assert rig.broker.replaced == [(stop.client_order_id, D(377), D("0.4054"))]
    rig.run(2)
    [stop] = stops(rig, t)
    assert (stop.stop_price, rig.engine.trade(t).stop_price) == (D("0.4054"), D("0.4054"))
    assert kinds(rig, t)[-1] == "replace-confirmed" and not rig.engine.fences()


def test_a_sub_dollar_replace_not_taken_is_told_by_the_rounded_old_price(rig: Rig) -> None:
    t = sub_dollar(rig)
    rig.broker.replace_outcomes.append("unknown-lost")  # the row keeps showing 0.40
    rig.bid = D("0.54")
    rig.run()
    rig.run(int(CONFIRM / POLL) + 1)
    assert kinds(rig, t)[:4] == ["replace-intent", "replace-attempted", "replace-unknown",
                                 "replace-not-taken"]
    assert not rig.engine.fences()


def test_it_never_moves_down_nor_by_less_than_the_step_nor_too_often(rig: Rig) -> None:
    t = regular(rig)
    rig.bid = D("10.50")
    rig.run(3)
    rig.bid = D("10.40")  # lower: never down
    rig.run(int(INTERVAL / POLL) + 2)
    rig.bid = D("10.52")  # 10.32 is under 0.5 % above 10.30
    rig.run(2)
    assert len(rig.broker.replaced) == 1
    rig.bid = D("11.00")
    rig.run()
    assert rig.broker.replaced[-1][2] == D("10.80")
    rig.bid = D("12.00")  # within the interval of the last request: waits
    rig.run()
    assert len(rig.broker.replaced) == 2
    rig.run(int(INTERVAL / POLL) + 1)
    assert rig.broker.replaced[-1][2] == D("11.80")
    rig.run(2)
    assert rig.engine.trade(t).stop_price == D("11.80")


def test_a_refused_replace_leaves_the_stop_and_raises_no_fence(rig: Rig) -> None:
    t = regular(rig)
    rig.broker.replace_outcomes.append("refuse")
    rig.bid = D("10.50")
    rig.run(3)
    [stop] = stops(rig, t)
    assert stop.stop_price == D("9.80") and rig.engine.trade(t).stop_price == D("9.80")
    assert kinds(rig, t)[-1] == "replace-not-sent"
    assert not rig.engine.fences()


def test_an_unknown_answer_is_settled_by_detail_never_resent(rig: Rig) -> None:
    t = regular(rig)
    rig.broker.replace_outcomes.append("unknown")  # moved at Webull, the answer lost
    rig.bid = D("10.50")
    rig.run(3)
    assert len(rig.broker.replaced) == 1
    assert rig.engine.trade(t).stop_price == D("10.30")
    assert kinds(rig, t)[-2:] == ["replace-unknown", "replace-confirmed"]


def test_a_replace_detail_shows_not_taken_keeps_the_old_stop_without_a_fence(rig: Rig) -> None:
    t = regular(rig)
    rig.broker.replace_outcomes.append("unknown-lost")  # nothing changed, no answer
    rig.bid = D("10.50")
    rig.run()
    rig.run(int(CONFIRM / POLL) - 1)
    assert len(rig.broker.replaced) == 1  # within the confirm time: only Detail is read
    assert rig.engine.trade(t).stop_price == D("9.80")
    rig.run(int(INTERVAL / POLL) + 3)  # the old price shown: not taken, then a new decision
    assert len(rig.broker.replaced) == 2 and not rig.engine.fences()
    assert kinds(rig, t) == ["replace-intent", "replace-attempted", "replace-unknown",
                             "replace-not-taken", "replace-intent", "replace-attempted",
                             "replace-acknowledged", "replace-confirmed"]
    assert rig.engine.trade(t).stop_price == D("10.30")


def test_a_not_taken_target_shown_later_is_the_stop_not_a_conflict(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = regular(rig)
    rig.broker.replace_outcomes.append("unknown-lost")
    rig.bid = D("10.50")
    rig.run()
    with_session(rig, monkeypatch, regular_stop_trails=False)  # no second request
    rig.run(int(CONFIRM / POLL) + 2)
    assert kinds(rig, t)[-1] == "replace-not-taken"
    rig.engine._trail_late.clear()  # a new process: the journal names the late target
    rig.engine.recover()
    [stop] = stops(rig, t)
    rig.broker.orders[stop.client_order_id] = replace(
        rig.broker.orders[stop.client_order_id], stop_price=D("10.30"))  # applied late
    rig.run(3)
    assert rig.engine.trade(t).stop_price == D("10.30")
    assert kinds(rig, t)[-1] == "replace-confirmed" and not rig.engine.fences()
    assert len(rig.broker.replaced) == 1


def test_a_replace_detail_never_answers_goes_to_the_operator(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    t = regular(rig)
    [stop] = stops(rig, t)
    rig.broker.replace_outcomes.append("unknown-lost")
    rig.bid = D("10.50")
    rig.run()
    answer = rig.broker.order_detail

    def unreadable(cid: str):
        if cid == stop.client_order_id:
            raise OutcomeUnknown("read timed out")
        return answer(cid)

    monkeypatch.setattr(rig.broker, "order_detail", unreadable)
    monkeypatch.setattr(rig.broker, "open_orders", lambda *a, **k: (_ for _ in ()).throw(
        OutcomeUnknown("read timed out")))
    rig.run(int(ESCALATE / POLL) + 2)
    assert len(rig.broker.replaced) == 1  # never resent
    assert f"{Fence.REPLACE_UNRESOLVED}:{stop.client_order_id}" in rig.engine.fences()
    assert rig.engine.trade(t).stop_price == D("9.80")
    assert "replace-escalated" in kinds(rig, t)


def test_a_stop_replaced_by_a_new_order_is_fenced_at_once(rig: Rig) -> None:
    t = regular(rig)
    rig.broker.replace_outcomes.append("new-id")  # Webull ends ours and makes a new one
    rig.bid = D("10.50")
    rig.run(3)
    [stop] = stops(rig, t)
    assert f"{Fence.REPLACE_UNRESOLVED}:{stop.client_order_id}" in rig.engine.fences()
    assert len([s for s in rig.broker.sent if s.order_type == stop.order_type]) == 1


def test_a_start_mid_replace_lets_detail_decide(rig: Rig) -> None:
    t = regular(rig)
    rig.broker.replace_outcomes.append("unknown")
    rig.bid = D("10.50")
    rig.epoch += POLL
    rig.mono += POLL
    rig.engine.step()
    rig.engine._trailing.clear()  # the process ended before any Detail read
    rig.engine.recover()
    rig.run(3)
    assert rig.engine.trade(t).stop_price == D("10.30")
    assert kinds(rig, t)[-1] == "replace-confirmed"
    assert len(rig.broker.replaced) == 1


def test_all_trades_together_stay_under_the_replaces_per_minute(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    with_session(rig, monkeypatch, regular_trail_replaces_per_minute=1)
    regular(rig)
    other = rig.engine.open_trade("XYZ", D(2), D(10), D("9.80"), D(1))
    entry = [o for o in rig.engine.orders(other) if o.leg.value == "entry"][0]
    rig.broker.fill(entry.client_order_id, D(2), D(10))
    rig.run(3)
    rig.bid = D("10.50")
    rig.run(3)
    assert len(rig.broker.replaced) == 1
    rig.run(int(60 / POLL) + 1)
    assert len(rig.broker.replaced) == 2


@pytest.mark.parametrize("window", [WindowKind.PRE, None])
def test_no_replace_while_the_regular_session_is_not_open(rig: Rig, window) -> None:
    open_regular(rig)
    guard(rig, window)
    rig.bid = D("10.50")
    rig.run(3)
    assert rig.broker.replaced == []


def test_switched_off_the_broker_stop_stays(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    with_session(rig, monkeypatch, regular_stop_trails=False)
    t = regular(rig)
    rig.bid = D("10.50")
    rig.run(3)
    assert rig.broker.replaced == [] and rig.engine.trade(t).stop_price == D("9.80")


def test_a_book_too_wide_raises_nothing(rig: Rig) -> None:
    regular(rig)
    rig.bid, rig.ask_gap = D("10.50"), D("0.50")
    rig.run(3)
    assert rig.broker.replaced == []


class Stream(IdleFeed):
    """The Massive feed with its connection up: books arrive as the test adds them."""

    def up(self) -> bool:
        return True


def test_the_trail_runs_on_the_book_the_real_massive_watch_serves(rig: Rig) -> None:
    feed = ExtendedWatchFeed(rig.engine.config, Stream(), rig.store, "watch001", rig.now,
                             lambda at: WindowKind.REGULAR)
    rig.engine.watch_quote = feed.quote
    rig.engine.watch_refresh = feed.refresh
    t = regular(rig)
    [stop] = stops(rig, t)
    feed.feed.ticks.subscribe(["ABC"], int(rig.now().timestamp() * NS))
    at = int(rig.now().timestamp() * NS)
    feed.feed.ticks.add("quotes", [{"ticker": "ABC", "bid_price": 10.5, "ask_price": 10.51,
                                    "bid_size": 100, "ask_size": 100, "sip_timestamp": at}],
                        at, "test")
    rig.run(2)  # one pass takes the book (the symbol is followed for its book only), the next
    assert feed.feed.followed == {"ABC"}  # trails from it
    assert rig.broker.replaced == [(stop.client_order_id, D(2), D("10.30"))]
