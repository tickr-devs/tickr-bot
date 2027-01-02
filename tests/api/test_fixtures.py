"""Contract fixtures for client tests (the macOS app's Swift tests decode every one of them).

Files are named `<schema name>[.<variant>].json`. They are generated from the contract code;
regenerate with `TICKR_WRITE_FIXTURES=1 pytest tests/api/test_fixtures.py` and review the diff.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from tickr.advisor_files import OwnerVerdict
from tickr.advisor_files import Verdict as HoldoutVerdict
from tickr.api import alerts as alerts_api
from tickr.api import contract
from tickr.api.advisor import NO_FOLDER as NO_ADVISOR_FOLDER
from tickr.api.cleanday import NOT_RECORDED
from tickr.api.contract import (
    AccountOrder,
    AccountPosition,
    AccountResponseV1,
    Agreement,
    BackupJobV1,
    BarsV1,
    BarV1,
    BotStartV1,
    BotState,
    ChartBarV1,
    ChartInterval,
    ChartLiveResponseV1,
    ChartRange,
    ChartSession,
    ChartV1,
    CheckV1,
    CleanCause,
    CleanCauseKind,
    CleanDay,
    CleanOccurrence,
    CleanVerdict,
    CommandAcceptedV1,
    CommandKind,
    CommandV1,
    ConfigKeyV1,
    ConfigSectionV1,
    ConfigV1,
    DayEventKind,
    DayEventsV1,
    DayEventV1,
    DaySummary,
    DaysV1,
    DayTrade,
    DayV1,
    DecisionsV1,
    DecisionV1,
    EntrySend,
    ErrorV1,
    ExplainV1,
    FastMoverRulesV1,
    FastMoverV1,
    Fence,
    FlowChipV1,
    FlowReconcileV1,
    FlowStage,
    FlowStageV1,
    FlowStopState,
    FlowStopV1,
    FlowV1,
    JobsV1,
    JournalRowV1,
    JournalV1,
    LabReplayLegV1,
    LabReplayState,
    LabReplaySummaryV1,
    LabReplayV1,
    LabVersionRole,
    LabVersionV1,
    LatestSizeV1,
    LaunchdJobV1,
    LiveQuote,
    MoversV1,
    NextSessionV1,
    NightlyFetchJobV1,
    ObserverDecisionV1,
    ObserversV1,
    ObserverTradeV1,
    ObserverV1,
    PairedV1,
    PendingCommandsV1,
    PriceAfterV1,
    QuotesResponseV1,
    QuotesV1,
    ReconcileJobV1,
    RiskSettings,
    SessionKind,
    SessionSettings,
    SessionTimesV1,
    SessionV1,
    SettingChangeState,
    SettingDifferenceV1,
    SettingsDevice,
    SettingsV1,
    SettingsVersionKind,
    SettingsVersionState,
    SizeBinding,
    SizeLimitV1,
    SkippedSignalV1,
    SkippedV1,
    StatusResponseV1,
    StrategyId,
    SymbolReachV1,
    SymbolRowV1,
    SymbolSourceV1,
    SymbolStage,
    SymbolStageCountV1,
    SymbolState,
    SymbolsV1,
    TradeWhatIfSignalsV1,
    TradeWhatIfTradeV1,
    TradeWhatIfV1,
    WatchingRowV1,
    WatchingV1,
    WhatIfV1,
)
from tickr.api.history import NO_ENTRY, NOT_READ
from tickr.api.performance import performance
from tickr.api.schedule import OPERATOR_STOPPED
from tickr.data.base import ScreenerKind
from tickr.replay.engine import ExitReason
from tickr.research.records import Admission
from tickr.runtime.alert_routing import Routing
from tickr.runtime.alerts import AlertKind
from tickr.settings_schema import Applies, Cause, Compare, Kind, Loosens, Unit
from tickr.strategy.base import Verdict

from . import simulation_samples
from .samples import POSITION, T0, account, entry, run_facts, served, status
from .schema_check import errors

FIXTURES = Path(__file__).resolve().parent / "fixtures"
LIMIT_CAUSE = "POSITION_LIMIT_REACHED: 1 open position(s), limit 1"
# As past days recorded it (New York offsets, microseconds); no check writes it any more.
COOLDOWN_CAUSE = ("SYMBOL_COOLDOWN: ZNTH closed at a loss at 2026-11-16T10:14:07.250000-05:00; "
                  "no entry before 2026-11-16T10:44:07.250000-05:00")
POLL = Decimal("3")
DAY = date(2026, 11, 16)
LAB_SUMMARY = LabReplaySummaryV1(
    DAY - timedelta(days=25), DAY - timedelta(days=2), 20, 1, 143, 37, Decimal("43.24"),
    Decimal("0.18"), Decimal("6.66"), Decimal("1.41"), Decimal("-0.21"), Decimal("0.57"),
    Decimal("95"), Decimal("4.20"), 22, Decimal("412.50"), Decimal("187.00"))
LAB_VERSIONS = (
    LabVersionV1("price-action-v1", "price-action-v1", "1", LabVersionRole.ACTIVE, None),
    LabVersionV1("price-action-v2", "price-action-v2", "2", LabVersionRole.OBSERVER, None),
    LabVersionV1("volume-shock-v1", "volume-shock-v1", "1", LabVersionRole.CANDIDATE, None),
    LabVersionV1("my-idea", None, None, LabVersionRole.CANDIDATE,
                 "my-idea: strategy.toml has no [strategy] name"))
LAB_DAYS = tuple(DAY - timedelta(days=d) for d in (3, 4, 5, 6, 7, 10, 11))


NY = "America/New_York"
# T0 is 10:00 New York on Monday 2026-11-16: inside its 04:00-20:00 run (EST, UTC-5).
RUNNING = contract.BotScheduleV1(NY, True, datetime(2026, 11, 17, 1, 0, tzinfo=UTC),
                                 datetime(2026, 11, 17, 9, 0, tzinfo=UTC),
                                 datetime(2026, 11, 18, 1, 0, tzinfo=UTC), date(2026, 11, 16),
                                 datetime(2026, 11, 16, 9, 0, tzinfo=UTC))
# Saturday 2026-11-21: off until Monday 04:00 New York; Friday was the last run.
OFF = contract.BotScheduleV1(NY, False, None, datetime(2026, 11, 23, 9, 0, tzinfo=UTC),
                             datetime(2026, 11, 24, 1, 0, tzinfo=UTC), date(2026, 11, 20))


def _response(st, age, stale, cause=None, schedule=RUNNING,
              schedule_cause=None) -> StatusResponseV1:
    return StatusResponseV1(served_at=T0 + timedelta(seconds=2),
                            status=None if st is None else served(st), age_seconds=age,
                            stale=stale, unavailable_cause=cause,
                            summary=contract.summarize(st, age, stale, cause), poll_seconds=POLL,
                            api_started_at=T0 - timedelta(hours=1), schedule=schedule,
                            schedule_cause=schedule_cause)


def _readiness() -> contract.ReadinessV1:
    state, code = contract.ReadinessState, contract.ReadinessCode
    on = contract.Gate(True, "trading enabled by configuration", "trading_enabled", {})
    off = contract.Gate(False, "trading is disabled for environment 'production'",
                        "trading_disabled", {"environment": "production"})
    mismatch = "owner authorization does not match the current config digest"
    return contract.ReadinessV1(
        served_at=T0, environment="sandbox", config_digest="9a28" + "0" * 60, gate=on,
        environments=(
            contract.EnvironmentReadinessV1("sandbox", True, True, False, None, on, None),
            contract.EnvironmentReadinessV1(
                "production", False, False, True, None, off,
                contract.AuthorizationRecordV1(
                    "authorization/production.toml", True, "production", "2026-11-20", False,
                    False, mismatch, "authorization_digest_mismatch", {}))),
        checklist=(
            contract.ReadinessCheckV1(code.CLEAN_DAYS, "sandbox", state.FAIL, "3 / 5",
                                      "3 clean days of 5"),
            contract.ReadinessCheckV1(code.PREFLIGHT, "sandbox", state.PASS, "2026-11-16", None),
            contract.ReadinessCheckV1(code.UNATTENDED_SAFEGUARD, "sandbox", state.UNKNOWN,
                                      "2026-11-13", "the watchdog last started on 2026-11-13, "
                                      "not today"),
            contract.ReadinessCheckV1(code.KEYS, "production", state.UNKNOWN, None,
                                      "this process holds none of them"),
            contract.ReadinessCheckV1(code.TRADING_ENABLED, "production", state.FAIL, None,
                                      "[environments.production] trading_enabled is false"),
            contract.ReadinessCheckV1(code.AUTHORIZATION, "production", state.FAIL, None,
                                      mismatch)))


def _settings_file(before: str, after: str) -> contract.SettingsVersionFileV1:
    return contract.SettingsVersionFileV1("platform", "config/bot.toml", before, after)


_settings_version_1 = contract.SettingsVersionV1(
    1, SettingsVersionKind.APPLY, T0, SettingsDevice.PHONE, True, None, SettingsVersionState.DONE,
    (_settings_file("a" * 64, "b" * 64),), (
        contract.SettingsVersionChangeV1("platform", "risk.max_open_positions", "2", "1",
                                         Applies.AT_ONCE, SettingChangeState.WRITTEN, None, None),
        contract.SettingsVersionChangeV1("platform", "risk.max_daily_loss_usd", "50", "60",
                                         Applies.NEXT_SESSION, SettingChangeState.PROMOTED,
                                         T0.date(), 2)), "iPhone")


def _broker() -> dict[str, object]:
    """GET /broker in the states the apps show: working, a replacement waiting for a restart,
    a removal waiting until flat, disconnected, and a live key checked but off or on."""
    key = contract.BrokerKeyV1("8K2Q", "\u2022\u2022\u2022\u20224417", 3,
                               T0 - timedelta(seconds=4), contract.BrokerKeyState.WORKING, None,
                               account_digest="5f" * 32)
    paper = contract.BrokerEnvironmentV1("sandbox", False, key, None, None, None)
    limits = contract.LiveLimitsV1(Decimal(5000), Decimal(1000), 20)
    live = contract.BrokerEnvironmentV1(
        "production", True,
        replace(key, key_last4="M3V9", account_label="\u2022\u2022\u2022\u20229021", generation=1,
                account_digest="c3" * 32),
        None, True, False)
    replacing = contract.BrokerChangeV1(
        contract.BrokerChangeKind.REPLACE, contract.BrokerChangeState.RESTART_PENDING, "7Z1A",
        "\u2022\u2022\u2022\u20224417", T0 - timedelta(minutes=3), None)
    removing = contract.BrokerChangeV1(
        contract.BrokerChangeKind.REMOVE_WHEN_FLAT, contract.BrokerChangeState.WAITING_FLAT,
        None, None, T0 - timedelta(minutes=10), None)
    return {
        "broker-v1": contract.BrokerV1((paper, live)),
        "broker-v1.replace-pending": contract.BrokerV1((replace(paper, change=replacing),)),
        "broker-v1.remove-when-flat": contract.BrokerV1((replace(paper, change=removing),)),
        "broker-v1.disconnected": contract.BrokerV1((
            replace(paper, active=None), replace(live, active=None, live_ready=False))),
        "broker-key-answer-v1": contract.BrokerKeyAnswerV1(None, contract.BrokerKeyAttemptV1(
            "Zk3xQ0", contract.BrokerKeyAttemptState.VALID, "7Z1A", None,
            T0 + timedelta(minutes=5), (contract.BrokerKeyChoiceV1(
                "h1Vb9", "Margin \u00b7 \u2022\u2022\u2022\u2022 4417"),)), 4, None),
        "broker-key-answer-v1.refused": contract.BrokerKeyAnswerV1(contract.BrokerKeyCauseV1(
            contract.BrokerKeyCause.CHANGE_UNDER_WAY,
            "another key change is under way (replace)"), None, None, None),
        "broker-v1.live-on": contract.BrokerV1((paper, replace(
            live, live_on=True, live_state=contract.LiveState.ON))),
        "broker-v1.live-limits-changed": contract.BrokerV1((paper, replace(
            live, live_on=True, live_state=contract.LiveState.LIMITS_CHANGED,
            limits_to_confirm=True))),
        "live-intent-v1": contract.LiveIntentV1(
            "production", "aWQ", contract.LiveConfirms.LIVE_ON,
            "tickr-live-on/v2\naWQ\nproduction\n" + "a" * 64 + "\n3\n" + "b" * 64
            + "\n-\n2\n5\n1\nf1\n4", limits, None, None, (),
            T0 + timedelta(seconds=120)),
        "live-intent-v1.next-limits": contract.LiveIntentV1(
            "production", "aWR", contract.LiveConfirms.NEXT_LIMITS,
            "tickr-live-on/v2\naWR\nproduction\n" + "a" * 64 + "\n3\n" + "b" * 64
            + "\n" + "c" * 64 + "\n2\n6\n1\nf1\n4", limits,
            replace(limits, max_daily_loss_usd=Decimal(7000)), T0 + timedelta(hours=20),
            ("risk.max_daily_loss_usd",), T0 + timedelta(seconds=120)),
    }


def _closing(step: contract.CloseStep, sold: str,
             since: datetime | None) -> contract.StatusResponseV1:
    """The sample status as served while the close of its position is at `step`; a close that
    works has no stop left (the exit path cancelled it before the sale), and a stop never confirmed
    off is unknown. Its fence, the one of a refused closing order (on the trade), or of that stop
    (on its order), blocks entries."""
    stop = (POSITION.stop if since is not None
            else contract.Stop(contract.StopState.MISSING, None, None))
    fenced = "t1"
    left = POSITION.quantity - Decimal(sold)  # a position is what is left of it
    if step is contract.CloseStep.STOP_UNCONFIRMED:
        assert stop.client_order_id is not None
        fenced, stop = stop.client_order_id, replace(stop, state=contract.StopState.UNKNOWN)
    position = replace(POSITION, stop=stop, quantity=left)
    st = status(position=position, positions=(position,))
    if step is contract.CloseStep.SELLING:
        kind, code = "closing", "close_selling"
        cause = f"a close sells {left} of {left}; no stop while it works"
        params = {"selling": str(left), "expected": str(left)}
    elif step is contract.CloseStep.STOP_UNCONFIRMED:
        kind, code = "detail-unreadable", "stop_cancel_unconfirmed"
        cause = ("stop cancel sent and its Detail unreadable for 60 s: the stop may be gone and "
                 "nothing is sold; check the position in the Webull app")
        params = {"seconds": "60", "broker": "Webull"}
    else:
        kind, code = "exit-refused", "exit_refused_stop_again"
        cause, params = "closing order refused; the stop is placed again, operator must look", {}
    fence = contract.Fence(f"{kind}:{fenced}", T0, cause, code, params)
    st = replace(st, fences=(*st.fences, fence), entry_block=contract.EntryBlock(
        kind.replace("-", "_"), f"{fence.kind}: {cause}", params={"fence": code, **params}))
    return replace(_response(st, Decimal("2.000"), False), status=contract.served_status(
        st, run_facts(st.run_id or "", st.written_at),
        (contract.PositionCloseV1(POSITION.symbol, step, Decimal(sold), since),)))


def _sold_by_hand() -> contract.StatusResponseV1:
    fence = contract.Fence("quantity-mismatch:t1", T0, "broker holds 0, Detail says 10",
                           "quantity_mismatch", {"held": "0", "expected": "10"})
    st = status(fences=(fence,))
    return replace(_response(st, Decimal("2.000"), False), status=contract.served_status(
        st, run_facts(st.run_id or "", st.written_at), (),
        (contract.PositionMismatchV1(POSITION.symbol, POSITION.quantity, Decimal("0")),)))


def documents() -> dict[str, object]:
    minimal = status(entry_block=None, fences=(), position=None, trades_today=(),
                     recent_commands=(), run_id=None, result_today_gross_usd=Decimal("0"),
                     realized_loss_today_usd=None, open_reservations_usd=Decimal("0"),
                     daily_room_usd=None, positions=(), code_version=None)
    mismatch = account(
        positions=(AccountPosition("ABCD", Decimal("10"), Decimal("12.34")),
                   AccountPosition("EFGH", Decimal("5"), None)),
        orders=(AccountOrder("ap-0001-s", "ABCD", "SELL", "STOP_LOSS", "ACCEPTED",
                             Decimal("10"), None, Decimal("11.90"), True),
                AccountOrder("manual-1", "EFGH", "BUY", "LIMIT", "ACCEPTED", Decimal("5"),
                             Decimal("19.80"), None, False)),
        matches_records=False,
        # No balance read has succeeded yet: every balance field is null.
        equity_usd=None, buying_power_usd=None, balance_read_at=None, cash_usd=None,
        positions_value_usd=None, unrealized_pl_usd=None, day_pl_usd=None,
        overnight_buying_power_usd=None, maintenance_margin_usd=None, margin_calls=None,
        day_trades_left=None, account_label=None,
        mismatch="foreign-position:EFGH: position not opened by this bot; "
                 "foreign-order:manual-1: open order not in our records")
    command = CommandV1("3f2c9a7e-5b1d-4c8e-9a0f-1e2d3c4b5a69", CommandKind.FLATTEN,
                        T0, "api")
    return {
        "status-v1.example": status(),
        "run-facts-v1": run_facts(),
        "status-response-v1": _response(status(), Decimal("2.000"), False),
        "status-response-v1.minimal": _response(minimal, Decimal("0.250"), False),
        "status-response-v1.stale": _response(status(), Decimal("42.500"), True),
        # A close_and_stop in progress: exit requests sent, one trade not closed yet.
        "status-response-v1.closing": _response(status(stop_progress=contract.StopProgress(
            "5d2a7c9e-1b3f-4a6d-8e0c-7f9b2d4a6c8e", contract.StopMode.CLOSE_AND_STOP,
            contract.StopStep.CLOSING_POSITIONS, T0, 1)), Decimal("2.000"), False),
        # An operator close of one position: its stop is cancelled and the closing order has
        # sold 4 of 10 so far.
        "status-response-v1.close-selling": _closing(contract.CloseStep.SELLING, "4", None),
        # The broker refused the closing order: the stop is placed again, the close waits.
        "status-response-v1.close-refused": _closing(contract.CloseStep.REFUSED, "0", T0),
        # The broker never confirmed that the stop is off: nothing is sold and the close waits.
        "status-response-v1.close-stop-unconfirmed": _closing(
            contract.CloseStep.STOP_UNCONFIRMED, "0", T0),
        # The position was sold by hand in the broker's app: the broker holds none of it, the
        # trade's quantity-mismatch fence is on, and the apps ask whether it was sold by hand.
        "status-response-v1.sold-by-hand": _sold_by_hand(),
        # Stopped with a position left open (mode leave_open): the last status the bot wrote,
        # stale now, still lists the position as of the last broker read.
        "status-response-v1.stopped-left-open": _response(status(
            bot_state=BotState.STOPPED, entry_block=contract.EntryBlock(
                "bot_stopped", "The bot is stopped."),
            recent_commands=(contract.CommandRecord(
                "6e3b8d0f-2c4a-4b7e-9f1d-8a0c3e5b7d9f", CommandKind.STOP_BOT, T0, T0,
                contract.CommandOutcome.DONE, "1 trade(s) left open: nothing closes them; "
                "their broker stops are DAY orders"),),
            stop_progress=contract.StopProgress(
                "6e3b8d0f-2c4a-4b7e-9f1d-8a0c3e5b7d9f", contract.StopMode.LEAVE_OPEN,
                contract.StopStep.STOPPED, T0, 1)), Decimal("3600.000"), True),
        # Cancel entry: one entry working at the broker with nothing filled yet (2026-11-26).
        "status-response-v1.working-entry": _response(status(working_entries=(
            contract.WorkingEntry("KLMN", Decimal("15"), Decimal("9.02"), Decimal("8.78"),
                                  Decimal("3.60"), EntrySend(
                                      "ap-0002-e", T0, T0 + timedelta(milliseconds=2),
                                      contract.SendOutcome.ACKNOWLEDGED,
                                      contract.SendOutcome.ACKNOWLEDGED, 1, None),
                                  None, False),)), Decimal("2.000"), False),
        # A pre-market position: no broker stop acts before 09:30, the bot watches its stop.
        "status-response-v1.watched-stop": _response(status(positions=(
            replace(POSITION, stop=contract.Stop(contract.StopState.WATCHED, Decimal("11.90"),
                                                 None)),)), Decimal("2.000"), False),
        "status-response-v1.unavailable": _response(
            None, None, False, "the bot has not written a status file"),
        # Off by schedule over a weekend: the bot's last status, stale, and no alarm.
        "status-response-v1.off-schedule": replace(_response(status(
            bot_state=BotState.STOPPED, entry_block=contract.EntryBlock(
                "bot_stopped", "The bot is stopped.")), Decimal("187200.000"), True,
            schedule=OFF), served_at=datetime(2026, 11, 21, 15, 0, 2, 123000, tzinfo=UTC)),
        # Stopped by the operator: no scheduled start runs until Start, so no schedule.
        "status-response-v1.operator-stopped": _response(status(
            bot_state=BotState.STOPPED, entry_block=contract.EntryBlock(
                "bot_stopped", "The bot is stopped.")), Decimal("3600.000"), True,
            schedule=None, schedule_cause=OPERATOR_STOPPED),
        # The calendar does not cover the day: no schedule, one cause.
        "status-response-v1.no-schedule": _response(
            status(), Decimal("2.000"), False, schedule=None,
            schedule_cause="OUT_OF_COVERAGE: 2028-01-03 is not covered by any file"),
        "command-accepted-v1": CommandAcceptedV1(command=command, warning=None),
        # Settings > Start: launchd took the start; the operator stop was cleared first.
        "bot-start-v1": BotStartV1(T0, True),
        # An example only: real tokens never leave the phone's Keychain and the Mac's memory.
        "paired-v1": PairedV1(token="example-token-not-a-secret_0123456789-abcdef"),
        "session-v1": SessionV1(
            access_token="example-access-not-a-secret_0123456789-abcdef",
            access_expires_in=900,
            refresh_token="0123456789abcdef0123456789abcdef.example-refresh-not-a-secret_0123",
            refresh_expires_in=2592000),
        "command-accepted-v1.warning": CommandAcceptedV1(
            command=command, warning="the bot does not look alive; the command runs only if "
                                     "the bot reads it before it expires"),
        # Stop bot with open positions: close them first, then stop (backlog V4).
        "command-accepted-v1.stop-close-and-stop": CommandAcceptedV1(
            command=CommandV1("5d2a7c9e-1b3f-4a6d-8e0c-7f9b2d4a6c8e", CommandKind.STOP_BOT,
                              T0, "api", mode=contract.StopMode.CLOSE_AND_STOP), warning=None),
        "command-accepted-v1.flatten-symbol": CommandAcceptedV1(
            command=CommandV1("8b1e4d2c-6a3f-4e9b-8c7d-2f1a0b9c8d7e", CommandKind.FLATTEN,
                              T0, "api", "ABCD"), warning=None),
        # Live trading on for the live key generation 3 the owner saw in GET /broker.
        "command-accepted-v1.live-on": CommandAcceptedV1(
            command=CommandV1("3c9f1a7e-2d4b-4f8a-9e6c-1b5d7a3f9c2e", CommandKind.LIVE_ON,
                              T0, "api", environment="production", generation=3),
            warning=None),
        # Settings > Devices: this iPhone, the Mac, a browser, and a sign-in older than the list.
        "devices-v1": contract.DevicesV1(devices=(
            contract.DeviceV1("3f1c9a7e2b5d4f8a9c0e1d2b3a4f5e6d", "app", "iPhone17,1", "iOS 26.1",
                              "ios 1.0 (42)", T0 - timedelta(days=2), T0, True),
            contract.DeviceV1("9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d", "app", "Mac16,10", "macOS 26.1",
                              "macos 1.0 (42)", T0 - timedelta(days=2),
                              T0 - timedelta(minutes=2), False),
            contract.DeviceV1("0f1e2d3c4b5a69788796a5b4c3d2e1f0", "web", "Safari", "macOS", None,
                              T0 - timedelta(hours=3), T0 - timedelta(minutes=25), False),
            contract.DeviceV1("1a2b3c4d5e6f708192a3b4c5d6e7f809", None, None, None, None, None,
                              None, False))),
        # The addresses of the same rows, shown once after Face ID: an IPv4 and an IPv6 address
        # with places, one the city file does not cover, and the old sign-in without addresses.
        "devices-places-v1": contract.DevicePlacesV1(places=(
            contract.DevicePlaceV1(
                "3f1c9a7e2b5d4f8a9c0e1d2b3a4f5e6d",
                contract.DeviceAddressV1("203.0.113.7", "Brooklyn", "New York", "US"),
                contract.DeviceAddressV1("2001:db8:85a3::8a2e:370:7334", "Jersey City",
                                         "New Jersey", "US")),
            contract.DevicePlaceV1(
                "9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d",
                contract.DeviceAddressV1("198.51.100.23", "Miami", "Florida", "US"),
                contract.DeviceAddressV1("198.51.100.23", "Miami", "Florida", "US")),
            contract.DevicePlaceV1(
                "0f1e2d3c4b5a69788796a5b4c3d2e1f0",
                contract.DeviceAddressV1("192.0.2.44", None, None, None),
                contract.DeviceAddressV1("192.0.2.44", None, None, None)),
            contract.DevicePlaceV1("1a2b3c4d5e6f708192a3b4c5d6e7f809", None, None)),
            attribution="IP Geolocation by DB-IP (db-ip.com)"),
        # The account finished the first-run tour; null while it has not.
        "onboarding-v1": contract.OnboardingV1(tour_seen_at=T0 - timedelta(days=1)),
        "onboarding-v1.not-seen": contract.OnboardingV1(tour_seen_at=None),
        "onboarding-v1.setup": contract.OnboardingV1(
            tour_seen_at=T0 - timedelta(days=1), setup=contract.BotSetupV1(alert_phone=False)),
        "session-v1.step-up-key": SessionV1(
            access_token="example-access-not-a-secret_0123456789-abcdef",
            access_expires_in=900,
            refresh_token="0123456789abcdef0123456789abcdef.example-refresh-not-a-secret_0123",
            refresh_expires_in=2592000, step_up_key=True, step_up_attested=True),
        "session-v1.bound": SessionV1(
            access_token="example-access-not-a-secret_0123456789-abcdef",
            access_expires_in=900,
            refresh_token="0123456789abcdef0123456789abcdef.example-refresh-not-a-secret_0123",
            refresh_expires_in=2592000, step_up_key=True, refresh_bound=True),
        # A recovery of the account started a quarter of an hour ago, from a browser that named
        # itself and from one that did not, and none open.
        "signin-recovery-v1": contract.SigninRecoveryV1(
            True, T0 + timedelta(hours=23, minutes=45),
            contract.RecoveryStartV1("Safari", "macOS")),
        "signin-recovery-v1.unknown-browser": contract.SigninRecoveryV1(
            True, T0 + timedelta(hours=23, minutes=45), contract.RecoveryStartV1(None, None)),
        "signin-recovery-v1.none": contract.SigninRecoveryV1(False, None, None),
        "signin-recovery-cancel-v1": contract.SigninRecoveryCancelV1(
            "q3VbExampleCancelTokenOfThirtyTwoRandomByte"),
        "command-challenge-v1": contract.CommandChallengeV1(
            "q2X9vK3mT7pL1sN8wR4yB6dF0hJ5cE2a-_example-not-a-secret", T0 + timedelta(seconds=60)),
        **_broker(),
        "error-v1.generation-changed": ErrorV1(
            "conflict", "the key changed since you looked: generation 3 was shown, 4 is active"),
        # GET /commands/receipt: the key's first answer, or that it queued nothing.
        "command-receipt-v1": contract.CommandReceiptV1(
            queued=True, accepted=CommandAcceptedV1(command=command, warning=None)),
        "command-receipt-v1.not-queued": contract.CommandReceiptV1(queued=False, accepted=None),
        "pending-commands-v1": PendingCommandsV1(commands=(command,)),
        "pending-commands-v1.empty": PendingCommandsV1(commands=()),
        # The live socket (api/live.py): frames around the routes' own documents.
        "live-hello-v1": contract.LiveHelloV1(
            protocol=1, epoch="5f0c2a9e71d4b836", server_now=T0,
            access_expires_at=T0 + timedelta(minutes=15), beat_seconds=Decimal("5"),
            silent_seconds=Decimal("30"), patches=True),
        "live-request-v1": contract.LiveRequestV1(
            id="r-41", method=contract.LiveMethod.POST, path="/commands/flatten",
            key="press-2026-11-16-1", body=contract.JsonBody({"symbol": "ABCD"})),
        "live-request-v1.read": contract.LiveRequestV1(
            id="r-42", method=contract.LiveMethod.GET, path="/flow?date=2026-11-16", key=None,
            body=None),
        "live-watch-v1": contract.LiveWatchV1(id="w-7", watches=(
            contract.LiveWatchItemV1("status", "/status", None),
            contract.LiveWatchItemV1("flow", "/flow?date=2026-11-16", contract.LiveHaveV1(
                "5f0c2a9e71d4b836", "9" * 64))), patches=True),
        "live-reply-v1": contract.LiveReplyV1(
            id="r-41", status=202, retry_after_seconds=None,
            body=contract.JsonObject(contract.to_jsonable(CommandAcceptedV1(
                command=command, warning=None)))),
        "live-reply-v1.refused": contract.LiveReplyV1(
            id="r-43", status=403, retry_after_seconds=None,
            body=contract.JsonObject(contract.to_jsonable(ErrorV1(
                "forbidden_host", "Host 'evil.example:8766' is not allowed")))),
        "live-doc-v1": contract.LiveDocV1(
            watch="pending", rev=3, status=200, built_at=T0, sha256="a" * 64,
            body=contract.JsonObject(contract.to_jsonable(PendingCommandsV1(
                commands=(command,))))),
        # Changes live-doc-v1's document: another command waits before the one it holds.
        "live-patch-v1": contract.LivePatchV1(
            watch="pending", rev=4, status=200, built_at=T0 + timedelta(seconds=5),
            base="a" * 64, sha256="b" * 64,
            change=contract.JsonObject({"keys": {"commands": {"items": [
                {"add": [contract.to_jsonable(replace(
                    command, command_id="8d1e4b20-6c3f-4a7d-b2e9-5f6a7b8c9d01"))]},
                [0, {"keys": {"source": {"set": "Mac"}}}]]}}})),
        "live-beat-v1": contract.LiveBeatV1(server_now=T0, fresh=(
            contract.LiveFreshV1("status", T0), contract.LiveFreshV1("flow", T0))),
        "error-v1": ErrorV1("forbidden_host", "Host 'evil.example:8766' is not allowed"),
        "days-v1": DaysV1("sandbox", (
            DaySummary(DAY, 2, 1, 1, Decimal("2.50"), True, CleanDay(
                CleanVerdict.UNKNOWN, "the day is not over", (), 41, T0 - timedelta(hours=6),
                T0 + timedelta(minutes=5), None), parts=tuple(contract.DayPart)),
            DaySummary(DAY - timedelta(days=3), 0, 0, 0, Decimal("0"), False, CleanDay(
                CleanVerdict.CLEAN, None, (), 80, T0 - timedelta(days=3, hours=6),
                T0 - timedelta(days=3) + timedelta(hours=1), 9120),
                       parts=(contract.DayPart.EVENTS,)),
            DaySummary(DAY - timedelta(days=4), 1, 0, 1, Decimal("-1.60"), True, CleanDay(
                CleanVerdict.NOT_CLEAN, None, (
                    CleanCause(CleanCauseKind.RECONCILE_MISMATCH,
                               "quantity-mismatch:t-0006: broker holds 3, Detail says 2",
                               (8410, 8411), 1, symbols=("ABCD",),
                               first_at=T0 - timedelta(days=4, hours=2),
                               last_at=T0 - timedelta(days=4, hours=2), impact_seconds=240,
                               occurrences=(CleanOccurrence(
                                   T0 - timedelta(days=4, hours=2),
                                   T0 - timedelta(days=4, hours=2) + timedelta(minutes=4),
                                   "ABCD",
                                   "quantity-mismatch:t-0006: broker holds 3, Detail says 2"),)),
                    CleanCause(CleanCauseKind.SAFETY_EXIT, "exit stream-lost for trade t-0007",
                               (8502,), 1, symbols=("KLMN",),
                               first_at=T0 - timedelta(days=4, hours=1),
                               last_at=T0 - timedelta(days=4, hours=1),
                               occurrences=(CleanOccurrence(
                                   T0 - timedelta(days=4, hours=1), None, "KLMN",
                                   "exit stream-lost for trade t-0007"),))),
                82, T0 - timedelta(days=4, hours=6), T0 - timedelta(days=4) + timedelta(hours=1),
                8890, own_symbols=("SOFI", "UK"))),
            DaySummary(DAY - timedelta(days=5), 0, 0, 0, Decimal("0"), True, CleanDay(
                CleanVerdict.UNKNOWN, "not recorded: no reconcile-checked row that date (the "
                "bot records them since [orders] reconcile_proof_seconds was added)", (), 0,
                None, None, 7001)))),
        "days-v1.empty": DaysV1("sandbox", ()),
        # The calendar's word on each date (2026-11-28): a half day, a market closure, a
        # weekend with captured data only, and a date the calendar does not cover.
        "days-v1.sessions": DaysV1("sandbox", tuple(
            DaySummary(day, 0, 0, 0, Decimal("0"), True, CleanDay(
                CleanVerdict.UNKNOWN, NOT_RECORDED, (), 0, None, None, None),
                       result_net_usd=Decimal("0"), session=session)
            for day, session in ((date(2026, 11, 27), contract.DaySession.HALF),
                                 (date(2026, 11, 26), contract.DaySession.NONE),
                                 (date(2026, 11, 22), contract.DaySession.NONE),
                                 (date(2026, 11, 20), contract.DaySession.REGULAR),
                                 (date(2025, 12, 31), None)))),
        "day-v1": DayV1("sandbox", DAY, (
            DayTrade("t-0001", "WXYZ", Decimal("20"), Decimal("5.10"), Decimal("5.02"), T0,
                     T0 + timedelta(minutes=7), "stop", Decimal("5.02"), Decimal("50"),
                     Decimal("-1.60"), Decimal("1.250"), Decimal("-2.20"), Decimal("0.80"),
                     entry("ap-0002-e", T0), None, (
                         PriceAfterV1(1, T0 + timedelta(minutes=8), Decimal("5.00"),
                                      Decimal("-0.02"), None),
                         PriceAfterV1(5, T0 + timedelta(minutes=12), Decimal("5.06"),
                                      Decimal("0.04"), None),
                         PriceAfterV1(15, T0 + timedelta(minutes=22), None, None,
                                      "no bar recorded for the minute 2026-11-16T15:22:00.000Z"),
                         PriceAfterV1(60, T0 + timedelta(minutes=67), Decimal("5.21"),
                                      Decimal("0.19"), None)),
                     None, Decimal("0.24"), Decimal("0.0960"), None,
                     StrategyId("price-action-v1", "1"),
                     "6c4eec8b0f3a91d2e5b7c6a8d9e0f1a2b3c4d5e6"),
            DayTrade("t-0002", "ABCD", Decimal("10"), Decimal("12.34"), Decimal("12.75"),
                     T0 + timedelta(minutes=20), T0 + timedelta(minutes=48), "strategy_exit",
                     None, Decimal("50"), Decimal("4.10"), None, None, None,
                     EntrySend(None, None, None, None, None, None, None),
                     "journal unreadable: journal row 812 (order-observed ap-0003-e): "
                     "KeyError: 'filled_quantity'", (
                         PriceAfterV1(1, T0 + timedelta(minutes=49), Decimal("12.70"),
                                      Decimal("-0.05"), None),
                         PriceAfterV1(5, T0 + timedelta(minutes=53), None, None,
                                      "the bars end at 2026-11-16T15:49:00.000Z"),
                         PriceAfterV1(15, T0 + timedelta(minutes=63), None, None,
                                      "the bars end at 2026-11-16T15:49:00.000Z"),
                         PriceAfterV1(60, T0 + timedelta(minutes=108), None, None,
                                      "the bars end at 2026-11-16T15:49:00.000Z")),
                     None, None, None,
                     "the bars end at 2026-11-16T15:49:00.000Z, before 2026-11-16T16:48:00.000Z")),
            Decimal("2.50"), ("ABCD", "WXYZ"), max_daily_loss_usd=Decimal("500")),
        # Settings > Configuration: the file as on disk, loads, same as the running processes.
        "config-v1": ConfigV1("config/bot.toml", "9" * 64, False, True, None, (
            ConfigSectionV1("run", (
                ConfigKeyV1("environment", '"sandbox"', "Active environment; must be a table "
                            "under [environments]; read by config.load and the trading gate."),
                ConfigKeyV1("maintain_keep_sessions", "20", "Closed sessions whose capture and "
                            "decision folders `tickr maintain` leaves uncompressed; read by "
                            "maintain."))),
            ConfigSectionV1("environments.sandbox", (
                ConfigKeyV1("app_key_variable", '"WEBULL_SANDBOX_APP_KEY"', "Name of the "
                            "variable holding the app key (never the value)."),
                ConfigKeyV1("route_limits", "{}", "Route-specific limits; empty = every route "
                            "uses requests_per_route_per_minute."))))),
        # An edit that no longer loads: shown with its error, differs from what runs.
        "config-v1.invalid": ConfigV1("config/bot.toml", "a" * 64, True, False,
                                      "[run] maintain_keep_sessions must be at least 1 (today "
                                      "is always kept)", (
            ConfigSectionV1("run", (
                ConfigKeyV1("maintain_keep_sessions", "0", "Closed sessions kept "
                            "uncompressed."),)),)),
        # Settings API (S4): a platform protection limit, a strategy switch, one rule.
        "settings-schema-v1": contract.SettingsSchemaV1((
            contract.SettingSpecV1(
                "platform", "risk.max_daily_loss_usd", Kind.DECIMAL, Unit.USD, "risk.daily_loss",
                "Daily loss ceiling.", "Límite de pérdida diaria.", Applies.AT_ONCE,
                Loosens.RAISE, True, False, Decimal("0"), False, None, Decimal("1")),
            contract.SettingSpecV1(
                "price-action-v3", "indicators.refuse_when_relative_volume_unavailable",
                Kind.BOOL, Unit.SWITCH, "strategy.indicators",
                "Refuse a symbol whose volume history is missing.",
                "Rechazar un símbolo sin historial de volumen.", Applies.WHEN_FLAT,
                Loosens.NEVER, False, False, None, True, None, None)), (
            contract.SettingRuleV1(
                "platform", "daily_room_below_ceiling", "risk.min_daily_room_usd",
                Compare.BELOW, "risk.max_daily_loss_usd",
                "The smallest daily room must be below the daily loss ceiling.",
                "El margen diario mínimo debe ser inferior al límite de pérdida diaria."),)),
        "settings-values-v1": contract.SettingsValuesV1((
            contract.SettingsFileV1("platform", "config/bot.toml", "9" * 64),
            contract.SettingsFileV1("price-action-v3", "strategies/price-action-v3/strategy.toml",
                                    "a" * 64)), (
            contract.SettingValueV1("platform", "risk.max_daily_loss_usd", "50"),
            contract.SettingValueV1("platform", "risk.max_entry_rest_bars", None),
            contract.SettingValueV1("price-action-v3",
                                    "indicators.refuse_when_relative_volume_unavailable",
                                    "true")),
            datetime(2026, 11, 17, 9, 0, tzinfo=UTC)),
        # A loosening raise (next session, Face ID) and a tightening cut (at once).
        "settings-draft-v1": contract.SettingsDraftV1(True, (), (
            contract.SettingChangeV1("platform", "risk.max_daily_loss_usd", "50", "60", True,
                                     Applies.NEXT_SESSION, True, False),
            contract.SettingChangeV1("platform", "risk.max_open_positions", "2", "1", True,
                                     Applies.AT_ONCE, False, False))),
        "settings-draft-v1.refused": contract.SettingsDraftV1(False, (
            contract.SettingRefusalV1("platform", "risk.min_daily_room_usd", Cause.RULE_BROKEN,
                                      "daily_room_below_ceiling: risk.min_daily_room_usd 60 "
                                      "must be < risk.max_daily_loss_usd 50"),
            contract.SettingRefusalV1("platform", "risk.max_open_positions", Cause.WRONG_TYPE,
                                      "expected int as TOML text, got '1.5'")), (
            contract.SettingChangeV1("platform", "risk.min_daily_room_usd", "10", "60", True,
                                     Applies.AT_ONCE, False, False),)),
        # A tightening written at once with a loosening left pending (phone, Face ID), the bot's
        # start writing it the next day, and a rollback to before both.
        "settings-history-v1": contract.SettingsHistoryV1((
            _settings_version_1,
            contract.SettingsVersionV1(
                2, SettingsVersionKind.PROMOTE, T0 + timedelta(days=1), SettingsDevice.BOT, False,
                None, SettingsVersionState.DONE, (_settings_file("b" * 64, "c" * 64),), (
                    contract.SettingsVersionChangeV1(
                        "platform", "risk.max_daily_loss_usd", "50", "60", Applies.NEXT_SESSION,
                        SettingChangeState.WRITTEN, None, None),)),
            contract.SettingsVersionV1(
                3, SettingsVersionKind.ROLLBACK, T0 + timedelta(days=1, hours=1),
                SettingsDevice.LOCAL, False, 0, SettingsVersionState.DONE,
                (_settings_file("c" * 64, "d" * 64),), (
                    contract.SettingsVersionChangeV1(
                        "platform", "risk.max_open_positions", "1", "2", Applies.AT_ONCE,
                        SettingChangeState.WRITTEN, None, None),
                    contract.SettingsVersionChangeV1(
                        "platform", "risk.max_daily_loss_usd", "60", "50", Applies.AT_ONCE,
                        SettingChangeState.WRITTEN, None, None))))),
        "settings-applied-v1": contract.SettingsAppliedV1(
            replace(_settings_version_1, changes=(_settings_version_1.changes[0],
                                                  replace(_settings_version_1.changes[1],
                                                          state=SettingChangeState.PENDING,
                                                          settled_by=None))), True),
        "settings-v1": SettingsV1(
            "sandbox", "price-action-v1", ("price-action-v1-lookback8",),
            RiskSettings(Decimal("50"), Decimal("2500"), Decimal("300"), 1, Decimal("5"),
                         Decimal("10"), max_weekly_loss_usd=Decimal("0"),
                         stop_out_streak_limit=3),
            SessionSettings("America/New_York", 15, 5, False), Decimal("15"), POLL,
            Decimal("30"), Decimal("15"), live_quote_max_age_seconds=Decimal("60"),
            quotes_poll_seconds=Decimal("1"), command_max_age_seconds=Decimal("60"),
            decider=contract.strategy_decider("price-action", "1")),
        # The model decides: its bundle version and when it was trained.
        "settings-v1.model": SettingsV1(
            "sandbox", "price-action-v1", (),
            RiskSettings(Decimal("50"), Decimal("2500"), Decimal("300"), 1, Decimal("5"),
                         Decimal("10"), max_weekly_loss_usd=Decimal("0"),
                         stop_out_streak_limit=3),
            SessionSettings("America/New_York", 15, 5, False), Decimal("15"), POLL,
            Decimal("30"), Decimal("15"), live_quote_max_age_seconds=Decimal("60"),
            quotes_poll_seconds=Decimal("1"), command_max_age_seconds=Decimal("60"),
            decider=contract.DeciderV1(contract.DeciderKind.MODEL, "tickr-model", "7"),
            decider_trained_at=T0 - timedelta(days=2)),
        # 10:00 New York on a Monday: the bot runs, its last broker read was 4 s ago.
        "jobs-v1": JobsV1(
            T0, BotState.RUNNING, False, T0.replace(hour=13, minute=12, second=4),
            ReconcileJobV1(Decimal("10"), T0 - timedelta(seconds=4),
                           T0 + timedelta(seconds=6)),
            BackupJobV1(T0.replace(hour=13, minute=12, second=9), None, None, None),
            _LAUNCHD, SessionTimesV1(
                DAY, datetime(2026, 11, 16, 14, 30, tzinfo=UTC),
                datetime(2026, 11, 16, 20, 45, tzinfo=UTC),
                datetime(2026, 11, 16, 20, 55, tzinfo=UTC),
                datetime(2026, 11, 16, 21, 0, tzinfo=UTC),
                datetime(2026, 11, 16, 9, 0, tzinfo=UTC),
                datetime(2026, 11, 17, 1, 0, tzinfo=UTC),
                datetime(2026, 11, 16, 14, 30, tzinfo=UTC)), None,
            # Last night added Friday 2026-11-13 to the Lab's data.
            NightlyFetchJobV1(datetime(2026, 11, 14, 1, 42, 7, tzinfo=UTC), DAY - timedelta(days=3),
                              1, None),
            # Inside Monday's session the next one to open is Tuesday's.
            next_session=NextSessionV1(DAY + timedelta(days=1),
                                       datetime(2026, 11, 17, 14, 30, tzinfo=UTC),
                                       datetime(2026, 11, 17, 21, 0, tzinfo=UTC),
                                       SessionKind.REGULAR),
            # Inside the bot's day (04:00-20:00 New York): it ends at 20:00.
            day_boundary=contract.DayBoundaryV1(contract.DayBoundaryKind.CLOSES,
                                                datetime(2026, 11, 17, 1, 0, tzinfo=UTC))),
        # A Saturday with the bot stopped: no session, the last backup failed after Friday's.
        "jobs-v1.weekend": JobsV1(
            T0 + timedelta(days=5), BotState.STOPPED, True, None,
            ReconcileJobV1(Decimal("10"), T0 + timedelta(days=4, hours=6), None),
            BackupJobV1(T0 + timedelta(days=4), T0 + timedelta(days=4, hours=7),
                        "OperationalError", None),
            _LAUNCHD, None, "WEEKEND: 2026-11-21 is a weekend",
            # Friday night stopped before the 429 window cleared: the data still ends Thursday.
            NightlyFetchJobV1(T0 + timedelta(days=4, hours=21), None, 0,
                              "stopped at 2026-11-23T12:30:00+00:00, before the next session "
                              "([backtest] nightly_stop_minutes_before_open); current is "
                              "unchanged"),
            next_session=NextSessionV1(DAY + timedelta(days=7),
                                       datetime(2026, 11, 23, 14, 30, tzinfo=UTC),
                                       datetime(2026, 11, 23, 21, 0, tzinfo=UTC),
                                       SessionKind.REGULAR),
            # Monday's pre-market opens the bot's next day at 04:00 New York.
            day_boundary=contract.DayBoundaryV1(contract.DayBoundaryKind.OPENS,
                                                datetime(2026, 11, 23, 9, 0, tzinfo=UTC))),
        # New Year's Eve after the close on a Mac with no calendar file for 2027 yet.
        "jobs-v1.no-next-session": JobsV1(
            datetime(2026, 12, 31, 22, 0, tzinfo=UTC), BotState.STOPPED, False, None,
            ReconcileJobV1(Decimal("10"), None, None),
            BackupJobV1(None, None, None, "no backup recorded yet"),
            _LAUNCHD, SessionTimesV1(
                date(2026, 12, 31), datetime(2026, 12, 31, 14, 30, tzinfo=UTC),
                # A day traded from the pre-market to the post-market.
                datetime(2027, 1, 1, 0, 43, tzinfo=UTC),
                datetime(2027, 1, 1, 0, 49, tzinfo=UTC),
                datetime(2026, 12, 31, 21, 0, tzinfo=UTC),
                datetime(2026, 12, 31, 9, 0, tzinfo=UTC),
                datetime(2027, 1, 1, 1, 0, tzinfo=UTC),
                datetime(2026, 12, 31, 9, 0, tzinfo=UTC)), None,
            NightlyFetchJobV1(None, None, None, "the nightly fetch has not run yet"),
            next_session_cause="OUT_OF_COVERAGE: 2027-01-01 is not covered by any file",
            # 17:00 New York: still in the bot's day, which the 2026 file answers.
            day_boundary=contract.DayBoundaryV1(contract.DayBoundaryKind.CLOSES,
                                                datetime(2027, 1, 1, 1, 0, tzinfo=UTC))),
        # The System card at 10:00 New York on a Monday: link fresh, the morning check passed,
        # the wide model training.
        "system-v1": contract.SystemV1(
            T0, BotState.RUNNING, False,
            contract.BrokerLinkV1(T0 - timedelta(seconds=4), Decimal("30"), Decimal("90"),
                                  contract.LinkState.FRESH, contract.StreamHealth.FRESH, None),
            contract.MorningCheckV1(
                contract.PreflightJobName.PREFLIGHT, T0.replace(hour=8, minute=30),
                T0.replace(hour=8, minute=30, second=41), DAY, contract.PreflightOutcome.READY,
                False, None, (
                    contract.PreflightCheckV1("config", True, None),
                    contract.PreflightCheckV1("calendar", True, None),
                    contract.PreflightCheckV1("credentials", True, None),
                    contract.PreflightCheckV1("token", True, None))), None,
            contract.TrainingV1("wide model", contract.TrainingState.RUNNING, 130, 209,
                                T0 - timedelta(hours=9), T0 - timedelta(minutes=2), None), None,
            None, "no machine services on this host",
            model=contract.ModelV1(False, None, contract.ModelState.OFF, None)),
        # Before the open with problems: no broker read in 2 minutes, the token needed
        # confirmation, no training job.
        "system-v1.attention": contract.SystemV1(
            T0, BotState.RUNNING, False,
            contract.BrokerLinkV1(T0 - timedelta(seconds=134), Decimal("30"), Decimal("90"),
                                  contract.LinkState.STALE, contract.StreamHealth.LOST, None),
            contract.MorningCheckV1(
                contract.PreflightJobName.BOT_START, T0.replace(hour=9),
                T0.replace(hour=9, minute=5),
                DAY, contract.PreflightOutcome.FAILED, True, "token-unusable", (
                    contract.PreflightCheckV1("config", True, None),
                    contract.PreflightCheckV1("token", False, "token-unusable"))), None,
            None, "no training job is reporting",
            None, "no machine services on this host",
            model=contract.ModelV1(False, "l1-2026-12-01a", contract.ModelState.OFF, None)),
        # A server before any preflight record or status file.
        "system-v1.server": contract.SystemV1(
            T0, None, False,
            contract.BrokerLinkV1(None, Decimal("30"), Decimal("90"), contract.LinkState.UNKNOWN,
                                  None, "the bot has not written a status file"),
            None, "no preflight recorded yet", None, "no training job is reporting",
            None, "no machine services on this host",
            # [model] enabled is refused by config load today; were it on, the API would not
            # know the bot's load: null with its cause.
            model=contract.ModelV1(True, None, None, contract.MODEL_LOAD_NOT_RECORDED)),
        # Settings > Environment: Sandbox loaded; Production off with a record for an old digest.
        "readiness-v1": _readiness(),
        # The notification settings: disk-low kept off Telegram; push not set up.
        "alerts-v1": contract.AlertsV1((
            contract.AlertChannelV1(contract.AlertChannel.TELEGRAM, True, None),
            contract.AlertChannelV1(contract.AlertChannel.PUSH, False,
                                    contract.AlertChannelCause.NOT_CONFIGURED)),
            alerts_api._kinds(Routing(frozenset({(AlertKind.DISK_LOW,
                                                  contract.AlertChannel.TELEGRAM)}))), None),
        "alerts-v1.unreadable": contract.AlertsV1((
            contract.AlertChannelV1(contract.AlertChannel.TELEGRAM, False,
                                    contract.AlertChannelCause.NO_PREFLIGHT),
            contract.AlertChannelV1(contract.AlertChannel.PUSH, False,
                                    contract.AlertChannelCause.NO_PREFLIGHT)),
            alerts_api._kinds(Routing(frozenset())),
            "routing-file-unreadable: Expecting value: line 1 column 1 (char 0)"),
        # GET /live-activity: the card last pushed, one position under a confirmed broker stop.
        "live-activity-v1": contract.LiveActivityV1(True, contract.LiveActivityContentV1(
            contract.LiveActivityState.OPEN, 4439, (contract.LiveActivityPositionV1(
                "SMMT", Decimal("12.34"), Decimal("11.90"), None, -50, True),),
            1764604800, None, None, 1764604801, None, 1764604802, 1764604817),
            {"development": "dHN0LXNyY2gtY2hubA=="}),
        # The silent bot's card at 07:10 New York: a pre-market position under the stop the bot
        # watches, so nothing protects it while the bot is silent.
        "live-activity-v1.silent-watched": contract.LiveActivityV1(
            True, contract.LiveActivityContentV1(
                contract.LiveActivityState.ALARM, -1250, (contract.LiveActivityPositionV1(
                    "POAS", Decimal("2.58"), Decimal("2.40"), None, -1200, False, True),),
                None, "bot_silent", None, 1764590400, contract.SilentStops.NONE)),
        # GET /live-activity while no card is live (flat, or none started yet).
        "live-activity-v1.none": contract.LiveActivityV1(False, None),
        # GET /app-support: iOS builds below 12 and Mac builds below 7 must update.
        "app-support-v1": contract.AppSupportV1(min_build_ios=12, min_build_macos=7),
        # POST /push-token: the iPhone's TestFlight build registered; DELETE: nothing left.
        "push-token-v1": contract.PushTokenV1(True, contract.PushTokenKind.ALERT, "production",
                                              "bot.tickr.ios", contract.PushPlatform.IOS, T0),
        # A Live Activity push-to-start token, stored for the planned Live Activity sender.
        "push-token-v1.activity-start": contract.PushTokenV1(
            True, contract.PushTokenKind.ACTIVITY_START, "development", "bot.tickr.ios",
            contract.PushPlatform.IOS, T0),
        "push-token-v1.removed": contract.PushTokenV1(False, contract.PushTokenKind.ALERT, None,
                                                      None, None, None),
        # The Overview's journal card: the latest rows, oldest first; "line #731".
        "journal-v1": JournalV1(731, (
            JournalRowV1(728, T0 - timedelta(seconds=9), "order-intent", "ABCD"),
            JournalRowV1(729, T0 - timedelta(seconds=8), "trade-opened", "ABCD"),
            JournalRowV1(730, T0 - timedelta(seconds=4), "reconcile-checked", None),
            JournalRowV1(731, T0, "stop-from-fill", "ABCD")), None),
        "journal-v1.empty": JournalV1(None, (), "the bot has not created its database yet"),
        # The apps' journal of the day: a trade from entry to its stop's fill, then the
        # operator's entry stop, and a command refused while the bot stops (its cause in codes).
        "day-events-v1": DayEventsV1(T0.date(), (
            DayEventV1(700, T0 - timedelta(hours=1), DayEventKind.BOT_STARTED, None, None, None,
                       None, None, "price-action@1", None),
            DayEventV1(729, T0 - timedelta(seconds=9), DayEventKind.ENTRY_SENT, "ABCD", None,
                       Decimal(100), Decimal("4.12"), Decimal("3.95"), None, None),
            DayEventV1(733, T0 - timedelta(seconds=8), DayEventKind.FILLED, "ABCD", "entry",
                       Decimal(100), Decimal("4.11"), None, None, None),
            DayEventV1(736, T0 - timedelta(seconds=6), DayEventKind.STOP_PLACED, "ABCD", None,
                       Decimal(100), None, Decimal("3.95"), None, None),
            DayEventV1(741, T0 - timedelta(seconds=4), DayEventKind.STOP_MOVED, "ABCD", None,
                       None, None, Decimal("4.02"), None, None),
            DayEventV1(745, T0 - timedelta(seconds=2), DayEventKind.FILLED, "ABCD", "stop",
                       Decimal(100), Decimal("4.01"), None, None, None),
            DayEventV1(746, T0 - timedelta(seconds=2), DayEventKind.TRADE_CLOSED, "ABCD", None,
                       None, None, None, None, "stopped-out"),
            DayEventV1(750, T0, DayEventKind.FENCE_SET, None, None, None, None, None,
                       "entry-stop", "operator"),
            DayEventV1(752, T0, DayEventKind.COMMAND_REFUSED, None, None, None, None, None,
                       "flatten", "read after stop-bot cmd-7: the bot is stopping")), None),
        "day-events-v1.empty": DayEventsV1(
            T0.date(), (), "the bot has not created its database yet"),
        **simulation_samples.documents(),
        # Saturday: the last 20 sessions replayed for the active version, then compared with
        # the price-action-v2 candidate over the same window; both SIMULATED.
        "lab-replay-v1": LabReplayV1(
            LabReplayState.DONE, "3f0c9a1e5b7d4c2a8e6f1b0d9c7a5e3f", "price-action-v1", "1", 20,
            T0 + timedelta(days=5), T0 + timedelta(days=5, minutes=9, seconds=2), None,
            LAB_SUMMARY, folder="price-action-v1",
            compare=LabReplayLegV1("price-action-v2", "price-action-v2", "2",
                                   LabReplayState.DONE, None, LabReplaySummaryV1(
                                       DAY - timedelta(days=25), DAY - timedelta(days=2), 20, 1,
                                       143, 29, Decimal("48.28"), Decimal("0.27"),
                                       Decimal("7.83"), Decimal("1.66"), Decimal("-0.12"),
                                       Decimal("0.64"), Decimal("95"), Decimal("3.10"), 19,
                                       Decimal("488.00"), Decimal("142.50"))),
            versions=LAB_VERSIONS, days=LAB_DAYS),
        "lab-replay-v1.idle": LabReplayV1(LabReplayState.IDLE, None, None, None, 20, None,
                                          None, None, None, versions=LAB_VERSIONS, days=LAB_DAYS),
        # One day replayed: the first version runs, the second waits for it.
        "lab-replay-v1.running": LabReplayV1(
            LabReplayState.RUNNING, "3f0c9a1e5b7d4c2a8e6f1b0d9c7a5e3f", "price-action-v1",
            "1", 1, T0 + timedelta(days=5), None, None, None, folder="price-action-v1",
            day=DAY - timedelta(days=3),
            compare=LabReplayLegV1("volume-shock-v1", "volume-shock-v1", "1",
                                   LabReplayState.RUNNING, None, None),
            versions=LAB_VERSIONS, days=LAB_DAYS),
        "lab-replay-v1.failed": LabReplayV1(
            LabReplayState.FAILED, "3f0c9a1e5b7d4c2a8e6f1b0d9c7a5e3f", "price-action-v1", "1",
            20, T0 + timedelta(days=5), T0 + timedelta(days=5, seconds=2),
            "backtest refused: backtest/minutes is missing: run fetch first", None,
            folder="price-action-v1",
            versions=LAB_VERSIONS, days=LAB_DAYS),
        # Trades "Another strategy…": price-action-v2 on ABCD's day, SIMULATED.
        "trade-whatif-v1": TradeWhatIfV1(
            DAY - timedelta(days=3), "ABCD", "price-action-v2", "price-action-v2", "2",
            TradeWhatIfSignalsV1(2, 1, 0, 0), (
                TradeWhatIfTradeV1(T0 - timedelta(days=3, minutes=18),
                                   T0 - timedelta(days=3, minutes=16), Decimal("12.3400"),
                                   Decimal("11.9000"), T0 - timedelta(days=3, minutes=-41),
                                   Decimal("12.9100"), ExitReason.STRATEGY_EXIT,
                                   Decimal("1.2955"), Decimal("10"), Decimal("5.7000")),
                TradeWhatIfTradeV1(T0 - timedelta(days=3, minutes=-72),
                                   T0 - timedelta(days=3, minutes=-74), Decimal("13.0200"),
                                   Decimal("12.7000"), T0 - timedelta(days=3, minutes=-80),
                                   Decimal("12.6900"), ExitReason.STOP, Decimal("-1.0313"),
                                   None, None)),
            Decimal("0.2642"), None, None),
        "trade-whatif-v1.failed": TradeWhatIfV1(
            DAY - timedelta(days=3), "ABCD", "volume-shock-v1", "volume-shock-v1", "1", None,
            (), None, None, "no cached prior sessions for ABCD on 2026-11-13"),
        "day-v1.empty": DayV1("sandbox", DAY - timedelta(days=3), (), Decimal("0"), ()),
        "bars-v1": BarsV1("sandbox", "ABCD", DAY, tuple(
            BarV1(T0 + timedelta(minutes=i), Decimal(o), Decimal(h), Decimal(lo), Decimal(c),
                  Decimal(v))
            for i, (o, h, lo, c, v) in enumerate((
                ("12.30", "12.38", "12.28", "12.36", "18450"),
                ("12.36", "12.41", "12.33", "12.34", "9120"),
                ("12.34", "12.52", "12.34", "12.50", "40211"))))),
        # 5m candles around the regular open of 2026-11-16 (09:20 and 09:25 New York are
        # pre-market, 09:30 is the first regular candle).
        "chart-v1": ChartV1("ABCD", ChartInterval.M5, ChartRange.D1, "massive",
                            datetime(2026, 11, 16, 14, 41, 2, 250000, tzinfo=UTC), None, tuple(
            ChartBarV1(datetime(2026, 11, 16, 14, 20, tzinfo=UTC) + timedelta(minutes=5 * i),
                       Decimal(o), Decimal(h), Decimal(lo), Decimal(c), Decimal(v), i < 2,
                       ChartSession.PRE if i < 2 else ChartSession.REGULAR)
            for i, (o, h, lo, c, v) in enumerate((
                ("12.10", "12.18", "12.05", "12.16", "3120"),
                ("12.16", "12.31", "12.15", "12.30", "5410"),
                ("12.30", "12.52", "12.28", "12.47", "182300"))))),
        # ABCD at 09:31:40 New York: 09:29 (pre-market) and 09:30 closed (09:29 from the
        # stream's own bar, 09:30 still folded from trades), 09:31 in progress.
        "chart-live-response-v1": ChartLiveResponseV1(
            datetime(2026, 11, 16, 14, 31, 40, tzinfo=UTC), "ABCD",
            datetime(2026, 11, 16, 14, 31, 39, 600000, tzinfo=UTC), (
                ChartBarV1(datetime(2026, 11, 16, 14, 29, tzinfo=UTC), Decimal("12.40"),
                           Decimal("12.44"), Decimal("12.38"), Decimal("12.43"),
                           Decimal("8120"), True, ChartSession.PRE),
                ChartBarV1(datetime(2026, 11, 16, 14, 30, tzinfo=UTC), Decimal("12.43"),
                           Decimal("12.58"), Decimal("12.41"), Decimal("12.55"),
                           Decimal("61200"), False, ChartSession.REGULAR)),
            ChartBarV1(datetime(2026, 11, 16, 14, 31, tzinfo=UTC), Decimal("12.55"),
                       Decimal("12.61"), Decimal("12.52"), Decimal("12.60"), Decimal("20450"),
                       False, ChartSession.REGULAR),
            datetime(2026, 11, 16, 14, 32, tzinfo=UTC)),
        "chart-v1.empty": ChartV1("ABCD", ChartInterval.D1, ChartRange.Y1, "massive",
                                  datetime(2026, 11, 16, 14, 41, 2, 250000, tzinfo=UTC),
                                  "no 1d bars from massive for ABCD in range 1y", ()),
        "account-v1": account(),
        # ABCD quoted 1 s after T0; EFGH's quote is from a quiet minute, still its market while
        # the stream delivers (last receipt: ABCD's).
        "quotes-response-v1": QuotesResponseV1(T0 + timedelta(seconds=2), QuotesV1(
            T0 + timedelta(milliseconds=1700), (
                LiveQuote("ABCD", Decimal("12.50"), Decimal("12.52"), T0 + timedelta(seconds=1),
                          T0 + timedelta(milliseconds=1200)),
                LiveQuote("EFGH", Decimal("3.4100"), Decimal("3.4300"),
                          T0 - timedelta(minutes=2), T0 - timedelta(minutes=2) +
                          timedelta(milliseconds=300))),
            stream_received_at=T0 + timedelta(milliseconds=1200),
            stream_connected_at=T0 - timedelta(minutes=10))),
        "account-v1.mismatch": mismatch,
        # Two of the key's five accounts shown; the margin one is traded and chosen.
        "broker-accounts-v1": contract.BrokerAccountsV1(
            T0 + timedelta(seconds=3), T0, (
                contract.BrokerAccount("a" * 64, "Individual Margin", "4821", True, True, True),
                contract.BrokerAccount("b" * 64, "Individual Cash", "7310", False, False,
                                       False)),
            False, contract.AccountSwitchBlock.TRADES_OPEN,
            "the bot has 1 open trade(s) and 2 live order(s): choose another "
            "account once it is flat"),
        # A reset paper account: the chosen one is gone; nothing blocks choosing another.
        "broker-accounts-v1.chosen-missing": contract.BrokerAccountsV1(
            T0 + timedelta(seconds=3), T0, (
                contract.BrokerAccount("c" * 64, "Individual Margin", "5502", True, False,
                                       False),),
            True, None, None),
        "account-response-v1": AccountResponseV1(T0 + timedelta(seconds=4), account(),
                                                 Decimal("4.000"), False),
        "account-response-v1.stale": AccountResponseV1(T0 + timedelta(seconds=40), mismatch,
                                                       Decimal("40.000"), True),
        "explain-v1": ExplainV1(
            "sandbox", DAY, "ABCD", T0 + timedelta(minutes=1, seconds=2), T0.replace(
                microsecond=0), "price_action_v1", "1", Verdict.WATCH, "breakout",
            Admission.NOT_APPLICABLE, None, "spread_ratio", (
                CheckV1("bars_consistent", None, "is", None, True, "own symbol, increasing "
                        "start"),
                CheckV1("relative_volume", Decimal("2.4"), ">=", Decimal("1.5"), True, ""),
                CheckV1("spread_ratio", Decimal("0.0031"), "<=", Decimal("0.002"), False,
                        ""))),
        "observers-v1": ObserversV1(DAY, (
            ObserverV1("price-action-v1", "2", (
                ObserverDecisionV1(T0.replace(microsecond=0), "ABCD", Verdict.WATCH,
                                   ("ask_above_trigger",)),
                ObserverDecisionV1(T0.replace(microsecond=0) + timedelta(minutes=1), "ABCD",
                                   Verdict.ENTER, ()),
                ObserverDecisionV1(T0.replace(microsecond=0) + timedelta(minutes=4), "ABCD",
                                   Verdict.ENTER, ())), Decimal("-12.4000"), None, (
                ObserverTradeV1("ABCD", T0.replace(microsecond=0) + timedelta(minutes=1),
                                T0.replace(microsecond=0) + timedelta(minutes=2),
                                Decimal("10.0700"), T0.replace(microsecond=0) +
                                timedelta(minutes=9), Decimal("9.9460"), Decimal(100),
                                ExitReason.STOP, Decimal("-12.4000"), Decimal("-1.0333"), None),
                ObserverTradeV1("ABCD", T0.replace(microsecond=0) + timedelta(minutes=4), None,
                                None, None, None, None, None, None, None,
                                "skipped_overlap: an earlier simulated trade of ABCD was still "
                                "open")), None, False,
                watching_since=T0.replace(microsecond=0) - timedelta(seconds=58),
                settings_differences=(SettingDifferenceV1(
                    "indicators.minimum_relative_volume", "1.5", "2.0"),)),
            ObserverV1("price-action-v2", "1", (), None, "no decisions recorded that day", None,
                       "no decisions recorded that day", False),
            ObserverV1("price-action-v2", "2", (
                ObserverDecisionV1(T0.replace(microsecond=0) + timedelta(minutes=2), "WXYZ",
                                   Verdict.ENTER, ()),), None,
                "no captured bars for 2026-11-16", None, "no captured bars for 2026-11-16",
                False, watching_since=T0.replace(microsecond=0) + timedelta(minutes=2, seconds=1),
                settings_differences=()))),
        "observers-v1.empty": ObserversV1(DAY - timedelta(days=3), ()),
        "decisions-v1": DecisionsV1("ABCD", DAY, (
            DecisionV1(T0.replace(microsecond=0), Verdict.WATCH,
                       StrategyId("price-action-v1", "1"), False, (
                           CheckV1("ask_above_trigger", Decimal("12.33"), ">",
                                   Decimal("12.35"), False, "", True),), None, None,
                       Admission.NOT_APPLICABLE, None, None),
            DecisionV1(T0.replace(microsecond=0) + timedelta(minutes=1), Verdict.ENTER,
                       StrategyId("price-action-v1", "2"), True, (
                           CheckV1("ask_above_trigger", Decimal("12.37"), ">",
                                   Decimal("12.35"), True, "", True),),
                       Decimal("12.40"), Decimal("12.10"), Admission.NOT_EVALUATED, None,
                       None),
            DecisionV1(T0.replace(microsecond=0) + timedelta(minutes=2), Verdict.ENTER,
                       StrategyId("price-action-v1", "1"), False, (
                           CheckV1("ask_above_trigger", Decimal("12.41"), ">",
                                   Decimal("12.35"), True, "", True),),
                       Decimal("12.45"), Decimal("12.15"), Admission.REFUSED,
                       LIMIT_CAUSE, contract.refusal_of(LIMIT_CAUSE)))),
        "skipped-v1": SkippedV1(DAY, (
            SkippedSignalV1(T0.replace(microsecond=0) + timedelta(minutes=2), "ABCD",
                            StrategyId("price-action-v1", "1"), Admission.REFUSED,
                            LIMIT_CAUSE, contract.refusal_of(LIMIT_CAUSE), Decimal("12.45"),
                            Decimal("12.15"), (
                                CheckV1("relative_volume", Decimal("2.4"), ">=",
                                        Decimal("1.5"), True, ""),
                                CheckV1("ask_above_trigger", Decimal("12.41"), ">",
                                        Decimal("12.35"), True, "", True)),
                            _after(T0 + timedelta(minutes=2), "12.38", "12.44", "12.52", "12.20"),
                            None, WhatIfV1(Decimal("-6.20"), Decimal("-1.0000"),
                                           ExitReason.STOP, None)),
            SkippedSignalV1(T0.replace(microsecond=0) + timedelta(minutes=35), "ZNTH",
                            StrategyId("price-action-v1", "1"), Admission.REFUSED,
                            COOLDOWN_CAUSE, contract.refusal_of(COOLDOWN_CAUSE),
                            Decimal("0.9876"), Decimal("0.9512"), (
                                CheckV1("ask_above_trigger", Decimal("0.9881"), ">",
                                        Decimal("0.9850"), True, "", True),),
                            _after(T0 + timedelta(minutes=35), "0.9870", "0.9910", "1.0040",
                                   "0.9950"),
                            None, WhatIfV1(Decimal("17.05"), Decimal("0.4620"),
                                           ExitReason.FLATTEN, None)),
            SkippedSignalV1(T0.replace(microsecond=0) + timedelta(minutes=47), "WXYZ",
                            StrategyId("price-action-v1", "1"), Admission.NOT_EVALUATED, None,
                            None, None, None, (
                                CheckV1("ask_above_trigger", Decimal("5.31"), ">",
                                        Decimal("5.25"), True, "", True),),
                            (), "no captured bars for 2026-11-16",
                            WhatIfV1(None, None, None, "no captured bars for 2026-11-16")))),
        "skipped-v1.empty": SkippedV1(DAY - timedelta(days=3), ()),
        "flow-v1": FlowV1("sandbox", DAY, (
            FlowChipV1("ABCD", (ScreenerKind.GAINERS, ScreenerKind.TOP_ACTIVES),
                       Decimal("12.40"), None, None, (
                           SymbolSourceV1(ScreenerKind.GAINERS, 3),
                           SymbolSourceV1(ScreenerKind.TOP_ACTIVES, 11)), Decimal("4.12")),
            FlowChipV1("SPY", (ScreenerKind.TOP_ACTIVES,), Decimal("0.31"), None,
                       "SECURITY_TYPE_NOT_ALLOWED: ETF",
                       (SymbolSourceV1(ScreenerKind.TOP_ACTIVES, 1),)),
            FlowChipV1("WXYZ", (ScreenerKind.GAINERS,), None, "the captured row has no "
                       "pre_close", None, (SymbolSourceV1(ScreenerKind.GAINERS, 7),)),
            FlowChipV1("EFGH", (ScreenerKind.LOSERS,), Decimal("-8.05"), None, None,
                       (SymbolSourceV1(ScreenerKind.LOSERS, 2),), Decimal("0.8125"))), (
            FlowStageV1(FlowStage.SCREENERS, 4, ("ABCD", "EFGH", "SPY", "WXYZ")),
            FlowStageV1(FlowStage.UNIVERSE, 3, ("ABCD", "EFGH", "WXYZ")),
            FlowStageV1(FlowStage.STRATEGY, 3, ("ABCD", "EFGH", "WXYZ")),
            FlowStageV1(FlowStage.RISK, 3, ("ABCD", "EFGH", "WXYZ")),
            FlowStageV1(FlowStage.ORDER, 3, ("ABCD", "EFGH", "WXYZ")),
            FlowStageV1(FlowStage.STOP, 1, ("WXYZ",))), (
            FlowStopV1("t-0001", "WXYZ", FlowStopState.VERIFIED),
            FlowStopV1("t-0002", "EFGH", FlowStopState.NEVER_VERIFIED),
            FlowStopV1("t-0003", "ABCD", FlowStopState.PENDING)),
            FlowReconcileV1(Agreement.MATCH, None, T0, None, (
                Fence("foreign-position:EFGH", T0, "position not opened by this bot",
                      "foreign_position"),),
                None)),
        # A pre-market trade closed before 09:30: its stop was the one the bot watched.
        "flow-v1.watched": FlowV1("sandbox", DAY, (), (
            FlowStageV1(FlowStage.SCREENERS, 0, ()), FlowStageV1(FlowStage.UNIVERSE, 0, ()),
            FlowStageV1(FlowStage.STRATEGY, 1, ("POAS",)),
            FlowStageV1(FlowStage.RISK, 1, ("POAS",)),
            FlowStageV1(FlowStage.ORDER, 1, ("POAS",)),
            FlowStageV1(FlowStage.STOP, 1, ("POAS",))), (
            FlowStopV1("t-0004", "POAS", FlowStopState.WATCHED,
                       T0 - timedelta(hours=1, minutes=5), None, T0 - timedelta(hours=1)),),
            FlowReconcileV1(Agreement.MATCH, None, T0, None, (), None)),
        # WFF bought twice (the order and stop stages count trades), one stop refused.
        "flow-v1.refused": FlowV1("sandbox", DAY, (), (
            FlowStageV1(FlowStage.SCREENERS, 0, ()), FlowStageV1(FlowStage.UNIVERSE, 0, ()),
            FlowStageV1(FlowStage.STRATEGY, 2, ("SOFI", "WFF")),
            FlowStageV1(FlowStage.RISK, 2, ("SOFI", "WFF")),
            FlowStageV1(FlowStage.ORDER, 3, ("SOFI", "WFF")),
            FlowStageV1(FlowStage.STOP, 2, ("WFF",))), (
            FlowStopV1("t-0005", "WFF", FlowStopState.VERIFIED, T0 - timedelta(hours=2),
                       T0 - timedelta(hours=2) + timedelta(seconds=3),
                       T0 - timedelta(hours=1, minutes=30)),
            FlowStopV1("t-0006", "SOFI", FlowStopState.REFUSED, T0 - timedelta(hours=1), None,
                       T0 - timedelta(minutes=59)),
            FlowStopV1("t-0007", "WFF", FlowStopState.VERIFIED, T0 - timedelta(minutes=30),
                       T0 - timedelta(minutes=30) + timedelta(seconds=2))),
            FlowReconcileV1(Agreement.MATCH, None, T0, None, (), None)),
        "flow-v1.empty": FlowV1("sandbox", DAY - timedelta(days=3), (), tuple(
            FlowStageV1(stage, 0, ()) for stage in FlowStage), (), FlowReconcileV1(
            None, "only the latest reconciliation is kept; it is not recorded per day", None,
            None, None, "only the latest status is kept; it is not recorded per day")),
        "watching-v1": WatchingV1(DAY, 3, (
            WatchingRowV1("ABCD", T0.replace(microsecond=0), StrategyId("price-action-v1", "1"),
                          Verdict.WATCH, CheckV1("ask_above_trigger", Decimal("12.33"), ">",
                                                 Decimal("12.35"), False, "", True),
                          Decimal("0.9200"), None, None,
                          "not recorded: decision records hold no quote time",
                          trigger=Decimal("12.35"), invalidation=Decimal("12.10")),
            WatchingRowV1("WXYZ", T0.replace(microsecond=0), StrategyId("price-action-v1", "1"),
                          Verdict.IGNORE, CheckV1("spread_ratio", Decimal("0.0031"), "<=",
                                                  Decimal("0.002"), False, ""),
                          Decimal("0.6451"), None, None,
                          "not recorded: decision records hold no quote time"),
            WatchingRowV1("EFGH", T0.replace(microsecond=0), StrategyId("price-action-v1", "1"),
                          Verdict.IGNORE, CheckV1("quote_valid", None, "is", None, False,
                                                  "own symbol, 0 < bid <= ask"),
                          None, "quote_valid: a yes/no check has no measured value", None,
                          "not recorded: decision records hold no quote time")),
            LatestSizeV1("QRST", T0.replace(microsecond=0) - timedelta(minutes=3),
                         StrategyId("price-action-v1", "1"), Verdict.ENTER, Decimal("200"),
                         None, contract.BINDING_NOT_RECORDED)),
        # Late in a losing day: the latest sized decision was cut to the daily room.
        "watching-v1.daily-room": WatchingV1(DAY, 0, (), LatestSizeV1(
            "QRST", T0.replace(microsecond=0), StrategyId("price-action-v1", "1"),
            Verdict.WATCH, Decimal("37"), SizeBinding.DAILY_ROOM, None)),
        # A strategy that records its sizing inputs: the notional cap set the size (2500 / 0.71).
        "watching-v1.notional-cap": WatchingV1(DAY, 0, (), LatestSizeV1(
            "IQ", T0.replace(microsecond=0), StrategyId("price-action-v3", "2"), Verdict.ENTER,
            Decimal("3521"), SizeBinding.NOTIONAL_CAP, None, price=Decimal("0.71"), limits=(
                SizeLimitV1(SizeBinding.PLANNED_LOSS, Decimal("50"), Decimal("0.012"),
                            Decimal("4166")),
                SizeLimitV1(SizeBinding.NOTIONAL_CAP, Decimal("2500"), Decimal("0.71"),
                            Decimal("3521")),
                SizeLimitV1(SizeBinding.DAILY_ROOM, Decimal("292"), Decimal("0.012"),
                            Decimal("24333"))))),
        "watching-v1.empty": WatchingV1(DAY - timedelta(days=3), 0, (), None),
        "symbols-v1": SymbolsV1(DAY, T0.replace(microsecond=0), None, tuple(
            SymbolStageCountV1(stage, count) for stage, count in zip(
                SymbolStage, (412, 268, 141, 96, 37, 6, 4, 4), strict=True)), (
            SymbolRowV1("ABCD", (SymbolSourceV1(ScreenerKind.GAINERS, 3),
                                 SymbolSourceV1(ScreenerKind.TOP_ACTIVES, 11)),
                        Decimal("18.20"), T0.replace(microsecond=0) - timedelta(minutes=78),
                        SymbolStage.STOP, SymbolStage.STOP, SymbolState.PASSED, None, None,
                        None, Verdict.ENTER, "breakout", T0.replace(microsecond=0),
                        Decimal("4.12"), tuple(
                            SymbolReachV1(stage, None if stage in (SymbolStage.ORDER,
                                                                   SymbolStage.STOP)
                                          else T0.replace(microsecond=0)
                                          - timedelta(minutes=78 - 10 * index))
                            for index, stage in enumerate(SymbolStage)),
                        T0.replace(microsecond=0) - timedelta(minutes=8),
                        "price-action-v3@3.0.0",
                        (CheckV1("close_above_vwap", Decimal("4.12"), ">", Decimal("3.98"),
                                 True, ""),
                         CheckV1("relative_volume", Decimal("2.4"), ">=", Decimal("2.0"),
                                 True, ""))),
            SymbolRowV1("QRST", (SymbolSourceV1(ScreenerKind.GAINERS, 9),), Decimal("6.10"),
                        T0.replace(microsecond=0) - timedelta(minutes=40),
                        SymbolStage.STRATEGY, SymbolStage.STRATEGY, SymbolState.DROPPED,
                        "IGNORE", CheckV1("close_above_vwap", Decimal("5.12"), ">",
                                          Decimal("5.2"), False, ""),
                        None, Verdict.IGNORE, None, T0.replace(microsecond=0),
                        Decimal("5.12"), tuple(
                            SymbolReachV1(stage, T0.replace(microsecond=0)
                                          - timedelta(minutes=40 - 5 * index))
                            for index, stage in enumerate(list(SymbolStage)[:5])),
                        T0.replace(microsecond=0), "price-action-v3@3.0.0",
                        (CheckV1("close_above_vwap", Decimal("5.12"), ">", Decimal("5.2"),
                                 False, ""),)),
            SymbolRowV1("WXYZ", (SymbolSourceV1(ScreenerKind.TOP_ACTIVES, 4),), None,
                        T0.replace(microsecond=0) - timedelta(minutes=12),
                        SymbolStage.QUOTE, SymbolStage.QUOTE, SymbolState.DROPPED,
                        "STRATEGY_LIQUIDITY", CheckV1("spread_ratio", Decimal("0.0031"),
                                                      "<=", Decimal("0.002"), False, ""),
                        None, None, None, T0.replace(microsecond=0)),
            SymbolRowV1("SPY", (SymbolSourceV1(ScreenerKind.TOP_ACTIVES, 1),),
                        Decimal("0.31"), T0.replace(microsecond=0) - timedelta(minutes=78),
                        SymbolStage.UNIVERSE, SymbolStage.UNIVERSE, SymbolState.DROPPED,
                        "SECURITY_TYPE_NOT_ALLOWED", None, "ETF (needs COMMON_STOCK)",
                        None, None, T0.replace(microsecond=0)),
            SymbolRowV1("SLOW", (SymbolSourceV1(ScreenerKind.LOSERS, 30),), Decimal("-4.00"),
                        T0.replace(microsecond=0) - timedelta(minutes=2), SymbolStage.BARS,
                        SymbolStage.BARS, SymbolState.NOT_REACHED, "DELAYED_DATA", None,
                        None, None, None, T0.replace(microsecond=0)))),
        "symbols-v1.empty": SymbolsV1(DAY - timedelta(days=3), None,
                                      "no discovery pass recorded for this day", tuple(
                                          SymbolStageCountV1(stage, 0)
                                          for stage in SymbolStage), ()),
        "movers-v1": MoversV1(DAY, FastMoverRulesV1(10, Decimal("5.0"), Decimal("2.0"),
                                                    Decimal("5.0"), Decimal("250000")), None, (
            FastMoverV1("KLMN", T0.replace(microsecond=0) - timedelta(minutes=1),
                        Decimal("20.50"), Decimal("820000"), Decimal("13.3"), Decimal("4.8"),
                        Decimal("9.1"), ("volume_ratio", "move_atr", "dollar_volume_ratio"),
                        True, True),
            FastMoverV1("EFGH", T0.replace(microsecond=0) - timedelta(minutes=6),
                        Decimal("8.95"), Decimal("410000"), Decimal("6.4"), Decimal("-2.1"),
                        Decimal("4.2"), ("volume_ratio", "move_atr"), False, False))),
        "movers-v1.no-rules": MoversV1(DAY, None, "the active strategy defines no fast "
                                       "movers ([spike] in its strategy.toml)", ()),
        "performance-v1": performance("sandbox", DAY - timedelta(days=6), DAY, (
            _closed("t-0001", -3, "100", "50"), _closed("t-0002", -3, "-50", "50"),
            _closed("t-0003", 0, "0", "50"), _closed("t-0004", 0, "-25", "50"),
            _closed("t-0005", 0, "37.50", "25"), _closed("t-0006", 0, "4.10", "0")), PLACES),
        "performance-v1.empty": performance("sandbox", DAY - timedelta(days=6), DAY, (), PLACES),
        "advisor-runs-v1": _advisor_runs(),
        "advisor-runs-v1.empty": contract.AdvisorRunsV1((), (), 0, NO_ADVISOR_FOLDER),
    }


def _stats(trades: int, win: str, mean: str, total: str, pf: str | None, low: str | None,
           high: str | None) -> contract.AdvisorStatsV1:
    return contract.AdvisorStatsV1(
        trades, Decimal(win), Decimal(mean), Decimal("0.0"), Decimal(total),
        None if pf is None else Decimal(pf), None if low is None else Decimal(low),
        None if high is None else Decimal(high))


def _advisor_runs() -> contract.AdvisorRunsV1:
    """Lab: a backtest proposal judged on the hold-out and awaiting review, an accepted idea,
    a refused answer, and a folder from before run.json."""
    base = "price-action-v1 v1"
    judged = contract.AdvisorRunV1(
        "20261115T150000Z-price-action-v1", T0 - timedelta(days=1),
        contract.AdvisorMode.BACKTEST, contract.AdvisorRunStatus.PROPOSED, base,
        "price-action-v1 v2", "claude-opus-5-5",
        "SIMULATED backtest out/backtest-v1, fitting period 2026-08-03 .. 2026-10-02; hold-out "
        "from 2026-10-05 withheld",
        "backtest sessions 2026-08-03 .. 2026-10-02 (before the hold-out from 2026-10-05)",
        "the backtest hold-out from 2026-10-05 (python -m tickr.advisor.judge) or observer "
        "days after the proposal",
        "Stops are too tight: most stopped trades reach +1R later the same session.",
        (contract.AdvisorChangeV1("exit", "stop_buffer_atr", "0.25", "0.5",
                                  "half of the stops are inside one minute's noise",
                                  "62% of stop exits later reached +1R"),
         contract.AdvisorChangeV1("entry", "require_vwap_above", "false", "true",
                                  "entries below VWAP lose", "mean R -0.31 below VWAP, 0.08 "
                                  "above")),
        "fewer stop exits; fewer trades", ("wider stops make 1 R bigger: smaller size",),
        "", "", None,
        (contract.AdvisorJudgeV1(
            "price-action-v1 v2", base, date(2026, 10, 5), HoldoutVerdict.NO_EVIDENCE,
            HoldoutVerdict.NEGATIVE_EDGE,
            _stats(41, "46.3", "0.04", "1.64", "1.08", "-0.18", "0.27"),
            _stats(57, "38.6", "-0.21", "-11.97", "0.71", "-0.39", "-0.03"),
            _stats(188, "51.1", "0.22", "41.36", "1.52", "0.09", "0.35")),),
        None)
    idea = contract.AdvisorRunV1(
        "20261114T150000Z-price-action-v1", T0 - timedelta(days=2),
        contract.AdvisorMode.BACKTEST, contract.AdvisorRunStatus.IDEA, base, None,
        "claude-opus-5-5", judged.evidence, judged.tuned_on, judged.judge_on,
        "The entry idea itself fails; a pullback entry is worth a module.", (), "", (),
        "no value change rescues the breakout entry", "", contract.AdvisorIdeaV1(
            "pullback-v1", "gainers that hold the VWAP continue",
            "buy the first higher low above VWAP after 10:00",
            "stop under the higher low; flatten at the close", "price above 5 USD",
            "stops after +0.6R, then 2.4R after the stop",
            "backtest on sessions after the window"),
        (), contract.AdvisorDecisionV1(OwnerVerdict.ACCEPTED, T0 - timedelta(days=1, hours=3)))
    refused = contract.AdvisorRunV1(
        "20261114T120000Z-price-action-v1", T0 - timedelta(days=2, hours=3),
        contract.AdvisorMode.LIVE, contract.AdvisorRunStatus.REFUSED, base, None,
        "claude-opus-5-5", "5 recorded days (2026-11-09 .. 2026-11-13)",
        "2026-11-09, 2026-11-10, 2026-11-11, 2026-11-12, 2026-11-13",
        "days after 2026-11-13 (observers) or on replay days outside that list", "", (), "", (),
        "", "4 changes proposed, at most 3 allowed", None, (), None)
    return contract.AdvisorRunsV1(
        (judged, idea, refused),
        (contract.AdvisorUnreadableV1(
            "20261113T180000Z-price-action-v1",
            "no run.json (a run written before the apps read runs, or an interrupted one)"),),
        1, None)


PLACES = 4


def _after(at: datetime, reference: str, *prices: str) -> tuple[PriceAfterV1, ...]:
    """Points at 1, 5 and 15 minutes after `at`; the 60-minute one is after the bars' end."""
    points = tuple(PriceAfterV1(m, at.replace(microsecond=0) + timedelta(minutes=m),
                                Decimal(p), Decimal(p) - Decimal(reference), None)
                   for m, p in zip((1, 5, 15), prices, strict=True))
    end = at.replace(microsecond=0) + timedelta(minutes=40)
    return (*points, PriceAfterV1(60, at.replace(microsecond=0) + timedelta(minutes=60), None,
                                  None, f"the bars end at {contract.format_time(end)}"))


def _closed(trade_id: str, day_offset: int, result: str, planned_loss: str) -> DayTrade:
    """A closed trade of 10 shares at 10.00 with the given gross result and 1 R."""
    closed_at = T0 + timedelta(days=day_offset, minutes=int(trade_id[-1]))
    exit_price = Decimal("10") + Decimal(result) / 10
    return DayTrade(trade_id, "ABCD", Decimal("10"), Decimal("10.00"), exit_price,
                    closed_at - timedelta(minutes=1), closed_at, "strategy_exit", None,
                    Decimal(planned_loss), Decimal(result), None, None, None, NO_ENTRY,
                    NOT_READ, (), NOT_READ, None, None, NOT_READ)


_LAUNCHD = (LaunchdJobV1("preflight", "08:30", (1, 2, 3, 4, 5)),
            LaunchdJobV1("bot", "09:00", (1, 2, 3, 4, 5)),
            LaunchdJobV1("watchdog", "09:05", (1, 2, 3, 4, 5)),
            LaunchdJobV1("nightly-fetch", "19:00", (1, 2, 3, 4, 5)))


# Fixtures of files the bot writes (not API responses): encoded as stored, without derived keys.
STORED = ("status-v1",)


def _derived(name: str) -> bool:
    return name.split(".", 1)[0] not in STORED


def _text(name: str, document: object) -> str:
    return json.dumps(contract.to_jsonable(document, derived=_derived(name)), indent=2,
                      ensure_ascii=False) + "\n"


def test_fixtures_are_current():
    docs = documents()
    if os.environ.get("TICKR_WRITE_FIXTURES") == "1":
        for name, document in docs.items():
            (FIXTURES / f"{name}.json").write_text(_text(name, document), "utf-8")
    on_disk = {p.stem for p in FIXTURES.glob("*.json")}
    assert on_disk == set(docs), "fixtures on disk differ from documents()"
    for name, document in docs.items():
        assert (FIXTURES / f"{name}.json").read_text("utf-8") == _text(name, document), (
            f"{name}: regenerate with TICKR_WRITE_FIXTURES=1 and review the diff")


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.json")), ids=lambda p: p.name)
def test_fixture_matches_schema_and_parses(path):
    schema_name = path.name.split(".", 1)[0]
    cls = contract.SCHEMA_TYPES[schema_name]
    raw = json.loads(path.read_text("utf-8"))
    assert errors(contract.json_schema(cls), raw) == []
    assert contract.to_jsonable(contract.from_jsonable(cls, raw),
                                derived=_derived(path.stem)) == raw
