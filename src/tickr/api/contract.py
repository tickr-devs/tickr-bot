"""Versioned contract between the bot, the local API and its clients (status page, macOS app).

Two files on disk decouple the bot from the API process:
- the bot writes `StatusV1` to `<data_dir>/<status_file>` with `write_status` (temp file + rename);
- the bot writes `AccountV1` to `<data_dir>/<account_file>` with `write_account` after each
  successful broker read of positions and open orders (reconciliation), the same way;
- the bot writes `RunFactsV1` to `<data_dir>/<run_facts_file>` with `write_run_facts` at its
  start and after each change of what it holds, never per pass, the same way;
- the API writes one `CommandV1` per operator command into `<data_dir>/<commands_dir>/inbox/`
  with `write_command`; the bot reads them with `read_commands`, journals each one, then moves it
  out of the inbox with `retire_command`.

Wire rules (stable for version 1; see docs/api.md):
- money, prices and quantities are decimal strings ("12.34"), never JSON numbers;
- times are UTC strings with milliseconds, "2026-11-14T18:44:39.123Z";
- every object has exactly the documented keys: unknown or missing keys are refused.
A change that breaks these rules or removes/renames a key is a new version, never an edit.
"""

from __future__ import annotations

import json
import os
import re
import types
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Any, Union, get_args, get_origin, get_type_hints

from tickr.advisor_files import OwnerVerdict
from tickr.advisor_files import Verdict as HoldoutVerdict
from tickr.api.reasons import (
    ADVISOR_REFUSED,
    NIGHTLY_REFUSED,
    WINDOW,
    Reason,
    prose_reasons,
    prose_reasons_or,
    refusal_params,
)
from tickr.api.reasons import UNRECOGNIZED as UNRECOGNIZED_CODE
from tickr.data.base import ScreenerKind
from tickr.replay.engine import ExitReason
from tickr.research.records import Admission, DecisionRecord
from tickr.risk.causes import ENGINE_REFUSED, SYMBOL_COOLDOWN, AdmissionCause
from tickr.risk.ticks import round_to_tick
from tickr.settings_schema import Applies as SettingApplies
from tickr.settings_schema import Cause as SettingCause
from tickr.settings_schema import Compare as SettingCompare
from tickr.settings_schema import Kind as SettingKind
from tickr.settings_schema import Loosens as SettingLoosens
from tickr.settings_schema import Unit as SettingUnit
from tickr.strategy.base import MODEL_STRATEGY, Check, Decision, Role, Verdict

API_VERSION = 1
STATUS_SCHEMA_VERSION = 1
COMMAND_SCHEMA_VERSION = 1
ACCOUNT_SCHEMA_VERSION = 1
QUOTES_SCHEMA_VERSION = 1
CHART_LIVE_SCHEMA_VERSION = 1
RUN_FACTS_SCHEMA_VERSION = 1
BROKER_ACCOUNTS_SCHEMA_VERSION = 1

INBOX = "inbox"
PROCESSED = "processed"
WITHDRAWN = "withdrawn"  # beside the inbox: taken out of it before the bot read them

DECIMAL_PATTERN = r"^-?[0-9]+(\.[0-9]+)?$"
TIME_PATTERN = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z$"
DATE_PATTERN = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"
UUID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
_DECIMAL = re.compile(DECIMAL_PATTERN)
_TIME = re.compile(TIME_PATTERN)
_UUID = re.compile(UUID_PATTERN)
_DATE = re.compile(DATE_PATTERN)
_COMMAND_FILE = re.compile(UUID_PATTERN[:-1] + r"\.json$")


class ContractError(ValueError):
    """A document does not match the contract; the single cause is the message."""


def _const(value: int | str) -> Any:
    return field(default=value, metadata={"const": value})


ADDED_AFTER_V1 = "added_after_v1"


def _added_later(default: Any) -> Any:
    """A key added to version 1 after it shipped: a reader takes a document without it as
    `default`; writers always write it. Every other key stays required on read, whatever
    default its dataclass field has."""
    return field(default=default, metadata={ADDED_AFTER_V1: True})


def _params_added_later() -> Any:
    """`params` (docs/api.md, "Reason codes") added after version 1 shipped: empty when absent."""
    return field(default_factory=dict, metadata={ADDED_AFTER_V1: True})


# A reason's parameters: name -> plain text value (docs/api.md, "Reason codes").
Params = dict[str, str]

# A cause's code and parameters ({code, params}; docs/api.md, "Reason codes").
ReasonV1 = Reason
REASONS_OF = "reasons_of"
REASONS_OTHERWISE = "reasons_otherwise"


def _reasons_of(source: str, otherwise: str | None = None) -> Any:
    """`<source>_codes`: the codes of the cause in field `source`. Computed only when a document
    is encoded (`to_jsonable`), never when one is built or read, so no path that builds these
    records (the daily-loss check reads `DayTrade`s) ever parses a cause; the attribute itself
    stays empty. `otherwise`: the code of a cause in no known shape, for a field whose writer
    quotes a deeper layer's refusals (reasons.prose_reasons_or). Added after version 1 shipped."""
    return field(init=False, default=(), metadata={REASONS_OF: source, ADDED_AFTER_V1: True,
                                                   REASONS_OTHERWISE: otherwise})


def _codes_for(document: Any, source: str, otherwise: str | None) -> tuple[Reason, ...]:
    """Display only: a reason table that fails on a text shows it unrecognized, never raises."""
    try:
        text = getattr(document, source)
        return prose_reasons(text) if otherwise is None else prose_reasons_or(text, otherwise)
    except Exception:  # noqa: BLE001 - see docstring
        return (Reason(UNRECOGNIZED_CODE),)

# The code of a reason the bot wrote before it recorded codes; clients show the text.
UNRECORDED = "unrecorded"

DERIVED_FROM = "derived_from"


def _derived(of: Callable[[Any], Any]) -> Any:
    """A key computed from the document's own fields (`of(document)`) when it is encoded, like
    `_reasons_of`: never written by hand, skipped on read and rebuilt. Added after version 1
    shipped, so an older document without it still reads. Only API responses carry it: files
    are written without it (`stored`), so an older reader still reads them."""
    return field(init=False, default=None, metadata={DERIVED_FROM: of, ADDED_AFTER_V1: True})


# ---------------------------------------------------------------- enums


class BotState(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"


class StopState(StrEnum):
    """Broker-side protective stop of the open position, as last verified with the broker."""

    VERIFIED = "verified"  # Detail shows the stop working
    PENDING = "pending"  # sent, not yet verified
    MISSING = "missing"  # no working stop: an alert condition
    UNKNOWN = "unknown"  # outcome unknown: broker read in progress
    # No broker stop acts in this session (pre-market, post-market, or a trade handed to the
    # regular session until its broker stop is verified): the bot watches the stop itself and
    # exits by a marketable limit (risk.watched_stop). Added after version 1 shipped.
    WATCHED = "watched"


class SendOutcome(StrEnum):
    """The engine's send states (engine.core.SendState), mirrored value for value."""

    INTENT = "intent"  # journaled, not attempted yet
    ATTEMPTED = "attempted"  # attempt recorded, no outcome yet (in flight, or crashed)
    ACKNOWLEDGED = "acknowledged"  # the broker accepted the order
    REFUSED = "refused"  # refused by the broker or our request budget: no order exists
    UNKNOWN = "unknown"  # may or may not exist: never resent, resolved by broker reads
    ABSENT = "absent"  # never at the broker (not attempted, or not found by reads)


class StreamHealth(StrEnum):
    FRESH = "fresh"
    QUIET = "quiet"
    LOST = "lost"
    OFF = "off"  # no subscription


class CommandKind(StrEnum):
    ENTRY_STOP_ON = "entry-stop-on"
    ENTRY_STOP_OFF = "entry-stop-off"
    CANCEL_OWN_ORDERS = "cancel-own-orders"
    FLATTEN = "flatten"
    STOP_BOT = "stop-bot"  # graceful stop, only when flat; start refused until cleared
    EMERGENCY = "emergency"  # the apps' Close all: cancel own orders, then flatten all
    # Turn trading on for a real-money environment's active key generation (broker-v1
    # `live_ready`). Queued only after a one-use challenge signed by the device's step-up key.
    LIVE_ON = "live-on"
    LIVE_OFF = "live-off"  # turn it off again; no step-up, always queued
    # The open position in `symbol` was sold by hand at the broker: the bot closes its trade
    # from the broker's own fills (`Engine.hand_sale`), or refuses and says why. Sends nothing.
    SOLD_BY_HAND = "sold-by-hand"
    # Trade the broker account `account` names (a handle from broker-accounts-v1) from the next
    # start: refused unless the bot holds no open trade (runtime/service.py); the bot then
    # restarts itself. Sends nothing to the broker.
    CHOOSE_ACCOUNT = "choose-account"


class CommandOutcome(StrEnum):
    DONE = "done"
    REFUSED = "refused"


class StopMode(StrEnum):
    """What a stop-bot does with the bot's open positions (backlog V4). A
    stop-bot without a mode keeps the old rule: refused while any trade is open."""

    CLOSE_AND_STOP = "close_and_stop"  # close every own position (the flatten path), then stop
    LEAVE_OPEN = "leave_open"  # stop at once; nothing (bot or watchdog) closes them later


class StopStep(StrEnum):
    """Where an obeyed or running stop-bot is (`StatusV1.stop_progress`)."""

    CLOSING_POSITIONS = "closing_positions"  # close_and_stop: exit requests sent, not flat yet
    POSITIONS_CLOSED = "positions_closed"  # close_and_stop: every own trade closed
    STOPPING = "stopping"  # the stop marker is written and the command done; the bot drains
    STOPPED = "stopped"  # the drain ended: the last status this run writes


class CloseStep(StrEnum):
    """Where the close of one open position is (`PositionCloseV1`)."""

    # A close was asked (an operator close, an emergency, a close_and_stop or the session's
    # flatten); its broker stop is being cancelled, as the close sends nothing before that.
    CANCELLING_STOP = "cancelling_stop"
    SELLING = "selling"  # a closing order works; `sold_quantity` is what it filled so far
    # The broker refused the closing order: the stop is placed again and the close waits for
    # the operator (fence exit-refused).
    REFUSED = "refused"
    # The closing order did not fill in time: no other close is sent until the operator has
    # looked (fence exit-not-filled). Also a close stalled by another of the trade's orders than
    # its stop: a cancel never confirmed or an unreadable Detail (fences cancel-*,
    # detail-unreadable).
    NOT_FILLED = "not_filled"
    # A stop of the trade is not confirmed off (the same fences, on the stop): the stop may still
    # work or be gone, and the shares it covers are not sold until the broker confirms it.
    # `sold_quantity` is what the close sold before, not always 0 for a trade with several stops.
    STOP_UNCONFIRMED = "stop_unconfirmed"
    # Asked outside the regular session: no closing order goes now and the stop stays
    # (fence market-closed).
    HELD = "held"


# ---------------------------------------------------------------- status written by the bot


@dataclass(frozen=True)
class Gate:
    """The trading gate. `code` and `params` name `cause` for translation (api/reasons.py)."""

    open: bool
    cause: str
    code: str = _added_later(UNRECORDED)
    params: Params = _params_added_later()


@dataclass(frozen=True)
class StrategyId:
    name: str
    version: str
    # The settings version the decision or trade was made under (backlog S3,
    # tickr.settings_version): platform settings plus the model's bundle (or, while the model
    # is off, this strategy's values). Null when not recorded (before S3, a manual trade,
    # research data). Added after version 1 shipped.
    settings_version: str | None = _added_later(None)


@dataclass(frozen=True)
class StrategyName:
    """A strategy's `[strategy]` name and version as status.json records it: without the
    settings version, so the file keeps the shape a reader from before it accepts. GET /status
    serves it as a `StrategyId` with the settings version from the run facts file."""

    name: str
    version: str


def strategy_name(strategy: StrategyId) -> StrategyName:
    return StrategyName(strategy.name, strategy.version)


class DeciderKind(StrEnum):
    STRATEGY = "strategy"  # a hand-written strategy module (strategies/<folder>)
    MODEL = "model"  # the trained model (a record tagged MODEL_STRATEGY)


@dataclass(frozen=True)
class DeciderV1:
    """Who made a decision: its kind, name and version (docs/api.md, "Decider"), from the strategy
    identity recorded with it: the model's decisions carry MODEL_STRATEGY as their name."""

    kind: DeciderKind
    name: str
    version: str


def strategy_decider(name: str | None, version: str | None) -> DeciderV1 | None:
    """The decider of a strategy-tagged record; null when the record names no strategy."""
    if name is None or version is None:
        return None
    kind = DeciderKind.MODEL if name == MODEL_STRATEGY else DeciderKind.STRATEGY
    return DeciderV1(kind, name, version)


def _decider_of_id(document: Any) -> DeciderV1 | None:
    strategy: StrategyId | StrategyName | None = document.strategy
    return None if strategy is None else strategy_decider(strategy.name, strategy.version)


def _decider_of_names(document: Any) -> DeciderV1 | None:
    return strategy_decider(document.strategy, document.version)


# EntryBlock cause while the bot's own open trades take every slot of `[risk] max_open_positions`.
OWN_TRADE_OPEN = "own_trade_open"


@dataclass(frozen=True)
class EntryBlock:
    """The single reason entries are blocked: a stable cause code plus plain words for people.
    `attention` is false for an ordinary state that passes on its own (a position is already
    open, the time is outside the entry window): clients show it calmly, not as a warning."""

    cause: str
    text: str
    attention: bool = _added_later(True)
    params: Params = _params_added_later()  # the values in `text`, for a translated sentence


@dataclass(frozen=True)
class Fence:
    """An engine fence. `kind` is the fence name; `code` and `params` name `text` for
    translation (api/reasons.py)."""

    kind: str
    since: datetime
    text: str
    code: str = _added_later(UNRECORDED)
    params: Params = _params_added_later()


@dataclass(frozen=True)
class Stop:
    state: StopState
    price: Decimal | None
    client_order_id: str | None


@dataclass(frozen=True)
class EntrySend:
    """The first link of the protection chain: the entry order's single send, from the journal
    (docs/api.md, "Entry send"). Display only; each null is explained by `entry_cause`."""

    client_order_id: str | None  # the bot's own id for the entry order
    intent_at: datetime | None  # `order-intent` row: written before the send
    sent_at: datetime | None  # first `order-attempted` row: just before the HTTP call
    send_outcome: SendOutcome | None  # the state the send itself recorded
    latest_outcome: SendOutcome | None  # the latest send state (a broker read may resolve it)
    sends: int | None  # `order-attempted` rows of the entry order: 1, never clamped
    filled_at: datetime | None  # first `order-observed` row showing filled quantity > 0


@dataclass(frozen=True)
class Position:
    symbol: str
    quantity: Decimal
    entry_price: Decimal
    opened_at: datetime
    stop: Stop
    entry: EntrySend
    entry_cause: str | None  # why a field of `entry` is null; null when none is

    entry_cause_codes: tuple[ReasonV1, ...] = _reasons_of("entry_cause")


@dataclass(frozen=True)
class WorkingEntry:
    """A trade whose entry order is working with nothing filled yet: the apps' Cancel entry row
    (added after version 1 shipped). A fill of any part makes it a `Position` instead."""

    symbol: str
    quantity: Decimal  # shares the entry asks for
    limit_price: Decimal  # the entry's limit
    stop_price: Decimal  # the stop the bot places once it fills
    planned_loss_usd: Decimal  # 1 R if it fills, as recorded when the trade was opened
    entry: EntrySend
    entry_cause: str | None  # why a field of `entry` is null; null when none is
    # The bot asked the broker to cancel it (an operator cancel, or the entry's own rest or
    # session end); it stays listed until a broker read shows it cancelled or filled.
    cancel_requested: bool

    entry_cause_codes: tuple[ReasonV1, ...] = _reasons_of("entry_cause")


@dataclass(frozen=True)
class Trade:
    symbol: str
    quantity: Decimal
    entry_price: Decimal
    exit_price: Decimal
    opened_at: datetime
    closed_at: datetime
    exit_reason: str
    result_gross_usd: Decimal
    planned_loss_usd: Decimal  # 1 R, as recorded when the trade was opened
    # First entry fill observed -> first stop seen working at the broker; null = never.
    stop_confirmed_after_seconds: Decimal | None
    entry: EntrySend
    entry_cause: str | None  # why a field of `entry` is null; null when none is
    # The strategy whose decision opened the trade; null for a manual trade or one opened
    # before the bot journaled it. Added after version 1 shipped.
    strategy: StrategyName | None = _added_later(None)
    # The bot code version (git commit, `-dirty` with changed tracked files) of the run that
    # opened the trade, from `runs`; null for a run recorded before it was. Added later.
    code_version: str | None = _added_later(None)
    # The trade's result after the broker's fees as the daily loss counts it: its gross result
    # (exact fill prices where recorded) less the fees recorded on its orders; null until
    # every filled order's fees are recorded. Added after version 1 shipped.
    result_exact_usd: Decimal | None = _added_later(None)
    # Who decided the entry, from `strategy` (null with it). Added after version 1 shipped.
    decider: DeciderV1 | None = _derived(_decider_of_id)

    entry_cause_codes: tuple[ReasonV1, ...] = _reasons_of("entry_cause")

@dataclass(frozen=True)
class Freshness:
    last_broker_read_at: datetime | None
    last_quote_at: datetime | None
    stream: StreamHealth


@dataclass(frozen=True)
class CommandRecord:
    """A command the bot has consumed and journaled, with what it did."""

    command_id: str
    kind: CommandKind
    requested_at: datetime
    processed_at: datetime
    outcome: CommandOutcome
    cause: str | None

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")

@dataclass(frozen=True)
class ProtectionValue:
    """A protection setting new entries are admitted under now, as TOML text. `adopted_at` is
    when the running bot adopted a tightening of it from config/bot.toml; null when it holds
    the value the bot started with (backlog S5)."""

    key: str  # dotted key of config/bot.toml, e.g. risk.max_open_positions
    value: str
    adopted_at: datetime | None


@dataclass(frozen=True)
class StopProgress:
    """A stop-bot the bot obeyed or is carrying out (added after version 1 shipped). The
    command's own record appears in `recent_commands` once it is done or refused; a refused
    close_and_stop leaves no progress (the bot keeps running)."""

    command_id: str
    mode: StopMode | None  # null: a stop-bot without a mode (obeyed only when flat)
    step: StopStep
    since: datetime  # when this step began
    open_trades: int  # the bot's own trades not closed when the status was written


@dataclass(frozen=True)
class StatusV1:
    """Everything the status screen and the app show. Written by the bot, never by the API."""

    written_at: datetime
    bot_state: BotState
    run_id: str | None
    environment: str
    trading_gate: Gate
    strategy: StrategyName
    entry_stop: bool
    entry_block: EntryBlock | None  # None = entries allowed
    fences: tuple[Fence, ...]
    position: Position | None  # the first of `positions`, kept for older clients
    trades_today: tuple[Trade, ...]
    result_today_gross_usd: Decimal
    freshness: Freshness
    recent_commands: tuple[CommandRecord, ...]
    # Daily loss rule (spec 7, check 6) as the bot computes it; null = unknown, never zero.
    realized_loss_today_usd: Decimal | None  # net realized loss today, >= 0
    open_reservations_usd: Decimal | None  # planned loss of every open trade
    daily_room_usd: Decimal | None  # ceiling - realized - reserved; may be negative
    positions: tuple[Position, ...]  # every open position the bot tracks
    # The code version this run records (as `Trade.code_version`); null only for a run
    # recorded before it was. Added after version 1 shipped.
    code_version: str | None = _added_later(None)
    # Added after v1 shipped (2026-11-16): the broker's fees recorded on the fills of today's
    # closed trades, and the day's result after them (what the broker's day P&L counts and
    # the daily loss rule reads); null while any of those fees is not recorded yet.
    fees_today_usd: Decimal | None = _added_later(None)
    result_today_net_usd: Decimal | None = _added_later(None)
    # Added after v1 shipped (2026-11-16), display only: the broker's own realized result for
    # today (its day P&L less the unrealized part, from the latest balance read), exact where
    # the order rows round sub-dollar fill prices; null until a balance read made after the
    # last of today's trades closed. For the whole account, so it includes manual trades.
    result_today_broker_usd: Decimal | None = _added_later(None)
    # Added after v1 shipped (2026-11-25, backlog V4): the stop-bot this run obeyed or is
    # carrying out; null while none. Stays in the last status a stopped bot wrote.
    stop_progress: StopProgress | None = _added_later(None)
    # Added after v1 shipped (2026-11-26, Cancel entry): every own entry working at the broker
    # with nothing filled yet, oldest first; a reader takes a status without it as none.
    working_entries: tuple[WorkingEntry, ...] = _added_later(())
    schema_version: int = _const(STATUS_SCHEMA_VERSION)
    # Who decides this run's entries, from `strategy`. Added after version 1 shipped.
    decider: DeciderV1 | None = _derived(_decider_of_id)


@dataclass(frozen=True)
class RunFactsV1:
    """Facts of one bot run that change seldom, in their own file so status.json keeps the shape
    a reader from before them accepts (it refuses unknown keys, and the watchdog takes an
    unreadable status file as a bot not running). Written by the bot at its start and after each
    change of what it holds, never per pass; never by the API. The API shows them only beside a
    status of the same `run_id`."""

    written_at: datetime
    run_id: str
    # Every live protection setting with the value in force for new entries (backlog S5).
    protection_in_force: tuple[ProtectionValue, ...]
    # Added after run-facts-v1 shipped (backlog T11): the loss locks' counts as admission reads
    # them, whether or not the lock is on (settings `risk.max_weekly_loss_usd`,
    # `risk.stop_out_streak_limit`; 0 = off). This New York week's net realized loss after
    # fees (Monday to today, >= 0; null = unknown), and the stop-outs in a row today. Written
    # when either changes, not per pass.
    realized_loss_week_usd: Decimal | None = _added_later(None)
    stop_out_streak: int | None = _added_later(None)
    schema_version: int = _const(RUN_FACTS_SCHEMA_VERSION)
    # Added after v1 shipped (backlog S3): the settings version this run's entry desk records;
    # null while entries are off.
    settings_version: str | None = _added_later(None)
    # Added after v1 shipped (backlog S3): the settings version of each of today's trades in
    # status `trades_today` that has one, as its `trade-opened` row journaled.
    trade_settings_versions: tuple[TradeSettingsVersion, ...] = _added_later(())
    # Added after v1 shipped: the name of the broker this run trades with, as operator texts
    # name it (`[brokers.<name>] display_name`).
    broker_name: str | None = _added_later(None)


@dataclass(frozen=True)
class TradeSettingsVersion:
    """The settings version a trade was opened under, by its entry order's client id."""

    entry_client_order_id: str
    settings_version: str


@dataclass(frozen=True)
class ServedTradeV1(Trade):
    """One of status `trades_today` as GET /status serves it: its strategy with the settings
    version from the run facts file."""

    # As in `Trade`, with `settings_version`: null when the run facts file is missing,
    # unreadable, of another run or names none for this trade.
    strategy: StrategyId | None = _added_later(None)


@dataclass(frozen=True)
class PositionCloseV1:
    """The close of one open position (`ServedStatusV1.closes`) while it is under way or stuck.
    A close that filled completely removes the position; its trade is then in `trades_today`."""

    symbol: str
    step: CloseStep
    sold_quantity: Decimal  # shares the close's own orders filled so far (no earlier scale-out)
    since: datetime | None  # when the stuck step began; null while the close works


@dataclass(frozen=True)
class PositionMismatchV1:
    """An open position whose quantity at the broker disagrees with the bot's records
    (`ServedStatusV1.mismatches`): its trade's quantity-mismatch fence is on."""

    symbol: str
    quantity: Decimal  # shares the bot's records hold (the fence's `expected`)
    # Shares the broker holds (the fence's `held`); 0 means none: the apps then ask whether the
    # position was sold by hand (command `sold-by-hand`).
    broker_quantity: Decimal


@dataclass(frozen=True)
class ServedStatusV1(StatusV1):
    """The bot's status as GET /status serves it: status.json with the facts of the same run
    from the run facts file."""

    # As in `StatusV1`, with the settings version this run's entry desk records (null while
    # entries are off, and when the run facts file is missing, unreadable or of another run).
    strategy: StrategyId
    trades_today: tuple[ServedTradeV1, ...]

    # Added after v1 shipped (backlog S5): every live protection setting with the value in
    # force for new entries; empty when the run facts file is missing, unreadable or of
    # another run, and from a bot that does not report them.
    protection_in_force: tuple[ProtectionValue, ...] = _added_later(())
    # Added after v1 shipped (backlog T11): the loss locks' counts (RunFactsV1); null when the
    # run facts file is missing, unreadable or of another run, and from an older bot.
    realized_loss_week_usd: Decimal | None = _added_later(None)
    stop_out_streak: int | None = _added_later(None)
    # Added after v1 shipped: the broker this run trades with (RunFactsV1); null when the run
    # facts file is missing, unreadable or of another run, and from an older bot.
    broker_name: str | None = _added_later(None)
    # Added after v1 shipped: every position whose close is under way or stuck, read from the
    # bot's database when the status is served (status.json keeps the shape an older reader
    # accepts); empty while none is, and when the database cannot be read.
    closes: tuple[PositionCloseV1, ...] = _added_later(())
    # Added after v1 shipped: every open position whose broker quantity disagrees with the
    # bot's records, read from the bot's database like `closes`; empty while none does, and
    # when the database cannot be read.
    mismatches: tuple[PositionMismatchV1, ...] = _added_later(())


def _init_values(document: Any, cls: type) -> dict[str, Any]:
    return {f.name: getattr(document, f.name) for f in fields(cls) if f.init}


def _served_trade(trade: Trade, versions: Mapping[str, str]) -> ServedTradeV1:
    strategy = trade.strategy
    return ServedTradeV1(**{**_init_values(trade, Trade), "strategy": None if strategy is None
                            else StrategyId(strategy.name, strategy.version,
                                            versions.get(trade.entry.client_order_id or ""))})


def served_status(status: StatusV1, facts: RunFactsV1 | None,
                  closes: tuple[PositionCloseV1, ...] = (),
                  mismatches: tuple[PositionMismatchV1, ...] = ()) -> ServedStatusV1:
    """`status` with the facts of its own run (none when `facts` is missing or of another run),
    the closes under way and the positions the broker disagrees on."""
    if facts is None or status.run_id is None or facts.run_id != status.run_id:
        facts = None
    versions = ({} if facts is None else
                {t.entry_client_order_id: t.settings_version
                 for t in facts.trade_settings_versions})
    return ServedStatusV1(**{
        **_init_values(status, StatusV1),
        "strategy": StrategyId(status.strategy.name, status.strategy.version,
                               None if facts is None else facts.settings_version),
        "trades_today": tuple(_served_trade(t, versions) for t in status.trades_today),
        "protection_in_force": () if facts is None else facts.protection_in_force,
        "realized_loss_week_usd": None if facts is None else facts.realized_loss_week_usd,
        "stop_out_streak": None if facts is None else facts.stop_out_streak,
        "broker_name": None if facts is None else facts.broker_name,
        "closes": closes, "mismatches": mismatches})


# ---------------------------------------------------------------- account written by the bot


@dataclass(frozen=True)
class AccountPosition:
    symbol: str
    quantity: Decimal
    avg_price: Decimal | None  # null when the broker row does not show it
    # Added after v1 shipped (2026-11-16), display only; null when not shown or unreadable.
    last_price: Decimal | None = _added_later(None)
    market_value_usd: Decimal | None = _added_later(None)
    unrealized_pl_usd: Decimal | None = _added_later(None)
    day_pl_usd: Decimal | None = _added_later(None)


@dataclass(frozen=True)
class AccountFill:
    """One of today's orders with a fill, as the broker's order history lists it."""

    client_order_id: str | None
    symbol: str
    side: str  # the broker's word (BUY, SELL, ...)
    type: str  # the broker's word (LIMIT, STOP_LOSS, MARKET, ...)
    quantity: Decimal  # filled
    price: Decimal | None  # average fill price; null when not shown
    filled_at: datetime | None
    fees_usd: Decimal | None  # sum of the broker's actual fees; null when unreadable
    ours: bool
    # Added after v1 shipped (2026-11-16): the exact signed cash amount of the fill from the
    # account's cash activities (fees included; a buy is negative) and the average price it
    # gives; null until that activity is listed (the order rows round sub-dollar prices).
    net_amount_usd: Decimal | None = _added_later(None)
    exact_price: Decimal | None = _added_later(None)


@dataclass(frozen=True)
class AccountOrder:
    """One open order as the broker listed it. `ours`: its client id is one of the bot's."""

    client_order_id: str | None
    symbol: str
    side: str
    type: str
    status: str
    quantity: Decimal
    limit_price: Decimal | None
    stop_price: Decimal | None
    ours: bool


@dataclass(frozen=True)
class LimitAmounts:
    """The dollar limits a new entry meets now: each the smaller of its USD setting and its
    percent of the equity when that percent is on (`risk.*_percent`, 0 = off)."""

    planned_loss_usd: Decimal
    position_notional_cap_usd: Decimal
    max_daily_loss_usd: Decimal


@dataclass(frozen=True)
class AccountV1:
    """What the bot's latest successful broker read of positions and open orders showed, and
    whether it agreed with the bot's records. Written by the bot, never by the API; no
    account ids."""

    read_at: datetime
    # Balances: the latest successful balance read (`balance_read_at`), all null until one
    # succeeds. Display only: no limit or decision uses them.
    equity_usd: Decimal | None  # net liquidation value: cash plus positions at market
    buying_power_usd: Decimal | None  # day (intraday) buying power
    positions: tuple[AccountPosition, ...]
    orders: tuple[AccountOrder, ...]
    matches_records: bool
    mismatch: str | None  # what disagrees, in plain words; null when matches_records
    # Added after v1 shipped (2026-11-16): a file from an older bot reads as no balance read.
    balance_read_at: datetime | None = _added_later(None)
    cash_usd: Decimal | None = _added_later(None)
    positions_value_usd: Decimal | None = _added_later(None)  # positions at market
    unrealized_pl_usd: Decimal | None = _added_later(None)
    day_pl_usd: Decimal | None = _added_later(None)
    overnight_buying_power_usd: Decimal | None = _added_later(None)
    maintenance_margin_usd: Decimal | None = _added_later(None)
    margin_calls: int | None = _added_later(None)  # open margin calls the broker lists
    day_trades_left: int | None = _added_later(None)  # null with a balance read: no limit
    account_label: str | None = _added_later(None)  # the broker's name for the account kind
    # Today's fills from the broker's order history, read with the balance; empty until read.
    fills_read_at: datetime | None = _added_later(None)
    fills: tuple[AccountFill, ...] = _added_later(())
    # Added after v1 shipped: the dollar limits in force; null while a percent limit is on and
    # no equity has been read, and from an older bot.
    limits_in_force: LimitAmounts | None = _added_later(None)
    schema_version: int = _const(ACCOUNT_SCHEMA_VERSION)


class AccountSwitchBlock(StrEnum):
    """Why a choose-account command would be refused now (broker-accounts-v1)."""

    TRADES_OPEN = "trades_open"  # the bot has open trades (positions or working orders)
    # The environment needs the owner's authorization, which is bound to the key and its
    # account: its account changes with its key, never here.
    AUTHORIZED_ENVIRONMENT = "authorized_environment"
    LIST_NOT_READ = "list_not_read"  # the broker's account list has not been read yet
    STOPPING = "stopping"  # the bot is stopping (stop-bot, or a choice waiting for its restart)


@dataclass(frozen=True)
class BrokerAccount:
    """One account the broker key reaches. `handle` names it in choose-account; it is a keyed
    digest of the broker's account id, never the id."""

    handle: str
    label: str  # the broker's name for the account kind ("Individual Margin")
    number_last4: str | None  # last four characters of the account number; null if unlisted
    tradable: bool  # the bot can trade this account; false: shown, never chosen
    in_use: bool  # the account the bot's requests name now
    chosen: bool  # the account the operator chose (the choice file names it)


@dataclass(frozen=True)
class BrokerAccountsV1:
    """The broker key's accounts and whether the operator may choose another now. Written by
    the bot after each read of the account list (`read_at`) and whenever the answer to "may
    the account change" does; served at GET /broker-accounts. No account ids."""

    written_at: datetime
    read_at: datetime | None  # the latest successful list read; null: none yet this run
    accounts: tuple[BrokerAccount, ...]
    # The operator chose an account that the list at the bot's start did not name (a reset
    # paper account gets a new id): no new entries until another is chosen.
    chosen_missing: bool
    switch_blocked: AccountSwitchBlock | None  # null: choose-account is accepted now
    switch_blocked_cause: str | None  # the same in plain words; null with switch_blocked
    schema_version: int = _const(BROKER_ACCOUNTS_SCHEMA_VERSION)


# ---------------------------------------------------------------- commands


@dataclass(frozen=True)
class CommandV1:
    command_id: str
    kind: CommandKind
    requested_at: datetime
    source: str
    # flatten: close just this symbol; cancel-own-orders: cancel just this symbol's working
    # entries (added 2026-11-26); null = everything; sold-by-hand: the symbol sold by hand,
    # always named; null for every other kind.
    symbol: str | None = None
    # stop-bot only (added after version 1 shipped, backlog V4): what to do with open
    # positions; null = the old rule (refused while any trade is open).
    mode: StopMode | None = _added_later(None)
    # live-on and live-off only: the environment (its `[broker]` name) and, for live-on, the
    # key generation the owner saw in GET /broker; any other generation is refused. Null for
    # every other kind. Added after v1 shipped.
    environment: str | None = _added_later(None)
    generation: int | None = _added_later(None)
    # choose-account only: the chosen account's handle (broker-accounts-v1); null for every
    # other kind. Added after v1 shipped.
    account: str | None = _added_later(None)
    schema_version: int = _const(COMMAND_SCHEMA_VERSION)


# ---------------------------------------------------------------- API responses


@dataclass(frozen=True)
class BotScheduleV1:
    """When the bot is meant to run (api/schedule.py): its timer ([runtime] bot_start_local on
    launch_weekdays, in `timezone`) on the days the session calendar opens and the bot trades,
    each run lasting to that day's extended close. Added after version 1 shipped. The apps show
    "off until `next_start_at`" while `expected_running` is false, and alarm only while it is
    true and the bot does not run."""

    timezone: str  # IANA zone of the schedule ([session] timezone), for showing its times
    expected_running: bool  # now is inside a scheduled run
    run_ends_at: datetime | None  # the end of that run; null while expected_running is false
    next_start_at: datetime  # the start of the next run after served_at (not the current one)
    next_end_at: datetime  # that run's end (its day's extended close)
    last_trading_day: date  # the day of the latest run that has started (today while it runs)
    # The start of that run; null while expected_running is false (added 2026-11-28): the apps
    # read a silent bot as starting, not down, until this plus the status's stale age.
    run_started_at: datetime | None = _added_later(None)


@dataclass(frozen=True)
class StatusResponseV1:
    """GET /status. Always this shape; `status` is null when the bot's file is missing or bad."""

    served_at: datetime
    status: ServedStatusV1 | None
    age_seconds: Decimal | None
    stale: bool
    unavailable_cause: str | None
    summary: str  # the single entry-blocking reason in plain words, or "Entries allowed."
    poll_seconds: Decimal
    api_version: int = _const(API_VERSION)
    # When this API process started (added after version 1 shipped). Its settings are fixed for
    # the process's life, so clients read GET /settings again when this changes.
    api_started_at: datetime | None = _added_later(None)
    # The bot's run schedule (added after version 1 shipped); null with `schedule_cause` when the
    # calendar cannot answer or no run is within [api] next_session_search_days either way.
    schedule: BotScheduleV1 | None = _added_later(None)
    schedule_cause: str | None = _added_later(None)

    unavailable_cause_codes: tuple[ReasonV1, ...] = _reasons_of("unavailable_cause")
    schedule_cause_codes: tuple[ReasonV1, ...] = _reasons_of("schedule_cause")

@dataclass(frozen=True)
class AccountResponseV1:
    """GET /account: the bot's account-v1 document with its age. A missing or invalid file is
    503 unavailable instead."""

    served_at: datetime
    account: AccountV1
    age_seconds: Decimal
    stale: bool
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class LiveQuote:
    """The newest L1 quote of one symbol on the bot's quote stream. Display only."""

    symbol: str
    bid: Decimal
    ask: Decimal
    quoted_at: datetime  # the provider's time of the quote
    received_at: datetime  # when the bot received it


@dataclass(frozen=True)
class QuotesV1:
    """The bot's live quotes file (runtime/quotes.py): the newest valid quote of every symbol on
    its stream, rewritten within `[api] quotes_write_seconds` of a change. Written by the bot,
    never by the API."""

    written_at: datetime
    quotes: tuple[LiveQuote, ...]  # by symbol
    schema_version: int = _const(QUOTES_SCHEMA_VERSION)
    # When the stream last delivered a quote of any symbol (added after version 1 shipped; null
    # before the first). A symbol's newest quote stays its market while the stream delivers: it
    # is replaced on every change and dropped when the symbol is unsubscribed, so the apps judge
    # liveness by this, not by each quote's own age (a quote that has not changed is current).
    stream_received_at: datetime | None = _added_later(None)
    # When the stream's transport last came up (added after version 1 shipped; null before the
    # first connect). The inbox keeps quotes across a reconnect, so a quote whose `received_at`
    # is before this predates the gap and is not shown as live, whatever other symbols deliver.
    stream_connected_at: datetime | None = _added_later(None)


@dataclass(frozen=True)
class QuotesResponseV1:
    """GET /quotes: the bot's quotes file as it was last written. A missing or invalid file is
    503 unavailable instead. Each quote's age (`quoted_at`) says how live it is; the file is
    rewritten only when a quote changes, so its own age says nothing."""

    served_at: datetime
    quotes: QuotesV1
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class PairedV1:
    """POST /pair on the remote port: the bearer token the phone keeps from now on. Answered
    once per pairing code; the server keeps only the token's SHA-256."""

    token: str
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class DeviceV1:
    """One sign-in of the account in GET /devices (api/devicelist.py). Self-reported and display
    only. `id` is opaque and stable over the sign-in's token refreshes; DELETE /devices?id= names
    it. `kind` is "app" or "web"; it and the times are null for a sign-in made before the bot
    kept them. `model` is an app's hardware model ("iPhone17,1") or a browser's name, `os` the
    system ("iOS 26.1"; a browser's without version), `app` the app's Tickr-App value. Times are
    UTC; `last_active_at` is to the minute."""

    id: str
    kind: str | None
    model: str | None
    os: str | None
    app: str | None
    signed_in_at: datetime | None
    last_active_at: datetime | None
    this_device: bool


@dataclass(frozen=True)
class DevicesV1:
    """GET /devices: the caller's account's signed-in devices, the caller's own first, then the
    most recently active. No address or place: those are shown only by POST /devices/places
    (DevicePlacesV1)."""

    devices: tuple[DeviceV1, ...]
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class DeviceAddressV1:
    """One address of a sign-in (api/places.py): the IP address, and the city, region (state or
    province) and country (ISO 3166-1 alpha-2) the bot's local IP-to-city file names for it, each
    null when it names none."""

    address: str
    city: str | None
    region: str | None
    country: str | None


@dataclass(frozen=True)
class DevicePlaceV1:
    """Where one row of devices-v1 (same `id`) signed in from and was last used from; null for a
    sign-in whose address was not kept."""

    id: str
    signed_in_from: DeviceAddressV1 | None
    last_from: DeviceAddressV1 | None


@dataclass(frozen=True)
class DevicePlacesV1:
    """POST /devices/places: the addresses and places of the caller's account's sign-ins, for one
    showing after a fresh step-up; never cached (Cache-Control: no-store). `attribution` is the
    text to show beside the places, null when no place can be named."""

    places: tuple[DevicePlaceV1, ...]
    attribution: str | None
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class BotSetupV1:
    """What the bot itself knows of a new user's setup; its broker key is in broker-v1.
    `alert_phone`: whether a signed-in iPhone or iPad is registered for alerts, which the start
    needs; null when the registrations cannot be read."""

    alert_phone: bool | None


@dataclass(frozen=True)
class OnboardingV1:
    """GET /account/onboarding and POST /account/onboarding/tour-seen (api/onboarding.py): when
    the caller's account finished or skipped the first-run tour, UTC, or null while it has not.
    One mark per account, shared by the site and every app; set once, never cleared."""

    tour_seen_at: datetime | None
    api_version: int = _const(API_VERSION)
    # Until the bot has started once on a server whose main alert channel is the apps' push (a
    # further user's); null otherwise. Added after v1 shipped.
    setup: BotSetupV1 | None = _added_later(None)


@dataclass(frozen=True)
class SessionV1:
    """POST /session and POST /session/refresh on the remote port: a signed-in device's token
    pair (api/sessions.py). `access_token` is the bearer token until it expires; the app then
    trades `refresh_token` for a new pair, once (the presented one is retired), unless the token
    is bound to the device's key (`refresh_bound`). Lifetimes are in seconds from the answer. The
    server keeps only the tokens' SHA-256."""

    access_token: str
    access_expires_in: int
    refresh_token: str
    refresh_expires_in: int
    api_version: int = _const(API_VERSION)
    # Whether the server registered the step-up key this sign-in sent (`step_up_key`): without
    # one this device cannot turn live trading on. Added after v1 shipped; false from an older
    # API, which registers none.
    step_up_key: bool = _added_later(False)
    # Whether Apple attested that key (`step_up_attestation` of the sign-in): without it the
    # device cannot turn live trading on while `[api] step_up_attested_only` is set.
    step_up_attested: bool = _added_later(False)
    # Whether `refresh_token` is bound to the key this device proved at sign-in (api/dpop.py):
    # it then stays the same at every refresh, each of which needs a proof by that key, and a
    # refresh whose answer was lost may be asked again. Added after v1 shipped; false from an
    # older API, which replaces the token at each refresh.
    refresh_bound: bool = _added_later(False)


@dataclass(frozen=True)
class CommandChallengeV1:
    """POST /commands/challenge: a one-use challenge for a command that needs a step-up
    (live-on). The app signs `tickr-live-on\n{challenge}\n{environment}\n{generation}\n
    {account_digest}\n{device}` (UTF-8, ECDSA P-256 SHA-256, DER, base64; api/stepup.py) with
    its step-up key, which needs Face ID or Touch ID, and sends it with the command before
    `expires_at`. `account_digest` is the active key's in broker-v1; `device` is the device
    name the app signed in with. `challenge` is
    base64url of random bytes; the server keeps only its SHA-256."""

    challenge: str
    expires_at: datetime
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class RecoveryStartV1:
    """The browser and system an account recovery was started from, by their own report; null for
    one that is not known."""

    browser: str | None
    system: str | None


@dataclass(frozen=True)
class SigninRecoveryV1:
    """GET /signin/recovery (api/accountrecovery.py): whether a recovery of the caller's tickr.bot
    account is open. While it is, `opens_at` is when the account opens for a new setup that
    signs every device out, and `started_from` where it was started; both null otherwise."""

    pending: bool
    opens_at: datetime | None
    started_from: RecoveryStartV1 | None
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class SigninRecoveryCancelV1:
    """POST /signin/recovery/cancel after a fresh step-up: the token the app posts as `cancel` to
    tickr-auth's `recovery/cancel`, which ends the open recovery. Good while it is open."""

    cancel: str
    api_version: int = _const(API_VERSION)


# ---------------------------------------------------------------- broker keys


class BrokerKeyState(StrEnum):
    """The active key of one environment, as the bot last used it."""

    WORKING = "working"  # the last broker read with it succeeded
    CHECKING = "checking"  # no read has succeeded with it yet, or the latest one failed
    REFUSED = "refused"  # the broker refused it; `cause` says why


class BrokerChangeKind(StrEnum):
    # a checked new key waits to take the active key's place; the first key, with none active
    REPLACE = "replace"
    REMOVE_WHEN_FLAT = "remove_when_flat"  # removed once no position, order or unknown is left
    REMOVE_NOW = "remove_now"  # local use stopped at once; removal is being completed


class BrokerChangeState(StrEnum):
    WAITING_FLAT = "waiting_flat"  # broker positions, working orders or unknown outcomes remain
    RESTART_PENDING = "restart_pending"  # committed; the bot adopts it at its next start
    APPLYING = "applying"  # the bot is confirming the new generation
    REFUSED = "refused"  # the change failed; the active key is unchanged; `cause` says why


# In front of the last characters of an account number; alone while the number is unknown.
ACCOUNT_MASK = "\u2022\u2022\u2022\u2022"


@dataclass(frozen=True)
class BrokerKeyV1:
    """A broker key as clients may see it: never the key, the secret or the full account id.
    `key_last4` is the key's last four characters, `account_label` the masked account
    (`••••4417`), `generation` counts the activations of this environment."""

    key_last4: str
    account_label: str
    generation: int
    checked_at: datetime | None
    state: BrokerKeyState
    cause: str | None

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")
    # The chosen account's keyed digest (hex HMAC-SHA256 over owner, environment and account id
    # with a server-held key, so the id cannot be found from it), signed verbatim in the live-on
    # step-up text. Added after v1 shipped; null from an older API, which serves no live-on.
    account_digest: str | None = _added_later(None)


@dataclass(frozen=True)
class BrokerChangeV1:
    """A change waiting on an environment's key, kept apart from the active key that still
    trades until the change completes. `key_last4` and `account_label` are the new key's for a
    replacement (null while it is not stored yet), null for a removal."""

    kind: BrokerChangeKind
    state: BrokerChangeState
    key_last4: str | None
    account_label: str | None
    requested_at: datetime
    cause: str | None

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")


class LiveState(StrEnum):
    """Live trading of one environment (docs/live-control.md)."""

    OFF = "off"
    STARTING = "starting"  # turned on; the bot moves there once no paper trade is open
    ON = "on"
    LIMITS_CHANGED = "limits_changed"  # buys nothing until the changed limits are confirmed
    TURNING_OFF = "turning_off"  # buys nothing; open trades end by the normal rules


class LiveConfirms(StrEnum):
    """What a live trading confirmation is for."""

    LIVE_ON = "live_on"
    LIMITS = "limits"  # changed limits, which stopped new trades
    NEXT_LIMITS = "next_limits"  # the next trading day's, while live trading is on


@dataclass(frozen=True)
class BrokerEnvironmentV1:
    """One environment (its `[broker]` name in config/bot.toml). `active` null and `change` null
    is a disconnected environment. `real_money` comes from config; `live_ready` (a checked key
    with a chosen account, so live trading can be turned on) and `live_on` (live trading is on
    for the active generation) are null when it is false."""

    environment: str
    real_money: bool
    active: BrokerKeyV1 | None
    change: BrokerChangeV1 | None
    live_ready: bool | None
    live_on: bool | None
    # Where the live trading switch stands; null where it cannot be turned on at all, and from an
    # older API. `live_on` is true only for `on` and `limits_changed`.
    live_state: LiveState | None = _added_later(None)
    # A changed money limit waits for the owner's Face ID or Touch ID (POST /live-trading/intent):
    # now (`limits_changed`), or the one the next trading day starts with, while it is `on`.
    limits_to_confirm: bool = _added_later(False)


@dataclass(frozen=True)
class LiveLimitsV1:
    """The money limits a live trading confirmation covers, for the screen that asks for it."""

    max_daily_loss_usd: Decimal
    position_notional_cap_usd: Decimal
    max_open_positions: int


@dataclass(frozen=True)
class LiveIntentV1:
    """POST /live-trading/intent: what the owner is about to confirm. The app signs the UTF-8
    bytes of `message` as they are with its step-up key (ECDSA P-256 SHA-256, DER, base64) and
    sends the signature with `intent_id` before `expires_at`. A newer intent replaces it."""

    environment: str
    intent_id: str
    confirms: LiveConfirms
    message: str
    limits: LiveLimitsV1
    next_limits: LiveLimitsV1 | None  # the next trading day's, when a saved change waits for it
    next_from: datetime | None  # when that day starts; null without `next_limits` or not known
    # Settings keys of the money limits that differ from the confirmed ones, with `next_limits` from
    # today's; empty when turning on, or when it is not known.
    changed: tuple[str, ...]
    expires_at: datetime
    api_version: int = _const(API_VERSION)


class BrokerKeyAttemptState(StrEnum):
    """How far the check of an entered key is (broker/enrollment.py AttemptState)."""

    PENDING = "pending"  # the broker is asked; the owner approves the key in the broker's app
    VALID = "valid"  # approved: `choices` holds the accounts to choose from
    REFUSED = "refused"  # `cause` says why
    EXPIRED = "expired"
    SUPERSEDED = "superseded"  # a newer request took its place
    SELECTED = "selected"  # an account was chosen; `generation` and `pending` say what became of it


class BrokerKeyCause(StrEnum):
    """Why a key change was refused, for the page's own words; `text` is the fallback."""

    KEY_REFUSED = "key_refused"  # the broker does not accept the key
    KEY_MALFORMED = "key_malformed"
    NO_ACCOUNT = "no_account"  # the key reaches no account the bot can trade
    NOT_APPROVED = "not_approved"  # not approved in the broker's app in time
    NOT_CHOSEN = "not_chosen"  # no account was chosen in time
    REPLACED = "replaced"  # a newer request took its place
    BROKER_SILENT = "broker_silent"  # the broker did not answer; the same key may be tried again
    KEY_CHANGED = "key_changed"  # the connected key is not the one the page showed
    CHANGE_UNDER_WAY = "change_under_way"
    CONFIRM_AGAIN = "confirm_again"  # the passkey confirmation expired, was used or does not fit
    OTHER = "other"


@dataclass(frozen=True)
class BrokerKeyCauseV1:
    code: BrokerKeyCause
    text: str


@dataclass(frozen=True)
class BrokerKeyChoiceV1:
    """An account of a checked key. `handle` works once, `label` holds the masked number."""

    handle: str
    label: str


@dataclass(frozen=True)
class BrokerKeyAttemptV1:
    """The check of the latest entered key. `deadline`: when the state it is in ends by itself."""

    attempt_id: str
    state: BrokerKeyAttemptState
    key_last4: str
    cause: BrokerKeyCauseV1 | None
    deadline: datetime
    choices: tuple[BrokerKeyChoiceV1, ...]


@dataclass(frozen=True)
class BrokerKeyAnswerV1:
    """POST /broker/key (the site's page, live socket only): the credentials worker's answer.
    `refused`: nothing was done, and why. Otherwise `create` answers `attempt`; `read` answers
    `attempt`, `generation` (the connected key's) and `pending` (the change under way), each null
    when there is none; `select` answers the new `generation`; `remove` answers all null."""

    refused: BrokerKeyCauseV1 | None
    attempt: BrokerKeyAttemptV1 | None
    generation: int | None
    pending: BrokerChangeKind | None
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class BrokerV1:
    """GET /broker: the owner's broker keys per environment."""

    environments: tuple[BrokerEnvironmentV1, ...]
    # The tickr.bot account id the asking device signed in with, added by the API: the site's page
    # seals a key for it (docs/broker-keys.md, "The envelope"). Null for a device with no such
    # sign-in and in the bot's own file. Added after v1 shipped.
    owner: str | None = _added_later(None)
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class CommandAcceptedV1:
    """POST /commands/*: the command is queued for the bot, not yet executed."""

    command: CommandV1
    warning: str | None
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class CommandReceiptV1:
    """GET /commands/receipt: what the API answered the POST /commands/* that carried this
    Idempotency-Key, read without queuing anything, so a client whose answer was lost learns
    whether its command was queued. `queued` false (`accepted` null): no command was queued
    with this key within its lifetime."""

    queued: bool
    accepted: CommandAcceptedV1 | None
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class BotStartV1:
    """POST /commands/start-bot: launchd accepted the start of the bot job (its exit code was 0).
    The bot itself is not running yet: its preflight runs first and may still refuse; follow
    GET /status. `stop_marker_cleared` says an operator stop-bot marker was removed first."""

    requested_at: datetime
    stop_marker_cleared: bool
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class PendingCommandsV1:
    """GET /commands/pending: commands written but not yet consumed by the bot."""

    commands: tuple[CommandV1, ...]
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class ErrorV1:
    error: str
    cause: str
    api_version: int = _const(API_VERSION)

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")


# ---------------------------------------------------------------- history (read-only)


@dataclass(frozen=True)
class PriceAfterV1:
    """The price `minutes` after a closed trade's exit or a skipped signal (docs/api.md, "Prices
    after"): the close of the captured M1 bar covering `at`. `change_usd` is per share, `price`
    minus the reference (a trade's `exit_price`; a signal's decision bar close). `cause` says
    why `price` or `change_usd` is null, else null. Display only."""

    minutes: int
    at: datetime
    price: Decimal | None
    change_usd: Decimal | None
    cause: str | None

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")

@dataclass(frozen=True)
class WhatIfV1:
    """A skipped signal entered alone in the replay simulation (docs/api.md, "What if"):
    gross USD for the recorded quantity, R per share, and why the simulated trade ended.
    SIMULATED, display only. Every number null with `cause` when it was not simulated."""

    result_gross_usd: Decimal | None
    result_r: Decimal | None
    exit_reason: ExitReason | None
    cause: str | None

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")

@dataclass(frozen=True)
class DayTrade:
    """A closed trade with fills. `stop_price` is the first protective stop sent (null if none
    was); 1 R = `planned_loss_usd`. `stop_confirmed_after_seconds` as in `Trade`. `mae_usd` /
    `mfe_usd`: lower bounds of the excursions in USD: the fill prices and the captured M1 bars
    strictly between the minute of the first entry fill read and the minute up to which the
    journal proves no share was sold yet (a close's send intent, a stop's last unfilled read),
    times the quantity the first fill read showed (docs/api.md); null without capture of the
    trade's edge minutes. `prices_after`: one point per `[api] price_after_minutes` after
    `closed_at` (empty with `prices_after_cause` when not computed). `overshoot_usd` (per
    share) / `overshoot_r`: highest high after the exit minute within the longest offset,
    minus `exit_price`; null with `overshoot_cause`. Display only, never on the risk path."""

    trade_id: str
    symbol: str
    quantity: Decimal
    entry_price: Decimal
    exit_price: Decimal
    opened_at: datetime
    closed_at: datetime
    exit_reason: str
    stop_price: Decimal | None
    planned_loss_usd: Decimal
    result_gross_usd: Decimal
    stop_confirmed_after_seconds: Decimal | None
    mae_usd: Decimal | None
    mfe_usd: Decimal | None
    entry: EntrySend  # as in `Position`
    entry_cause: str | None
    prices_after: tuple[PriceAfterV1, ...]
    prices_after_cause: str | None
    overshoot_usd: Decimal | None
    overshoot_r: Decimal | None
    overshoot_cause: str | None
    # As in `Trade`: the strategy whose decision opened it, null when not journaled. Always
    # written; the default only spares paths that never show it (the daily-loss check).
    strategy: StrategyId | None = None
    # As in `Trade`: the code version of the run that opened it. Added after version 1 shipped.
    code_version: str | None = _added_later(None)
    # Added after version 1 shipped (2026-11-16): the result after the broker's fees, as the
    # daily loss counts it (the orders' settled cash amounts once all are proven, else gross
    # less recorded fees); null while any filled order's fees are not recorded (every trade
    # closed before fees were recorded).
    result_net_usd: Decimal | None = _added_later(None)

    entry_cause_codes: tuple[ReasonV1, ...] = _reasons_of("entry_cause")
    prices_after_cause_codes: tuple[ReasonV1, ...] = _reasons_of("prices_after_cause")
    overshoot_cause_codes: tuple[ReasonV1, ...] = _reasons_of("overshoot_cause")

class CleanVerdict(StrEnum):
    """Did the broker and the bot's records agree all that New York day (docs/api.md)."""

    CLEAN = "clean"
    NOT_CLEAN = "not_clean"  # `causes` says why, each with its journal rows
    UNKNOWN = "unknown"  # `cause` says why: not recorded, day not over, no day-end record...


class CleanCauseKind(StrEnum):
    RECONCILE_MISMATCH = "reconcile_mismatch"  # a reconcile pass or a fence: records differ
    UNKNOWN_ORDER_OUTCOME = "unknown_order_outcome"  # still unresolved at the day's end
    UNPROTECTED_POSITION = "unprotected_position"  # stop rejected, or no verified stop too long
    SAFETY_EXIT = "safety_exit"  # an exit forced by a safety fault, or an emergency command
    DAY_END_NOT_CLEAN = "day_end_not_clean"  # day-end check: ours left, disagreeing, or open


@dataclass(frozen=True)
class CleanOccurrence:
    """One time a clean-day cause happened (docs/api.md, "Clean day")."""

    at: datetime  # when it began
    ended_at: datetime | None  # when it ended (fence cleared, records agreed); null: not known
    symbol: str | None  # the symbol it is about; null when the journal names none
    text: str  # the bot's own words for it

    text_codes: tuple[ReasonV1, ...] = _reasons_of("text")


@dataclass(frozen=True)
class CleanCause:
    kind: CleanCauseKind
    text: str  # plain words, from the rows
    journal_seqs: tuple[int, ...]  # the journal rows (seq) that prove it, oldest first
    # How many of what the kind is about: orders still unresolved (unknown_order_outcome),
    # trades left open at the day-end check (day_end_not_clean; null when its row does not
    # say), else its occurrences (a fence's stretch once, however many rows show it).
    count: int | None = _added_later(None)

    text_codes: tuple[ReasonV1, ...] = _reasons_of("text")
    symbols: tuple[str, ...] = _added_later(())  # every occurrence's symbol, sorted, once
    first_at: datetime | None = _added_later(None)  # the first occurrence's start
    last_at: datetime | None = _added_later(None)  # the last occurrence's start
    # reconcile_mismatch: seconds of the day the records differed (new entries were held);
    # unprotected_position: seconds of the day a position had no verified stop. Null for the
    # other kinds, and when an occurrence has no known end.
    impact_seconds: int | None = _added_later(None)
    occurrences: tuple[CleanOccurrence, ...] = _added_later(())  # oldest first

@dataclass(frozen=True)
class CleanDay:
    """The clean-day verdict of one New York date, from the journal only (docs/api.md,
    "Clean day"). Never a guess: what the journal does not prove is `unknown`."""

    verdict: CleanVerdict
    cause: str | None  # why `unknown`; null otherwise
    causes: tuple[CleanCause, ...]  # `not_clean`: one per kind of fault; empty otherwise
    reconcile_rows: int  # `reconcile-checked` rows that date
    first_reconcile_at: datetime | None  # the first and last of them
    last_reconcile_at: datetime | None
    day_end_seq: int | None  # the date's `day-end` row, if any

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")
    # Symbols of positions the bot did not open (manual trades, the owner's) held that date:
    # never a cause, shown as a plain line.
    own_symbols: tuple[str, ...] = _added_later(())

class DaySession(StrEnum):
    """What the session calendar says of a New York date (GET /days)."""

    REGULAR = "regular"  # a full trading day
    HALF = "half"  # an early close
    NONE = "none"  # no session: a weekend or a market closure


class DayPart(StrEnum):
    """What the bot has of a New York date (GET /days): an app shows a part of a day only when
    the day lists it. A reader takes a value it does not know as nothing to show."""

    LIVE = "live"  # the present: open positions, bot state, room left, quotes; today only
    EVENTS = "events"  # journal rows of that date: /events
    BARS = "bars"  # captured minutes: /bars
    SCREENERS = "screeners"  # captured screener lists: the first stages of /flow
    SYMBOLS = "symbols"  # recorded discovery passes: /symbols and /movers
    DECISIONS = "decisions"  # the decision file: /watching, /skipped, /decisions, /observers


@dataclass(frozen=True)
class DaySummary:
    """One New York date with records: closed trades, a bot run, or captured market data."""

    day: date
    trades: int
    wins: int
    losses: int
    result_gross_usd: Decimal
    has_bars: bool
    clean: CleanDay
    # Added after version 1 shipped (2026-11-16): the day's result after fees, the sum of its
    # trades' `result_net_usd`; null while any of them is null.
    result_net_usd: Decimal | None = _added_later(None)
    # Added after version 1 shipped (2026-11-28): the date's session from the bot's own session
    # calendar, for the apps' day picker; null when the calendar does not cover the date or
    # cannot be read (the apps keep the row and never guess).
    session: DaySession | None = _added_later(None)
    # Added after version 1 shipped (2026-12-24): the parts of the day the bot has, in the order
    # of DayPart; null only from an older API.
    parts: tuple[DayPart, ...] | None = _added_later(None)


@dataclass(frozen=True)
class DaysV1:
    """GET /days: every New York date with records in this environment, newest first."""

    environment: str
    days: tuple[DaySummary, ...]
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class DayV1:
    """GET /days/<YYYY-MM-DD>: the trades closed that New York date and the symbols with
    captured M1 bars. A date without records answers with empty lists."""

    environment: str
    day: date
    trades: tuple[DayTrade, ...]
    result_gross_usd: Decimal
    bar_symbols: tuple[str, ...]
    # Added after version 1 shipped (2026-11-16): as `DaySummary.result_net_usd`.
    result_net_usd: Decimal | None = _added_later(None)
    # Added after version 1 shipped (2026-12-24): the daily loss limit of the settings version
    # the day's latest closed trade that names one was opened under, never today's; null when none
    # names one, it was not recorded, or it also set a percent of equity (the smaller was in force).
    max_daily_loss_usd: Decimal | None = _added_later(None)
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class BarV1:
    start: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True)
class BarsV1:
    """GET /bars?symbol=&date=: the captured M1 bars of one symbol on one New York date, oldest
    first, one per start time (the last version received when the provider revised a bar)."""

    environment: str
    symbol: str
    day: date
    bars: tuple[BarV1, ...]
    api_version: int = _const(API_VERSION)


class ChartInterval(StrEnum):
    """Candle size of GET /chart."""

    M1 = "1m"
    M5 = "5m"
    M30 = "30m"
    H1 = "1h"
    D1 = "1d"
    W1 = "1w"
    MO1 = "1mo"
    Q1 = "3mo"  # quarterly: calendar quarters from January


class ChartRange(StrEnum):
    """Span of GET /chart: the latest 1 or 5 sessions, or the last 1, 3, 12 or 60 months (each
    before `before` when the query names it)."""

    D1 = "1d"
    D5 = "5d"
    M1 = "1m"
    M3 = "3m"
    Y1 = "1y"
    Y5 = "5y"


class ChartSession(StrEnum):
    """The part of the day an intraday candle lies in, by the session calendar."""

    PRE = "pre"
    REGULAR = "regular"
    AFTER = "after"


@dataclass(frozen=True)
class ChartBarV1:
    """One candle. `start` is the candle's first instant: for 1d/1w/1mo/3mo, 00:00 New York time
    of its first calendar day (the date, the Monday, the 1st). `extended` is true for a pre- or
    post-market candle, decided by the session calendar; always false for 1d/1w/1mo/3mo.
    `session` names that part of the day (pre, regular, after) for 1m/5m/30m/1h candles, so a
    chart can tell the pre-market from the after-hours without a clock; null for 1d/1w/1mo/3mo."""

    start: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    extended: bool
    session: ChartSession | None = _added_later(None)


@dataclass(frozen=True)
class ChartV1:
    """GET /chart?symbol=&interval=&range=: candles of any US stock from market data, oldest
    first. `source` names the provider; `cached_at` is when the oldest data in the answer was
    read from it (the answer's time when nothing was read); `cause` says why `bars` is empty
    (null when it is not).
    `previous_after_candles`: on a 1d range while its session runs, how many after-hours candles
    the session before it had in this interval, so the apps reserve as many slots for today's
    after-hours (mockup v113); null otherwise (added after version 1 shipped).
    `before`: the query's `before` (the answer holds only candles of days before it), null for
    the latest; `next_before`: the `before` of the page just older than this one, so the apps
    scroll back without date math of their own; null when nothing older can be served: a page
    with no candles, an intraday page whose oldest session is the calendar's first, or a daily
    page whose data starts more than [chart] daily_reach_slack_days after its first day. Both
    added after version 1."""

    symbol: str
    interval: ChartInterval
    range: ChartRange
    source: str
    cached_at: datetime
    cause: str | None
    bars: tuple[ChartBarV1, ...]
    previous_after_candles: int | None = _added_later(None)
    before: date | None = _added_later(None)
    next_before: date | None = _added_later(None)
    api_version: int = _const(API_VERSION)

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")


@dataclass(frozen=True)
class ChartWant:
    """One symbol the apps chart and when GET /chart/live last asked for it."""

    symbol: str
    asked_at: datetime


@dataclass(frozen=True)
class ChartWantsV1:
    """The symbols the apps chart now (api/chart_live.py, runtime/chart_live.py): written by the
    API when a symbol joins and at most every `[chart] live_write_seconds` while it is asked for,
    read by the bot, which follows the trades of every symbol asked for within `[chart]
    live_want_seconds`. Never written by the bot."""

    written_at: datetime
    wants: tuple[ChartWant, ...]  # by symbol
    schema_version: int = _const(CHART_LIVE_SCHEMA_VERSION)


@dataclass(frozen=True)
class LiveMinute:
    """One minute of a charted symbol from the bot's stream. `final`: the stream's own minute
    bar (AM) arrived for it; false = folded by the bot from the minute's price-setting trades,
    so it may still change."""

    start: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    final: bool


@dataclass(frozen=True)
class LiveSymbolMinutes:
    """The newest minutes of one charted symbol, oldest first: at most `[chart]
    live_closed_minutes` closed ones and the minute in progress when it has a trade."""

    symbol: str
    minutes: tuple[LiveMinute, ...]


@dataclass(frozen=True)
class ChartLiveV1:
    """The bot's live minutes file (runtime/chart_live.py), rewritten every `[chart]
    live_write_seconds`, empty while nothing is charted (its `written_at` tells the thread runs).
    Written by the bot, never by the API."""

    written_at: datetime
    symbols: tuple[LiveSymbolMinutes, ...]  # by symbol
    schema_version: int = _const(CHART_LIVE_SCHEMA_VERSION)


@dataclass(frozen=True)
class ChartLiveResponseV1:
    """GET /chart/live?symbol=: the newest minutes of one symbol from the bot's stream, to lay
    over GET /chart's 1m candles (which come from Massive's REST, a minute or two behind).
    `closed`: the minutes before `forming`, oldest first, a candle the same start in /chart
    replaced by it. `forming`: the minute in progress (null before its first trade);
    `forming_ends_at`: when it closes, so the apps count down without a clock of their own.
    Candles are placed in their session as /chart's are. A symbol is followed from its first
    read for `[chart] live_want_seconds` after its last."""

    served_at: datetime
    symbol: str
    written_at: datetime
    closed: tuple[ChartBarV1, ...]
    forming: ChartBarV1 | None
    forming_ends_at: datetime
    api_version: int = _const(API_VERSION)

# ---------------------------------------------------------------- settings (read-only)


@dataclass(frozen=True)
class RiskSettings:
    planned_loss_usd: Decimal
    position_notional_cap_usd: Decimal
    max_daily_loss_usd: Decimal
    max_open_positions: int
    max_quote_age_seconds: Decimal
    min_daily_room_usd: Decimal
    # Added after v1 shipped (backlog T11): the loss locks; 0 = that lock is off.
    max_weekly_loss_usd: Decimal | None = _added_later(None)
    stop_out_streak_limit: int | None = _added_later(None)


@dataclass(frozen=True)
class SessionSettings:
    timezone: str
    last_entry_minutes_before_close: int
    flatten_minutes_before_close: int
    half_days_enabled: bool


@dataclass(frozen=True)
class ConfigKeyV1:
    """One key of the configuration file: its value as written (TOML text) and its comment."""

    key: str
    value: str
    comment: str


@dataclass(frozen=True)
class ConfigSectionV1:
    """One table of the configuration file, keys in file order. `name` is the table's dotted
    path as its header is written (`environments.<name>`); "" holds keys before the first
    header. Values are TOML text as tomllib read them; a sub-table is its own section."""

    name: str
    keys: tuple[ConfigKeyV1, ...]


@dataclass(frozen=True)
class ConfigV1:
    """GET /config: the bot's configuration file as it is on disk, read-only (api/configview.py).
    `valid`/`error`: whether it loads now, as the next start would. `changed_since_start`: the
    file is not the one this API loaded (running processes use the old one until restarted)."""

    file: str
    digest: str
    changed_since_start: bool
    valid: bool
    error: str | None
    sections: tuple[ConfigSectionV1, ...]
    api_version: int = _const(API_VERSION)


# ---------------------------------------------------------------- owner settings (S4, read-only)


@dataclass(frozen=True)
class SettingSpecV1:
    """One owner setting of the settings schema (tickr/settings_schema.py and
    config/settings_schema.toml). `owner` is `platform` (config/bot.toml) or a strategy folder;
    `key` is the dotted `table.key` inside that owner's file. `applies` is when a change that
    does not loosen protection takes effect; `loosens` is the direction that loosens it (such a
    change waits for the next session and needs Face ID); `needs_face_id` is true when some
    change of it does. Bounds and step are in the setting's unit; null when it has none."""

    owner: str
    key: str
    kind: SettingKind
    unit: SettingUnit
    group: str
    description_en: str
    description_es: str
    applies: SettingApplies
    loosens: SettingLoosens
    needs_face_id: bool
    requires_retraining: bool
    minimum: Decimal | None
    minimum_inclusive: bool
    maximum: Decimal | None
    step: Decimal | None


@dataclass(frozen=True)
class SettingRuleV1:
    """A rule across two keys of one owner's file: `left` `compare` `right`."""

    owner: str
    name: str
    left: str
    compare: SettingCompare
    right: str
    description_en: str
    description_es: str


@dataclass(frozen=True)
class SettingsSchemaV1:
    """GET /settings/schema: every owner setting and every rule across settings, read-only."""

    settings: tuple[SettingSpecV1, ...]
    rules: tuple[SettingRuleV1, ...]
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class SettingsFileV1:
    """One owner's file as it is on disk now: its path relative to the bot's folder and its
    SHA-256."""

    owner: str
    file: str
    digest: str


@dataclass(frozen=True)
class SettingValueV1:
    """A schema setting's value in its owner's file now, as TOML text; null when the file has
    no such key."""

    owner: str
    key: str
    value: str | None


@dataclass(frozen=True)
class SettingsValuesV1:
    """GET /settings/values: the present value of every schema setting, read from the files on
    disk now (the running bot may still use older ones until it restarts)."""

    files: tuple[SettingsFileV1, ...]
    values: tuple[SettingValueV1, ...]
    # When the bot's next trading day after today's date opens: a change that waits for the next
    # session, made now, works from then. Null when the calendar, the config or the settings
    # history does not say.
    next_day_opens_at: datetime | None = _added_later(None)
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class SettingRefusalV1:
    """Why one key of a draft is refused (settings_schema.Cause)."""

    owner: str
    key: str
    cause: SettingCause
    detail: str


@dataclass(frozen=True)
class SettingChangeV1:
    """What one draft key would do, against the value on disk now: `applies` when it would take
    effect, `needs_face_id` when it loosens protection, `requires_retraining` when it applies
    only with a newly trained model. `changed` false: the draft repeats the present value."""

    owner: str
    key: str
    current: str
    draft: str
    changed: bool
    applies: SettingApplies
    needs_face_id: bool
    requires_retraining: bool


@dataclass(frozen=True)
class SettingsDraftV1:
    """POST /settings/validate: the verdict on a draft. Nothing is written or applied. `valid`
    is true when there is no refusal; `changes` lists every draft key whose value is of the
    setting's kind and has a present value."""

    valid: bool
    refusals: tuple[SettingRefusalV1, ...]
    changes: tuple[SettingChangeV1, ...]
    api_version: int = _const(API_VERSION)


class SettingsDevice(StrEnum):
    """Where a settings change came from, decided by the server from the listener and the
    paired token the request used, never by the request's words."""

    LOCAL = "local"  # the local port (the Mac app, the status page)
    PHONE = "phone"  # the remote port with the phone's paired token
    SIMULATOR = "simulator"  # the remote port with the iOS Simulator's token
    BOT = "bot"  # the bot at its start, writing a pending change whose session has come


class SettingsVersionKind(StrEnum):
    APPLY = "apply"  # POST /settings/apply
    ROLLBACK = "rollback"  # POST /settings/rollback
    PROMOTE = "promote"  # the bot's start wrote pending changes from an earlier session


class SettingsVersionState(StrEnum):
    """Whether a version's file writes landed. A version without file writes is `done` at once."""

    WRITING = "writing"  # recorded, files being written (seen only if the writer stopped)
    DONE = "done"  # every file holds its new digest
    NOT_WRITTEN = "not_written"  # no file changed: the version never applied
    UNKNOWN = "unknown"  # a file holds neither digest (changed by someone else meanwhile)


class SettingChangeState(StrEnum):
    WRITTEN = "written"  # in its owner's file since this version
    PENDING = "pending"  # loosens protection: the bot writes it at its first later start
    PROMOTED = "promoted"  # a pending change the bot wrote (`settled_by` names that version)
    SUPERSEDED = "superseded"  # a pending change a later version replaced or rolled back


@dataclass(frozen=True)
class SettingsVersionChangeV1:
    """One key a version changed: `before` (the file's value then) and `after`, as TOML text.
    `effective_after` (a New York date) is set on a change that waits for the next session: the
    bot writes it at its first start on a later date. `settled_by` names the version that
    promoted or superseded a pending change."""

    owner: str
    key: str
    before: str
    after: str
    applies: SettingApplies
    state: SettingChangeState
    effective_after: date | None
    settled_by: int | None


@dataclass(frozen=True)
class SettingsVersionFileV1:
    """An owner file a version wrote: its SHA-256 before and after."""

    owner: str
    file: str
    digest_before: str
    digest_after: str


@dataclass(frozen=True)
class SettingsVersionV1:
    """One journaled settings change: when, from which device, whether the app said the owner
    confirmed it with Face ID (the server cannot check that itself), and what changed."""

    version: int
    kind: SettingsVersionKind
    at: datetime
    device: SettingsDevice
    biometric_confirmed: bool
    rollback_to: int | None
    state: SettingsVersionState
    files: tuple[SettingsVersionFileV1, ...]
    changes: tuple[SettingsVersionChangeV1, ...]
    # The signed-in device's own name, as the bot's device list has it ("iPhone"). Null for the
    # local port, the simulator, the bot itself and versions journaled before this field.
    device_name: str | None = _added_later(None)


@dataclass(frozen=True)
class SettingsHistoryV1:
    """GET /settings/history, oldest first; also the settings history file on disk."""

    versions: tuple[SettingsVersionV1, ...]
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class SettingsAppliedV1:
    """POST /settings/apply and /settings/rollback: the version just journaled.
    `restart_needed` is true when a change other than a tightening of protection was written to
    a file while the bot may be running: the bot reads those settings at its start, and adopts
    a tightening at its next loop pass."""

    version: SettingsVersionV1
    restart_needed: bool
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class SettingsV1:
    """GET /settings: the numbers from config/bot.toml that clients show (limits, session
    times). Read-only, as the API process loaded them at its start; changing them means editing
    the file and restarting."""

    environment: str
    active_strategy: str
    observers: tuple[str, ...]
    risk: RiskSettings
    session: SessionSettings
    status_stale_seconds: Decimal
    poll_seconds: Decimal
    # Age of the last broker read past which entries are blocked ([orders]
    # broker_read_max_age_seconds) and past which clients show a warning ([api]
    # broker_read_warn_seconds, always below the block age).
    broker_read_max_age_seconds: Decimal
    broker_read_warn_seconds: Decimal
    api_version: int = _const(API_VERSION)
    # Seconds since the stream last delivered any quote (GET /quotes `stream_received_at`, or a
    # quote's `quoted_at` from a bot without it) past which clients show no live price ([api]
    # live_quote_max_age_seconds).
    # Added after v1 shipped (2026-11-17); null from an older API, and then no quote is live.
    live_quote_max_age_seconds: Decimal | None = _added_later(None)
    # Seconds between two client reads of GET /quotes ([api] quotes_poll_seconds). Added after
    # v1 shipped (2026-11-17); null from an older API, which has no /quotes.
    quotes_poll_seconds: Decimal | None = _added_later(None)
    # Seconds after which the bot refuses a command as expired ([api] command_max_age_seconds):
    # how long the apps keep the Idempotency-Key of a send whose answer was lost, since a command
    # queued under it can no longer run after that. The commands of `HELD_KINDS` (entry-stop on,
    # stop-bot) can still run after it; the apps drop their key at the same age, because a second
    # copy only asks for the same hold again. Added after v1 shipped (2026-11-25); null
    # from an older API, and then the apps keep no key.
    command_max_age_seconds: Decimal | None = _added_later(None)
    # Who decides entries: the model and its bundles while `[model] enabled`, else the active
    # strategy's name and version from its strategy.toml, as the API read it at its start; null
    # with `decider_cause` (a code) when that file cannot be read.
    # Added after v1 shipped (2026-11-25); null from an older API.
    decider: DeciderV1 | None = _added_later(None)
    decider_cause: str | None = _added_later(None)
    # When the deciding model bundle was trained (its manifest); null for a strategy, which is
    # written, not trained, and null from an older API.
    decider_trained_at: datetime | None = _added_later(None)


# Settings `decider_cause` when the active strategy's strategy.toml cannot be read.
DECIDER_UNREADABLE = "strategy_file_unreadable"


# ---------------------------------------------------------------- jobs (read-only)


@dataclass(frozen=True)
class LaunchdJobV1:
    """One launchd job on the Mac, as configured in [runtime]: it starts at `local_time` ("HH:MM",
    the Mac's own time zone) on `weekdays` (launchd numbering: 1 = Monday ... 5 = Friday,
    0 and 7 = Sunday). The session calendar still decides whether the day trades."""

    name: str  # preflight, bot, watchdog or nightly-fetch
    local_time: str
    weekdays: tuple[int, ...]


@dataclass(frozen=True)
class ReconcileJobV1:
    """The bot's broker reconciliation, every `interval_seconds` while it runs."""

    interval_seconds: Decimal
    last_at: datetime | None  # the bot's last successful broker read (status freshness)
    next_at: datetime | None  # last_at + interval while the bot is running, else null


@dataclass(frozen=True)
class BackupJobV1:
    """The bot's verified daily database backup, made on its first loop pass of each New York
    date. `last_failed_*` only when a failure is newer than the last backup. `cause`: why
    `last_at` is null."""

    last_at: datetime | None
    last_failed_at: datetime | None
    last_failed_error: str | None  # the error's type name, never its text (it may hold paths)
    cause: str | None

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")

@dataclass(frozen=True)
class SessionTimesV1:
    """Today's New York session and the bot's cutoffs from the calendar and [session]:
    `last_entry_at` and `flatten_at` are those of the day's last enabled trading window (the
    post-market's when it is on). `premarket_open` and `extended_close` (the calendar's extended
    hours) were added after version 1 shipped. So was `first_entry_at`, the first entry of the
    day's first enabled window: before `regular_open` when the pre-market is traded, as
    `flatten_at` is after `regular_close` when the post-market is."""

    day: date
    regular_open: datetime
    last_entry_at: datetime
    flatten_at: datetime
    regular_close: datetime
    premarket_open: datetime
    extended_close: datetime
    first_entry_at: datetime | None = _added_later(None)


class SessionKind(StrEnum):
    """The kind of a regular session in the session calendar."""

    REGULAR = "regular"
    HALF_DAY = "half_day"  # the calendar's early close


@dataclass(frozen=True)
class NextSessionV1:
    """The next regular session that opens after `served_at`, from the session calendar (the one
    the bot and preflight read): display only, for the apps' "Opens in" countdown overnight and
    over weekends and holidays. A half day is listed as one whether or not the bot trades it."""

    day: date
    regular_open: datetime
    regular_close: datetime
    kind: SessionKind


class DayBoundaryKind(StrEnum):
    """Which edge of the bot's trading day `DayBoundaryV1.at` is."""

    OPENS = "opens"  # the bot's trading day starts then (its first enabled window opens)
    CLOSES = "closes"  # the bot's trading day ends then (its last enabled window closes)


@dataclass(frozen=True)
class DayBoundaryV1:
    """The next edge of the bot's trading day after `served_at`: inside the day its end, else
    the start of the next day the bot trades (a half day only with `half_days_enabled`). The
    day is the enabled windows of [session], pre-market to post-market. Display only, for the
    apps' headline countdown: the apps count to `at` and never decide which edge it is."""

    kind: DayBoundaryKind
    at: datetime


@dataclass(frozen=True)
class JournalRowV1:
    """One row of the bot's durable journal. `kind` is the bot's own event name
    (`trade-opened`, `order-intent`, `reconcile-checked` ...); `symbol` when the row's body names
    one. The body itself is not served."""

    seq: int  # the journal's own row number: grows by one per row, never reused
    at: datetime
    kind: str
    symbol: str | None


@dataclass(frozen=True)
class JournalV1:
    """GET /journal: the latest `[api] journal_rows` journal rows, oldest first, from the
    database opened read-only. `last_seq`: the newest row's number ("line #N"), null with
    `cause` when there is no database or it cannot be read."""

    last_seq: int | None
    rows: tuple[JournalRowV1, ...]
    cause: str | None
    api_version: int = _const(API_VERSION)


class DayEventKind(StrEnum):
    """What one event of a day's readable journal (GET /events) says happened. Each comes from
    the bot's own journal rows; the fields an event fills are listed with it."""

    BOT_STARTED = "bot-started"  # the bot started: `subject` "<strategy>@<version>"
    BOT_STOPPED = "bot-stopped"  # the bot stopped: `cause` (finished, interrupted, refused,
    # shutdown-deadline, "stopped (<how>)")
    ENTRY_SENT = "entry-sent"  # an entry was placed: symbol, quantity, price (limit), stop_price
    FILLED = "filled"  # an order filled in full: symbol, leg, quantity, price (average fill)
    ORDER_REFUSED = "order-refused"  # an order was not created or was rejected: symbol, leg,
    # cause (the broker's or our own code)
    STOP_PLACED = "stop-placed"  # the broker took a stop order: symbol, quantity, stop_price
    STOP_MOVED = "stop-moved"  # a stop replace was confirmed, or the bot raised the stop it
    # watches itself (once per trade and minute, the minute's last raise): symbol, stop_price
    EXIT_REQUESTED = "exit-requested"  # the bot asked to close a trade: symbol, cause
    TRADE_CLOSED = "trade-closed"  # a trade ended: symbol, cause (exit reason)
    FENCE_SET = "fence-set"  # new entries blocked: subject (the fence), symbol when one, cause.
    # Not the `unprotected` fence every entry fill sets until its stop is verified: STOP_PLACED
    # says that, and a stop still missing after the limit is the `unprotected-timeout` fence.
    FENCE_CLEARED = "fence-cleared"  # a block lifted: subject, symbol when one, cause (by whom)
    COMMAND_DONE = "command-done"  # an operator command took effect: subject (CommandKind)
    COMMAND_REFUSED = "command-refused"  # an operator command was refused: subject, cause


@dataclass(frozen=True)
class DayEventV1:
    """One event of the day's readable journal; fields its kind does not fill are null."""

    seq: int  # the journal row it comes from
    at: datetime
    kind: DayEventKind
    symbol: str | None
    leg: str | None  # entry, stop or exit
    quantity: Decimal | None
    price: Decimal | None
    stop_price: Decimal | None
    subject: str | None
    cause: str | None

    # The codes of a command's cause (the bot's prose, as GET /status's command records); the
    # other kinds' causes are codes already (an exit reason, how the bot stopped): empty.
    cause_codes: tuple[ReasonV1, ...] = _reasons_of("command_cause")

    @property
    def command_cause(self) -> str | None:
        """`cause` of a command event; None for every other kind."""
        commands = (DayEventKind.COMMAND_DONE, DayEventKind.COMMAND_REFUSED)
        return self.cause if self.kind in commands else None


@dataclass(frozen=True)
class DayEventsV1:
    """GET /events?date=: what the bot did on one New York date, oldest first, read from its
    journal (database opened read-only) with each order's symbol and leg from its own tables.
    Empty with `cause` when there is no database or it cannot be read."""

    day: date
    events: tuple[DayEventV1, ...]
    cause: str | None
    api_version: int = _const(API_VERSION)


class AdvisorRunStatus(StrEnum):
    """What one AI advisor run produced (advisor.run Status)."""

    PROPOSED = "proposed"  # a new strategy version (`changes`, `proposed`)
    IDEA = "idea"  # a new strategy idea only (`idea`): text for a developer, never code
    NO_CHANGE = "no_change"  # `no_change_reason`
    REFUSED = "refused"  # the answer failed the checks: `cause`


class AdvisorMode(StrEnum):
    LIVE = "live"  # evidence from recorded trading days
    BACKTEST = "backtest"  # evidence from the fitting period of a SIMULATED backtest


@dataclass(frozen=True)
class AdvisorChangeV1:
    """One changed strategy.toml value. `now` and `proposed` are the values as text (JSON
    spelling of the TOML value: `0.5`, `true`, `"vwap"`)."""

    section: str
    key: str
    now: str
    proposed: str
    reason: str
    evidence: str


@dataclass(frozen=True)
class AdvisorIdeaV1:
    """A new strategy idea, text for a developer (rule 8: a module is written in a PR)."""

    name: str  # like "pullback-v1"
    hypothesis: str
    entry_rule: str
    exit_rule: str
    filters: str
    evidence: str
    test_plan: str


@dataclass(frozen=True)
class AdvisorStatsV1:
    """SIMULATED backtest numbers of one period, as the backtest report wrote them; null =
    not computed (no trades, or too few for the interval)."""

    trades: int | None
    win_rate_percent: Decimal | None
    mean_r: Decimal | None
    median_r: Decimal | None
    total_r: Decimal | None
    profit_factor: Decimal | None
    mean_r_interval_low: Decimal | None  # bootstrap interval of mean R, resampling days
    mean_r_interval_high: Decimal | None


@dataclass(frozen=True)
class AdvisorJudgeV1:
    """One `python -m tickr.advisor.judge` result: a candidate against the base on the
    hold-out the advisor never saw. Only `holdout` and `base_holdout` are evidence; `fitting` is
    the candidate's fitting period, where it was tuned (shown as no evidence)."""

    candidate: str  # "price-action-v1 v2"
    base: str
    holdout_starts: date
    verdict: HoldoutVerdict
    base_verdict: HoldoutVerdict
    holdout: AdvisorStatsV1 | None
    base_holdout: AdvisorStatsV1 | None
    fitting: AdvisorStatsV1 | None


@dataclass(frozen=True)
class AdvisorDecisionV1:
    verdict: OwnerVerdict
    at: datetime


@dataclass(frozen=True)
class AdvisorRunV1:
    """One advisor run folder (advisor-run-v1 `run.json`, its judge files and the owner's
    decision). Texts are the advisor's own, unchanged. Nothing here is applied."""

    id: str  # the run folder's name: "<UTC time>-<strategy>"
    at: datetime
    mode: AdvisorMode
    status: AdvisorRunStatus
    base: str  # "price-action-v1 v1"
    proposed: str | None  # the new version when `status` is proposed
    model: str
    evidence: str  # what it learned from, one line
    tuned_on: str  # hold-out rule: results on these days prove nothing
    judge_on: str  # where it may be judged
    summary: str
    changes: tuple[AdvisorChangeV1, ...]
    expected_effect: str
    risks: tuple[str, ...]
    no_change_reason: str
    cause: str  # why the answer was refused, "" otherwise
    idea: AdvisorIdeaV1 | None
    judges: tuple[AdvisorJudgeV1, ...]  # by candidate name
    decision: AdvisorDecisionV1 | None  # null = awaiting the owner's review

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause", ADVISOR_REFUSED)

@dataclass(frozen=True)
class AdvisorUnreadableV1:
    """A run folder GET /advisor could not read (refused, never guessed): one cause."""

    id: str
    cause: str

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")


@dataclass(frozen=True)
class AdvisorRunsV1:
    """GET /advisor: the newest `[api] advisor_runs` advisor run folders, newest first, read
    from `[advisor] proposals_dir`. `awaiting_review`: runs (all of them, not only the listed)
    with status proposed or idea and no owner decision, for the Overview tag. Every number is
    SIMULATED. `cause` when the folder does not exist yet."""

    runs: tuple[AdvisorRunV1, ...]
    unreadable: tuple[AdvisorUnreadableV1, ...]
    awaiting_review: int
    cause: str | None
    api_version: int = _const(API_VERSION)

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")

@dataclass(frozen=True)
class NightlyFetchJobV1:
    """The nightly backtest-data refresh's last outcome (its `nightly.json`): `finished_at`;
    `last_day`, where the Lab's data now ends; `new_sessions` added that night (0 = already up to
    date); `cause` when it was refused or stopped: steps finished before that are kept, and
    `last_day` and `new_sessions` say how far the data got (null and 0 when it stays as it was).
    All null with `cause` when it never ran or its file cannot be read."""

    finished_at: datetime | None
    last_day: date | None
    new_sessions: int | None
    cause: str | None

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause", NIGHTLY_REFUSED)

@dataclass(frozen=True)
class JobsV1:
    """GET /jobs: when the bot's scheduled work last ran and runs next, for the Settings jobs
    strip. Read-only: from the status file, the database (read-only), config and calendar.
    `bot_state` and `bot_started_at` are null without a valid status file; `session` is null
    with `session_cause` when today has no session the bot trades; `next_session` is the next
    regular session that opens after `served_at`."""

    served_at: datetime
    bot_state: BotState | None
    status_stale: bool
    bot_started_at: datetime | None
    reconcile: ReconcileJobV1
    backup: BackupJobV1
    launchd: tuple[LaunchdJobV1, ...]
    session: SessionTimesV1 | None
    session_cause: str | None
    nightly_fetch: NightlyFetchJobV1
    api_version: int = _const(API_VERSION)

    session_cause_codes: tuple[ReasonV1, ...] = _reasons_of("session_cause")
    # The next regular session after `served_at`; null with `next_session_cause` when the
    # calendar cannot answer (not covered, invalid, none within [api] next_session_search_days).
    next_session: NextSessionV1 | None = _added_later(None)
    next_session_cause: str | None = _added_later(None)
    next_session_cause_codes: tuple[ReasonV1, ...] = _reasons_of("next_session_cause")
    # The next edge of the bot's trading day; null with `day_boundary_cause` when the calendar
    # cannot answer (not covered, invalid, none within [api] next_session_search_days).
    day_boundary: DayBoundaryV1 | None = _added_later(None)
    day_boundary_cause: str | None = _added_later(None)
    day_boundary_cause_codes: tuple[ReasonV1, ...] = _reasons_of("day_boundary_cause")

# ---------------------------------------------------------------- system (read-only)


class LinkState(StrEnum):
    """How old the bot's last successful broker read is, against [api] broker_read_warn_seconds
    and [orders] broker_read_max_age_seconds."""

    FRESH = "fresh"  # younger than the warning age
    AGING = "aging"  # past the warning age, entries still allowed
    STALE = "stale"  # past the block age: the bot blocks new entries
    UNKNOWN = "unknown"  # no status file, or no broker read recorded in it


@dataclass(frozen=True)
class BrokerLinkV1:
    """The bot's links as its status reports them: its last successful broker read (Webull)
    and the health of the market-data stream (Massive). `stream` and `last_read_at` are null
    without a status file; `cause` says why `state` is unknown."""

    last_read_at: datetime | None
    warn_seconds: Decimal
    max_age_seconds: Decimal
    state: LinkState
    stream: StreamHealth | None
    cause: str | None

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")


class PreflightOutcome(StrEnum):
    READY = "ready"  # every check passed
    FAILED = "failed"  # a check failed: `cause` names the first
    CONFIG_INVALID = "config-invalid"
    NO_SESSION = "no-session"  # no session that day: not a failure


class PreflightJobName(StrEnum):
    PREFLIGHT = "preflight"  # the morning preflight job ([runtime] preflight_start_local)
    BOT_START = "bot-start"  # the bot job's own preflight before it starts the bot


@dataclass(frozen=True)
class PreflightCheckV1:
    """One preflight check: `name` is a check code (docs/api.md, "GET /system"), `cause` the
    cause code of a failed check (null when it passed)."""

    name: str
    passed: bool
    cause: str | None


@dataclass(frozen=True)
class MorningCheckV1:
    """The latest preflight, from its record file ([runtime] preflight_result_file). `day` is
    the New York date it ran on; `blocks_start`: the bot does not start on this result (a
    refused strategy alone does not block). `cause` is the first failed check's cause code."""

    job: PreflightJobName
    started_at: datetime
    finished_at: datetime
    day: date
    outcome: PreflightOutcome
    blocks_start: bool
    cause: str | None
    checks: tuple[PreflightCheckV1, ...]


class TrainingState(StrEnum):
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"  # stopped without a model: `cause` says why


@dataclass(frozen=True)
class TrainingV1:
    """The model training job's own progress file (training-progress-v1): `job` is the name the
    job gives itself (shown as written), `done` of `total` steps, when it started and last
    wrote."""

    job: str
    state: TrainingState
    done: int
    total: int
    started_at: datetime
    updated_at: datetime
    cause: str | None

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")


class ModelState(StrEnum):
    OFF = "off"  # [model] enabled = false: nothing is loaded, the strategy decides
    NOT_LOADED = "not_loaded"  # enabled, no bundle loaded yet (sent once the bot records loads)
    REFUSED = "refused"  # enabled, the load was refused: `cause` is the ModelRefused cause


# Model `cause` while `[model] enabled` is true: the bot records no bundle load the API could
# read yet, so the API does not know the state (rule 7: null with a cause, never a guess).
MODEL_LOAD_NOT_RECORDED = "model_load_not_recorded"


@dataclass(frozen=True)
class ModelV1:
    """The trained model as GET /system sees it (docs/api.md). `enabled` and `bundle` are the
    API's config (`[model]`, `bundle` null when none is chosen); `state` null with `cause` when
    the API cannot know it."""

    enabled: bool
    bundle: str | None
    state: ModelState | None
    cause: str | None


@dataclass(frozen=True)
class SystemV1:
    """GET /system: the System card: the broker and stream links, the latest preflight, model
    training. Each part null with its cause when its source is missing or unreadable. `bot_state`
    and `status_stale` as in GET /jobs."""

    served_at: datetime
    bot_state: BotState | None
    status_stale: bool
    broker_link: BrokerLinkV1
    morning_check: MorningCheckV1 | None
    morning_check_cause: str | None
    training: TrainingV1 | None
    training_cause: str | None
    host: None  # no machine services are reported; the key stays for apps that require it
    host_cause: str | None
    api_version: int = _const(API_VERSION)
    # The trained model's switch and state. Added after v1 shipped (2026-11-25); null from an
    # older API.
    model: ModelV1 | None = _added_later(None)

    morning_check_cause_codes: tuple[ReasonV1, ...] = _reasons_of("morning_check_cause")
    training_cause_codes: tuple[ReasonV1, ...] = _reasons_of("training_cause")
    host_cause_codes: tuple[ReasonV1, ...] = _reasons_of("host_cause")

# ---------------------------------------------------------------- readiness


class ReadinessState(StrEnum):
    PASS = "pass"  # proven done
    FAIL = "fail"  # proven not done
    UNKNOWN = "unknown"  # not proven either way: `cause` says why


class ReadinessCode(StrEnum):
    """A readiness check, in the fixed order GET /readiness lists them (docs/api.md)."""

    CLEAN_DAYS = "clean_days"  # clean days of the loaded environment against [api]
    PREFLIGHT = "preflight"  # today's preflight of the loaded environment
    UNATTENDED_SAFEGUARD = "unattended_safeguard"  # the watchdog job started today
    KEYS = "keys"  # the environment's credential variables are set (names only)
    TRADING_ENABLED = "trading_enabled"  # [environments.<name>] trading_enabled
    AUTHORIZATION = "authorization"  # the owner authorization record is valid


@dataclass(frozen=True)
class ReadinessCheckV1:
    """One readiness check of one environment. `value` is what was measured, as plain text
    ("3 / 5", a New York date), null when nothing was. `cause` is English detail, null on
    `pass`; clients translate by `code` and `state`."""

    code: ReadinessCode
    environment: str
    state: ReadinessState
    value: str | None
    cause: str | None


@dataclass(frozen=True)
class AuthorizationRecordV1:
    """An environment's owner authorization file, field by field. Never its `statement`.
    `valid`/`cause`/`code`/`params` are the trading gate's own authorization check
    (`trading_gate.code` codes); the other fields only show what the file says."""

    file: str  # relative to the repo root; "" when none is configured
    present: bool
    environment: str | None  # as the file says; null when absent or unreadable
    approved_on: str | None
    digest_matches: bool | None  # its config_digest equals `config_digest`; null when absent
    valid: bool
    cause: str
    code: str
    params: Params


@dataclass(frozen=True)
class EnvironmentReadinessV1:
    """One `[environments.<name>]` section, evaluated without switching to it."""

    name: str
    loaded: bool  # the environment this API process loaded
    trading_enabled: bool
    requires_owner_authorization: bool
    # The app key, app secret and account variables are all set: in this process, or, as the API
    # job holds none, in today's preflight by its record; null when none has said today.
    keys_present: bool | None
    gate: Gate  # trading_gate() as if this environment were loaded
    authorization: AuthorizationRecordV1 | None  # null when it requires none


@dataclass(frozen=True)
class ReadinessV1:
    """GET /readiness: the readiness view, read-only. Informs only: the single barrier stays
    `trading_gate()`; nothing here writes the config or the authorization file."""

    served_at: datetime
    environment: str  # the environment the API process loaded
    config_digest: str  # what an authorization record must carry (a hash, not a secret)
    gate: Gate  # trading_gate() of the loaded environment, as status.trading_gate
    environments: tuple[EnvironmentReadinessV1, ...]  # config order
    checklist: tuple[ReadinessCheckV1, ...]
    api_version: int = _const(API_VERSION)


# ---------------------------------------------------------------- alerts (notification settings)


class AlertChannel(StrEnum):
    """An owner-facing alert channel the routing switches (runtime/alert_routing.py)."""

    TELEGRAM = "telegram"  # a Telegram message: works on the server and away from the desk
    PUSH = "push"  # the apps' push through APNs, to every device that registered a token


class AlertGroup(StrEnum):
    """How the apps group alert kinds."""

    CRITICAL = "critical"  # needs the owner now: locked on every channel
    TRADING = "trading"  # the day's trading or money, nothing at risk
    DAY = "day"  # the machine and the bot's own housekeeping
    LAB = "lab"  # research and the advisor (no such alert kind yet)


class AlertChannelCause(StrEnum):
    """Why a channel is not known to work on this machine."""

    NO_PREFLIGHT = "no-preflight"  # no preflight record yet
    PREFLIGHT_UNREADABLE = "preflight-unreadable"  # the record cannot be read
    CHECK_FAILED = "check-failed"  # the latest preflight's alert-telegram or alert-push check
    NOT_BUILT = "not-built"  # no delivery in the bot yet (none today; push was until APNs)
    NOT_CONFIGURED = "not-configured"  # the owner has not set its variable names in bot.toml


@dataclass(frozen=True)
class AlertChannelV1:
    """One channel: `configured` from the latest preflight's checks (null `cause` when true)."""

    channel: AlertChannel
    configured: bool
    cause: AlertChannelCause | None


@dataclass(frozen=True)
class AlertRoutesV1:
    """Whether one kind goes to each channel (a locked kind: true everywhere)."""

    telegram: bool
    push: bool


@dataclass(frozen=True)
class AlertKindV1:
    """One alert kind (`runtime/alerts.py` AlertKind value) and where it goes. `locked`: it
    needs the owner now and cannot be turned off (PUT /alerts/routing answers 409)."""

    kind: str
    group: AlertGroup
    locked: bool
    channels: AlertRoutesV1


@dataclass(frozen=True)
class AlertsV1:
    """GET /alerts and PUT /alerts/routing: the notification settings. `routing_cause` is set
    when the routing file cannot be used: then every kind goes to every channel and writes are
    refused until the file is deleted."""

    channels: tuple[AlertChannelV1, ...]
    kinds: tuple[AlertKindV1, ...]
    routing_cause: str | None
    api_version: int = _const(API_VERSION)

class PushPlatform(StrEnum):
    IOS = "ios"
    MACOS = "macos"


class PushTokenKind(StrEnum):
    """What an APNs token is for (Apple's token types); one stored per device and kind."""

    ALERT = "alert"  # the device token: alert pushes
    ACTIVITY_START = "activity_start"  # a Live Activity push-to-start token (planned sender)
    ACTIVITY_UPDATE = "activity_update"  # one Live Activity's update token (planned sender)


@dataclass(frozen=True)
class PushTokenV1:
    """POST and DELETE /push-token: this device's push registration of `kind` now.
    `registered` false (after DELETE) has every key but `kind` null. The token itself is never
    echoed."""

    registered: bool
    kind: PushTokenKind
    environment: str | None  # the build's aps-environment: a key of [alerts] apns_hosts
    bundle_id: str | None
    platform: PushPlatform | None
    registered_at: datetime | None
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class AppSupportV1:
    """GET /app-support: the oldest app build (CFBundleVersion) per platform this bot serves;
    0 = no minimum. A lower build's requests get 409 `app_update_required`."""

    min_build_ios: int
    min_build_macos: int
    api_version: int = _const(API_VERSION)

# ---------------------------------------------------------------- live activity


class LiveActivityState(StrEnum):
    OPEN = "open"
    PAUSED = "paused"  # entries blocked by something that needs the owner (`EntryBlock.attention`)
    ALARM = "alarm"  # a stop not confirmed while the bot alerts it, or the bot silent
    FLAT = "flat"  # nothing open: the activity ends


class SilentStops(StrEnum):
    """A silent bot's footnote on the Live Activity."""

    BROKER = "broker"  # every position has a verified broker stop, in the regular session
    NONE = "none"  # nothing protects: a stop the bot watches, one not verified, or broker
    # stops outside the regular session, where they do not act


@dataclass(frozen=True)
class LiveActivityPositionV1:
    """One open position's row of the Live Activity."""

    symbol: str
    last: Decimal | None  # the live bid, else the broker's last price; null while neither is read
    stop: Decimal | None  # the protective stop's price; null while it has none
    target: Decimal | None  # null: the bot has no profit target yet (backlog T13)
    unrealized_cents: int | None  # at the live bid, else the broker's; null while neither is read
    # true only while the broker shows this stop working (StopState.VERIFIED); the silent bot's
    # footnote promises broker stops only when every row's is true
    stop_verified: bool = False
    # true while the bot itself watches this stop (StopState.WATCHED): a silent bot then
    # protects nothing, whatever the time. Added after version 1 shipped.
    stop_watched: bool = _added_later(False)


@dataclass(frozen=True)
class LiveActivityContentV1:
    """The Live Activity's content-state, field for field as the iOS app decodes it (pushed over
    APNs by runtime.live_activity, and served by GET /live-activity)."""

    state: LiveActivityState
    day_pnl_cents: int  # the day's result as the apps show it: net of fees, gross until known
    positions: tuple[LiveActivityPositionV1, ...]
    stops_confirmed_at: int | None  # unix seconds of the last broker read with every stop verified
    reason_code: str | None  # paused: the entry block's cause; alarm: the fence's reason code
    # or bot_silent; open: bot_answering on the first update after a silence
    alarm_symbol: str | None  # alarm: the position whose stop is not confirmed
    status_at: int | None = None  # unix seconds the bot wrote the last status read fresh
    # bot_silent only: what still protects the positions while the bot is silent, decided by
    # the watchdog when it pushes (again when the regular session opens or closes); null
    # otherwise. Added after version 1 shipped.
    silent_stops: SilentStops | None = _added_later(None)
    # Unix seconds this content was pushed (start, update or keep-alive), and when the next push
    # is due at the latest (pushed_at + [live_activity] keepalive_seconds), so the app can count
    # down to it; null when no push is due (keep-alives off, the silent alarm, the end) and in
    # content no push has carried yet. Added after version 1 shipped.
    pushed_at: int | None = _added_later(None)
    refresh_at: int | None = _added_later(None)

    def jsonable(self) -> dict[str, Any]:
        return to_jsonable(self)


@dataclass(frozen=True)
class LiveActivityV1:
    """GET /live-activity: the Live Activity the watchdog last pushed, so the iPhone app can show
    the same card at once when it has none (swiped away, or ended by a reinstall). `content` is
    the last content-state pushed while an activity is live; null when none is live.
    `channels`: the APNs broadcast channel the live activity listens on, by APNs environment (the
    app build's aps-environment), so a card the app starts itself listens on the same one; empty
    when none is live or it listens on none (its pushes then go to its update token)."""

    active: bool
    content: LiveActivityContentV1 | None
    channels: dict[str, str] = field(default_factory=dict, metadata={ADDED_AFTER_V1: True})
    api_version: int = _const(API_VERSION)


# ---------------------------------------------------------------- lab replay


class LabReplayState(StrEnum):
    IDLE = "idle"  # no run yet
    RUNNING = "running"
    DONE = "done"  # finished with a report
    FAILED = "failed"  # finished without a report: `cause` says why


@dataclass(frozen=True)
class LabReplaySummaryV1:
    """The run's SIMULATED report (backtest report.json), only the numbers the Lab shows.
    Every signal: `trades` ... `max_drawdown_r`, the mean R interval resampling whole days
    (null when too few days). Bot limits: what the bot could have taken under its risk checks.
    Null numbers mean no trades to compute them from."""

    first_day: date  # the replayed window: the last `sessions` sessions of the fetched data
    last_day: date
    sessions: int
    sessions_without_replayed_days: int  # no gainer that day, or incomplete fetched data
    replayed_symbol_days: int
    trades: int
    win_rate_percent: Decimal | None
    mean_r: Decimal | None
    total_r: Decimal | None
    profit_factor: Decimal | None
    mean_r_interval_low: Decimal | None
    mean_r_interval_high: Decimal | None
    confidence_percent: Decimal
    max_drawdown_r: Decimal | None
    bot_trades: int
    bot_total_usd: Decimal
    bot_max_drawdown_usd: Decimal | None


class LabVersionRole(StrEnum):
    ACTIVE = "active"  # [strategy] active: the version that trades
    OBSERVER = "observer"  # listed in [strategy] observers: decides live, never trades
    CANDIDATE = "candidate"  # any other folder under strategies/


@dataclass(frozen=True)
class LabVersionV1:
    """A strategy folder the Lab may replay. `strategy`/`version` as its strategy.toml says;
    `cause` (null when it can be replayed): its file is unreadable or no module builds it."""

    folder: str
    strategy: str | None
    version: str | None
    role: LabVersionRole
    cause: str | None

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")


@dataclass(frozen=True)
class LabReplayLegV1:
    """The second version of a comparison, replayed after the first over the same window."""

    folder: str
    strategy: str
    version: str
    state: LabReplayState
    cause: str | None
    summary: LabReplaySummaryV1 | None

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")


@dataclass(frozen=True)
class LabReplayV1:
    """GET and POST /lab/replay: the Lab's SIMULATED replay of a strategy version (the active
    one unless asked) over the last sessions of the already fetched backtest data, or over one
    of its days (it never fetches), optionally compared with a second version. One run at a
    time; only the latest is kept. `summary` when `state` is done; `cause` when failed.
    `versions` and `days` are what a run may ask for; `available_at`: while
    `[api] lab_replay_outside_session_only` refuses a start in the bot's trading day, its
    extended close (when a start is allowed again), null when the session rule allows one now."""

    state: LabReplayState
    run_id: str | None
    strategy: str | None
    version: str | None
    sessions: int  # [api] lab_replay_sessions asked for (1 for one day)
    started_at: datetime | None
    finished_at: datetime | None
    cause: str | None
    summary: LabReplaySummaryV1 | None
    folder: str | None = _added_later(None)  # strategies/<folder> replayed
    day: date | None = _added_later(None)  # the one day replayed; null: the last sessions
    compare: LabReplayLegV1 | None = _added_later(None)
    versions: tuple[LabVersionV1, ...] = _added_later(())
    days: tuple[date, ...] = _added_later(())  # pool days of the last sessions, newest first
    available_at: datetime | None = _added_later(None)
    api_version: int = _const(API_VERSION)

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")


# ---------------------------------------------------------------- history simulation (simulated)


class SimulationRuleGroup(StrEnum):
    ENTRY = "entry"  # all that are on must hold on one finished minute
    EXIT = "exit"  # the first that comes true sells
    MONEY = "money"


class SimulationUnit(StrEnum):
    USD = "usd"
    PERCENT = "percent"
    TIMES = "times"
    MINUTES = "minutes"  # whole
    COUNT = "count"  # whole
    TIME = "time"  # New York "HH:MM"
    FLAG = "flag"  # on or off: the value is "true"


@dataclass(frozen=True)
class SimulationRuleV1:
    """One rule that is on. `value` in the unit of its limit: a number in plain digits, a New York
    time "HH:MM", or "true"."""

    group: SimulationRuleGroup
    rule: str
    value: str


@dataclass(frozen=True)
class SimulationLimitV1:
    """What one rule accepts, in the order the apps list them. `low`, `high` and `start` (the value
    it gets when switched on) are written like `SimulationRuleV1.value`, `step` is a number
    (minutes for a time); all four are null for a flag. `optional`: it can be off."""

    group: SimulationRuleGroup
    rule: str
    unit: SimulationUnit
    optional: bool
    low: str | None
    high: str | None
    step: str | None
    start: str | None


@dataclass(frozen=True)
class SimulationSetV1:
    """A set of rules. A built-in one never changes. `rules` is null when a saved set no longer
    fits the limits: it can be deleted, not run."""

    id: str
    title: str
    about: str
    built_in: bool
    from_ai: bool
    saved_at: datetime | None
    rules: tuple[SimulationRuleV1, ...] | None


@dataclass(frozen=True)
class SimulationHistoryDayV1:
    """A past session of the whole market. `stocks`: how many of it the simulation holds."""

    day: date
    rose: int
    fell: int
    stocks: int


@dataclass(frozen=True)
class SimulationV1:
    """GET /simulation: what can be simulated. `available_at`: while the bot's trading day refuses
    a new calculation, its extended close; null when one may start now."""

    days: tuple[SimulationHistoryDayV1, ...]  # oldest first; empty: no history on this server
    limits: tuple[SimulationLimitV1, ...]
    sets: tuple[SimulationSetV1, ...]  # built-in first, then saved, oldest first
    available_at: datetime | None
    api_version: int = _const(API_VERSION)


class SimulationRunState(StrEnum):
    IDLE = "idle"  # days are missing and nothing calculates them
    RUNNING = "running"
    DONE = "done"  # every day of the range has a result
    FAILED = "failed"  # `cause` says why


class SimulationExit(StrEnum):
    STOP = "stop"
    TRAIL = "trail"
    TARGET = "target"
    BELOW_VWAP = "below_vwap"
    TREND_DOWN = "trend_down"
    AFTER_MINUTES = "after_minutes"
    FLAT_TIME = "flat_time"
    LAST_TRADE = "last_trade"  # the stock did not trade again that day


@dataclass(frozen=True)
class SimulationSummaryV1:
    """SIMULATED totals. `slippage_usd` is already taken from `net_usd`; spread and fees are not
    counted. `gained_usd` and `lost_usd` are both zero or above."""

    days: int
    days_in_plus: int
    buys: int
    won: int
    net_usd: Decimal
    gained_usd: Decimal
    lost_usd: Decimal
    slippage_usd: Decimal
    deepest_fall_usd: Decimal
    without_best_usd: Decimal  # without the `best_left_out` best trades
    best_left_out: int


@dataclass(frozen=True)
class SimulationRunDayV1:
    day: date
    buys: int
    net_usd: Decimal


@dataclass(frozen=True)
class SimulationExitTotalV1:
    exit: SimulationExit
    trades: int
    net_usd: Decimal


@dataclass(frozen=True)
class SimulationPointV1:
    at: datetime
    total_usd: Decimal


@dataclass(frozen=True)
class SimulationRunV1:
    """POST and GET /simulation/run: one set of rules over a range of days, SIMULATED. `key` names
    the rules in the other routes. While `state` is not done, everything below `cause` covers the
    days counted so far."""

    key: str
    rules: tuple[SimulationRuleV1, ...]
    first_day: date
    last_day: date
    state: SimulationRunState
    days_total: int
    days_done: int
    available_at: datetime | None  # as in simulation-v1
    cause: str | None
    summary: SimulationSummaryV1
    days: tuple[SimulationRunDayV1, ...]
    exits: tuple[SimulationExitTotalV1, ...]
    closed_up_usd: Decimal  # result of the trades in stocks that closed the day higher
    closed_down_usd: Decimal
    curve: tuple[SimulationPointV1, ...]  # running total, one point a trade or a day
    api_version: int = _const(API_VERSION)

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")


@dataclass(frozen=True)
class SimulationStopV1:
    since: datetime
    price: Decimal


@dataclass(frozen=True)
class SimulationTradeV1:
    """One SIMULATED trade. `signal_at`: the minute on which all entry rules held; the buy is at
    the stock's next trade. `stops`: the stop price by change, for the chart; empty in lists of
    several days. `highest_price`: from the buy until everything is sold, sold before or not."""

    day: date
    symbol: str
    signal_at: datetime
    bought_at: datetime
    buy_price: Decimal
    shares: int
    sold_at: datetime
    sell_price: Decimal
    exit: SimulationExit
    net_usd: Decimal
    slippage_usd: Decimal
    change_percent: Decimal  # the stock's day
    highest_price: Decimal
    stops: tuple[SimulationStopV1, ...]


class SimulationOrder(StrEnum):
    TIME = "time"
    BEST = "best"
    WORST = "worst"


@dataclass(frozen=True)
class SimulationTradesV1:
    """GET /simulation/trades. `total`: how many the range has; `trades`: the first of them in
    `order`, at most `limit`."""

    key: str
    first_day: date
    last_day: date
    order: SimulationOrder
    total: int
    trades: tuple[SimulationTradeV1, ...]
    api_version: int = _const(API_VERSION)


class SimulationRefusal(StrEnum):
    """Why a buy did not happen although every entry rule held."""

    POSITIONS = "positions"
    DAY_LOSS = "day_loss"
    SIZE = "size"  # one share costs more than the money for one position
    CASH = "cash"
    THIN = "thin"  # too little volume for one share
    LATE = "late"  # no trade soon after the signal


@dataclass(frozen=True)
class SimulationStockRowV1:
    """One stock of a day. `line`: evenly spaced closes of the whole day. With rules: `net_usd` of
    its trades (null without one) and `refusal` when a buy was signalled and did not happen."""

    symbol: str
    change_percent: Decimal
    close: Decimal
    line: tuple[Decimal, ...]
    buys: int
    net_usd: Decimal | None
    refusal: SimulationRefusal | None


@dataclass(frozen=True)
class SimulationDayV1:
    """GET /simulation/day: the gainers and losers of a past day, biggest rise first. `counted`:
    the rules named by `key` have a result for it (false without `key`)."""

    day: date
    key: str | None
    counted: bool
    rose: int
    fell: int
    stocks: tuple[SimulationStockRowV1, ...]
    trades: tuple[SimulationTradeV1, ...]
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class SimulationCheckV1:
    """One entry rule on one minute: what it measured and what it asked for, null when it could
    not be judged yet."""

    rule: str
    holds: bool
    value: Decimal | None
    limit: Decimal | None


@dataclass(frozen=True)
class SimulationMomentV1:
    """The entry rules on one minute: a trade's signal, or for a stock never bought the minute a
    buy was refused or came closest."""

    at: datetime
    refusal: SimulationRefusal | None
    checks: tuple[SimulationCheckV1, ...]


@dataclass(frozen=True)
class SimulationSpanV1:
    """Traded minutes in a row: from the start of the first to the end of the last."""

    since: datetime
    until: datetime


@dataclass(frozen=True)
class SimulationSignalV1:
    """When one entry rule held on this stock. `used`: it is one of the rules named by `key`;
    otherwise it is judged by `value`, its limit's `start`. `value` is null for a flag."""

    rule: str
    used: bool
    value: str | None
    spans: tuple[SimulationSpanV1, ...]


@dataclass(frozen=True)
class SimulationStockV1:
    """GET /simulation/stock: one stock's past day for the chart. The lines have one value a bar.
    `moments`: one per trade in the order of `trades`; for a stock never bought one, or none when
    it did not trade in the buying hours. Both are empty without `key` or its result. `signals`:
    every entry rule that is judged by the minute, in the order of the limits."""

    day: date
    symbol: str
    key: str | None
    counted: bool
    previous_close: Decimal
    close: Decimal
    change_percent: Decimal
    bars: tuple[ChartBarV1, ...]
    vwap: tuple[Decimal, ...]
    fast_average: tuple[Decimal, ...]
    slow_average: tuple[Decimal, ...]
    trades: tuple[SimulationTradeV1, ...]
    moments: tuple[SimulationMomentV1, ...]
    signals: tuple[SimulationSignalV1, ...]
    api_version: int = _const(API_VERSION)


# ---------------------------------------------------------------- trade what-if (simulated)


@dataclass(frozen=True)
class TradeWhatIfTradeV1:
    """One trade the other version would have made that day, SIMULATED. `signal_at`: its
    decision bar's start. R per share; `quantity` and `result_gross_usd` only when the version
    chose a quantity."""

    signal_at: datetime
    opened_at: datetime
    entry_price: Decimal
    stop: Decimal
    closed_at: datetime
    exit_price: Decimal
    exit_reason: ExitReason
    result_r: Decimal
    quantity: Decimal | None
    result_gross_usd: Decimal | None


@dataclass(frozen=True)
class TradeWhatIfSignalsV1:
    """What the simulation did with each ENTER of the version that day."""

    filled: int
    missed: int  # the price never came into the entry window
    rejected: int  # live admission would refuse it on time alone
    ignored: int  # a simulated position of the symbol was already open


@dataclass(frozen=True)
class TradeWhatIfV1:
    """GET /trades/whatif: strategy folder `folder` replayed on `symbol`'s captured bars of
    `day`, SIMULATED. Null numbers and no trades with `cause` when it could not be computed.
    `result_gross_usd` is null when a trade has no quantity."""

    day: date
    symbol: str
    folder: str
    strategy: str | None
    version: str | None
    signals: TradeWhatIfSignalsV1 | None
    trades: tuple[TradeWhatIfTradeV1, ...]
    result_r: Decimal | None
    result_gross_usd: Decimal | None
    cause: str | None
    api_version: int = _const(API_VERSION)

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")


# ---------------------------------------------------------------- explain (read-only)


@dataclass(frozen=True)
class CheckV1:
    """One rule the strategy evaluated: `measured` `operator` `threshold`. Yes/no rules have
    operator "is" and null measured and threshold. `against_trigger`: the rule is one the
    strategies record as a price measured against their setup's trigger (`TRIGGER_RULES`), so
    measured and threshold are prices and the threshold is the trigger; set from the rule's
    identity, never from the values."""

    rule: str
    measured: Decimal | None
    operator: str
    threshold: Decimal | None
    passed: bool
    note: str
    against_trigger: bool = _added_later(False)


@dataclass(frozen=True)
class ExplainV1:
    """GET /explain?symbol=: the latest decision of the active strategy recorded today for
    one symbol, with every check in the order evaluated, as the decision file holds it."""

    environment: str
    day: date
    symbol: str
    decided_at: datetime
    bar_start: datetime
    strategy: str
    version: str
    verdict: Verdict
    setup: str | None
    admission: Admission
    refusal_cause: str | None
    first_failed_check: str | None
    checks: tuple[CheckV1, ...]
    api_version: int = _const(API_VERSION)
    # Who decided, from `strategy` and `version`. Added after version 1 shipped.
    decider: DeciderV1 | None = _derived(_decider_of_names)


# Rules the strategies record as a price measured against their setup's trigger, the
# threshold being the trigger itself (strategy/price_action_v1.py, reused by v2 and v3):
# the quote's ask, and the breakout bar's close. Known by name: a check's values never say
# what it measures.
TRIGGER_RULES = frozenset({"ask_above_trigger", "breakout_close_above_trigger"})


def check_v1(c: Check) -> CheckV1:
    """The explain-v1 check shape, shared by every document that shows checks."""
    return CheckV1(c.rule, c.measured, c.operator, c.threshold, c.passed, c.note,
                   c.rule in TRIGGER_RULES)


def checks_of(decision: Decision, places: int | None = None) -> tuple[CheckV1, ...]:
    """Every check of `decision`; with `places`, each rounded by `shown_check` (the API);
    without, as recorded (the CLI's explain)."""
    if places is None:
        return tuple(check_v1(c) for c in decision.checks)
    return tuple(shown_check(c, places) for c in decision.checks)


def explain(environment: str, day: date, record: DecisionRecord,
            places: int | None = None) -> ExplainV1:
    d = record.decision
    checks = checks_of(d, places)
    return ExplainV1(
        environment=environment, day=day, symbol=d.symbol, decided_at=record.time,
        bar_start=record.bar_start, strategy=d.strategy, version=d.version, verdict=d.verdict,
        setup=d.setup, admission=record.admission, refusal_cause=record.refusal_cause,
        first_failed_check=d.decisive.rule if d.decisive else None, checks=checks)


# ---------------------------------------------------------------- recorded decisions (read-only)


# `action` is the recorded Verdict, the same enum and values as explain-v1 `verdict`.


@dataclass(frozen=True)
class ObserverDecisionV1:
    """One observer decision: `at` is the decision bar's start; `reasons` are the rules of the
    checks that failed, in the order evaluated (empty when every check passed)."""

    at: datetime
    symbol: str
    action: Verdict
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class ObserverTradeV1:
    """One ENTER of an observer as its day simulation replayed it, SIMULATED, display only.
    `at` is the decision bar's start. A filled trade has its entry, exit, `exit_reason` and
    `result_r` (per share); `quantity` and `result_gross_usd` only with a recorded whole
    quantity. Every null has `cause` (missed, rejected, not simulated, skipped because an
    earlier simulated trade of the symbol was open or the same signal already traded, no
    recorded whole quantity); else null."""

    symbol: str
    at: datetime
    opened_at: datetime | None
    entry_price: Decimal | None
    closed_at: datetime | None
    exit_price: Decimal | None
    quantity: Decimal | None
    exit_reason: ExitReason | None
    result_gross_usd: Decimal | None
    result_r: Decimal | None
    cause: str | None

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")


@dataclass(frozen=True)
class SettingDifferenceV1:
    """One setting where an observer's strategy file differs from the active strategy's, display
    only: `key` is the dotted TOML path (`indicators.minimum_relative_volume`), each value the
    setting as written in that file (JSON text of a number, bool or list; a string as is), null
    when that file has no such key."""

    key: str
    value: str | None
    active_value: str | None


@dataclass(frozen=True)
class ObserverV1:
    """One configured observer. `result_gross_usd` is its simulated gross day result (the
    research observers report's what-if simulation of its ENTERs on that day's captured bars);
    null when it cannot be computed, and then `result_cause` says why (else null). `trades`:
    every ENTER of that simulation, oldest first, at most `[api] observer_trades_max_rows`
    (`trades_truncated` true when the cap left some out); null with `trades_cause` when the
    simulation could not run (else `trades_cause` is null). `watching_since`: the decision time
    of its first recorded decision that day (it records one per symbol per evaluation, so this is
    when it started watching, e.g. at a restart that added it); null without decisions.
    `settings_differences`: every setting of its strategy file that differs from the active
    strategy's file (empty when none); null when it is another strategy than the active one, or
    when no configured folder declares this version now (its file changed since). Display only."""

    name: str
    version: str
    decisions: tuple[ObserverDecisionV1, ...]
    result_gross_usd: Decimal | None
    result_cause: str | None
    trades: tuple[ObserverTradeV1, ...] | None
    trades_cause: str | None
    trades_truncated: bool
    watching_since: datetime | None = _added_later(None)
    settings_differences: tuple[SettingDifferenceV1, ...] | None = _added_later(None)

    result_cause_codes: tuple[ReasonV1, ...] = _reasons_of("result_cause")
    trades_cause_codes: tuple[ReasonV1, ...] = _reasons_of("trades_cause")

@dataclass(frozen=True)
class ObserversV1:
    """GET /observers?date=: the observers configured in [strategy] observers, one entry per
    (name, version) recorded on one New York date, with its decisions oldest first."""

    day: date
    observers: tuple[ObserverV1, ...]
    api_version: int = _const(API_VERSION)


# The recorded cause code of a refused ENTER: every admission cause, the pause after a loss of
# past days, the engine's refusal after admission, and UNKNOWN for a recorded cause the API
# cannot read exactly.
UNKNOWN_CAUSE = "UNKNOWN"
RefusalCode = StrEnum("RefusalCode", [(c.value, c.value) for c in AdmissionCause]
                      + [(SYMBOL_COOLDOWN, SYMBOL_COOLDOWN), (ENGINE_REFUSED, ENGINE_REFUSED),
                         (UNKNOWN_CAUSE, UNKNOWN_CAUSE)])


@dataclass(frozen=True)
class RefusalV1:
    """Why admission refused an ENTER, read from the recorded `CODE: detail` (docs/api.md).
    `message` is the detail without timestamps; `since` is when the refusal began to apply and
    `until` when it stops applying, each null when the cause has no such time."""

    code: RefusalCode
    message: str
    since: datetime | None
    until: datetime | None
    params: Params  # the values in the recorded detail (api/reasons.py); {} when none


@dataclass(frozen=True)
class DecisionV1:
    """One recorded decision of the active strategy or an observer (`observer` true). `checks`
    as in explain-v1. `entry_price` (top of the entry window) and `stop_price` only for an ENTER
    that was not taken (refused, or never evaluated) and only when the record holds them, both
    rounded down to the tick like the order the bot would have sent. `refusal_cause` is the
    recorded text, kept for older clients; `refusal` is the same cause read into fields."""

    at: datetime
    action: Verdict
    strategy: StrategyId
    observer: bool
    checks: tuple[CheckV1, ...]
    entry_price: Decimal | None
    stop_price: Decimal | None
    admission: Admission
    refusal_cause: str | None
    refusal: RefusalV1 | None
    # Who decided, from `strategy`. Added after version 1 shipped.
    decider: DeciderV1 | None = _derived(_decider_of_id)


@dataclass(frozen=True)
class DecisionsV1:
    """GET /decisions?symbol=&date=: every decision recorded for one symbol on one New York
    date, oldest first."""

    symbol: str
    day: date
    decisions: tuple[DecisionV1, ...]
    api_version: int = _const(API_VERSION)


def _oldest_first(records: tuple[DecisionRecord, ...]) -> list[DecisionRecord]:
    return sorted(records, key=lambda r: (r.bar_start, r.time))


@dataclass(frozen=True)
class ObserverResult:
    """One observer identity's simulated day (not a document): gross USD or None with its
    cause, and its trades or None with their cause."""

    gross_usd: Decimal | None
    cause: str | None
    trades: tuple[ObserverTradeV1, ...] | None = ()
    trades_cause: str | None = None
    trades_truncated: bool = False


NO_DECISIONS = "no decisions recorded that day"


def settings_differences(values: Mapping[str, Any],
                         active: Mapping[str, Any]) -> tuple[SettingDifferenceV1, ...]:
    """Every setting where two parsed strategy files differ, by dotted key in sorted order. The
    `[strategy]` table (name and version, which always differ) is left out. Display only."""
    mine, theirs = _flat_settings(values), _flat_settings(active)
    return tuple(SettingDifferenceV1(key, mine.get(key), theirs.get(key))
                 for key in sorted(set(mine) | set(theirs)) if mine.get(key) != theirs.get(key))


_IDENTITY_TABLE = "strategy"  # [strategy] name/version: an identity, not a setting


def _flat_settings(values: Mapping[str, Any], prefix: str = "") -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, value in values.items():
        if not prefix and key == _IDENTITY_TABLE:
            continue
        path = f"{prefix}{key}"
        if isinstance(value, Mapping):
            flat.update(_flat_settings(value, f"{path}."))
        else:
            flat[path] = value if isinstance(value, str) else json.dumps(value, default=str)
    return flat


def observers_document(day: date, identities: tuple[tuple[str, str], ...],
                       records: tuple[DecisionRecord, ...],
                       results: Mapping[tuple[str, str], ObserverResult],
                       differences: Mapping[tuple[str, str], tuple[SettingDifferenceV1, ...]]
                       | None = None) -> ObserversV1:
    """`identities`: (name, current version) of each configured observer, in configuration
    order; `records`: observer records only. Observers are matched by name: one entry per
    version recorded that day (config order, then version), or, when a name has no records,
    one empty entry per current version, so a version bump never hides earlier records.
    `results`: the simulated result of every (name, version) recorded that day; an entry
    without records gets null result and trades with the cause NO_DECISIONS. `differences`:
    each (name, version) whose settings can be compared with the active strategy's; any other
    entry gets null `settings_differences`."""
    differences = differences or {}
    ordered = _oldest_first(records)
    names = list(dict.fromkeys(name for name, _ in identities))
    entries: list[ObserverV1] = []
    for name in names:
        recorded = {r.decision.version for r in ordered if r.decision.strategy == name}
        current = [v for n, v in identities if n == name]
        for version in sorted(recorded or set(current), key=_version_order):
            if (name, version) in results:
                result = results[(name, version)]
            elif version in recorded:  # a caller bug: refuse rather than mislabel it
                raise ContractError(f"no simulated result for observer {name} v{version}")
            else:
                result = ObserverResult(None, NO_DECISIONS, None, NO_DECISIONS)
            times = [r.time for r in ordered if (r.decision.strategy, r.decision.version)
                     == (name, version)]
            entries.append(ObserverV1(
                name=name, version=version, result_gross_usd=result.gross_usd,
                result_cause=result.cause, trades=result.trades,
                trades_cause=result.trades_cause, trades_truncated=result.trades_truncated,
                watching_since=min(times) if times else None,
                settings_differences=differences.get((name, version)),
                decisions=tuple(
                ObserverDecisionV1(r.bar_start, r.symbol, r.decision.verdict,
                                   tuple(c.rule for c in r.decision.checks if not c.passed))
                for r in ordered
                if (r.decision.strategy, r.decision.version) == (name, version))))
    return ObserversV1(day=day, observers=tuple(entries))


def _version_order(version: str) -> tuple[bool, int, str]:
    """Numeric versions in numeric order ("2" before "10"), then any other text."""
    numeric = version.isdigit()
    return (not numeric, int(version) if numeric else 0, version)


_SKIPPED = (Admission.REFUSED, Admission.NOT_EVALUATED)

# Recorded details that carry times (risk/admission.py, and the pause after a loss of past
# days); each time is an ISO-8601 text with an offset. A detail of any other code is shown as
# recorded, unless it holds such a time: then the cause is UNKNOWN (a new detail shape is read on
# purpose, never by accident).
_COOLDOWN = re.compile(r"(?P<symbol>\S+) closed at a loss at (?P<since>\S+); "
                       r"no entry before (?P<until>\S+)")
_AFTER_LAST_ENTRY = re.compile(r"last entry was (?P<since>\S+)")
_BEFORE_FIRST_ENTRY = re.compile(
    r"(?P<window>" + WINDOW + r"): first entry is (?P<until>\S+)")
_OUTSIDE_SESSION = re.compile(r"(?P<now>\S+) is outside (?P<open>[0-9]{2}:[0-9]{2}:[0-9]{2})-"
                              r"(?P<close>[0-9]{2}:[0-9]{2}:[0-9]{2}) New York")
_ISO_TIME_IN_TEXT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}")


def _recorded_time(text: str) -> datetime | None:
    """An aware ISO-8601 time as admission writes it, or None."""
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    return value if value.utcoffset() is not None else None


def refusal_of(cause: str | None) -> RefusalV1 | None:
    """The recorded `CODE: detail` of a refusal in fields. Strict: a cause that is not exactly
    one of the shapes admission and the entry path write is UNKNOWN with the recorded text as
    its message, never a guess."""
    if cause is None:
        return None
    unknown = RefusalV1(RefusalCode(UNKNOWN_CAUSE), cause, None, None, {})
    code_text, separator, detail = cause.partition(": ")
    if (not separator or not detail.strip() or code_text == UNKNOWN_CAUSE
            or code_text not in RefusalCode.__members__):
        return unknown
    code = RefusalCode(code_text)
    since = until = None
    if code_text == SYMBOL_COOLDOWN:
        match = _COOLDOWN.fullmatch(detail)
        if match is None:
            return unknown
        since, until = _recorded_time(match["since"]), _recorded_time(match["until"])
        if since is None or until is None:
            return unknown
        message = f"{match['symbol']} closed at a loss; no new entry in it during the cooldown"
    elif code_text == AdmissionCause.AFTER_LAST_ENTRY:
        match = _AFTER_LAST_ENTRY.fullmatch(detail)
        if match is None or (since := _recorded_time(match["since"])) is None:
            return unknown
        message = "the session's last entry time had passed"
    elif code_text == AdmissionCause.BEFORE_FIRST_ENTRY:
        match = _BEFORE_FIRST_ENTRY.fullmatch(detail)
        if match is None or (until := _recorded_time(match["until"])) is None:
            return unknown
        message = f"the {match['window']} session's first entry time had not come"
    elif code_text == AdmissionCause.OUTSIDE_REGULAR_SESSION:
        match = _OUTSIDE_SESSION.fullmatch(detail)
        if match is None or _recorded_time(match["now"]) is None:
            return unknown
        message = f"outside the regular session {match['open']}-{match['close']} New York"
    elif code_text == AdmissionCause.SESSION_TIMES_INVALID:
        # The detail quotes the computed instants; the code alone says what is wrong.
        message = "the [session] offsets give no valid last entry and flatten times for the day"
    elif _ISO_TIME_IN_TEXT.search(detail):
        return unknown
    else:
        message = detail
    return RefusalV1(code, message, since, until, refusal_params(code_text, detail, since, until))


def _what_if(price: Decimal | None) -> Decimal | None:
    """A recorded strategy price as the order path would have sent it."""
    return None if price is None else round_to_tick(price)


def decisions_document(symbol: str, day: date, records: tuple[DecisionRecord, ...],
                       places: int | None = None) -> DecisionsV1:
    out = []
    for r in _oldest_first(records):
        d = r.decision
        skipped = d.verdict is Verdict.ENTER and r.admission in _SKIPPED
        out.append(DecisionV1(
            at=r.bar_start, action=d.verdict,
            strategy=StrategyId(d.strategy, d.version, r.settings_version),
            observer=r.role is Role.OBSERVER,
            checks=checks_of(d, places), entry_price=_what_if(d.entry_high) if skipped else None,
            stop_price=_what_if(d.stop) if skipped else None, admission=r.admission,
            refusal_cause=r.refusal_cause, refusal=refusal_of(r.refusal_cause)))
    return DecisionsV1(symbol=symbol, day=day, decisions=tuple(out))


@dataclass(frozen=True)
class SkippedSignalV1:
    """One ENTER of the active strategy that did not become a position: admission `refused`
    (`refusal` says why; `refusal_cause` is the recorded `CAUSE: detail`, kept for older
    clients) or `not_evaluated` (made too late to act on). `entry_price` / `stop_price` and
    `checks` as in decisions-v1. `prices_after` as in day-v1 from the decision bar (`at`),
    the change from its close; `what_if`: the signal entered alone, simulated."""

    at: datetime
    symbol: str
    strategy: StrategyId
    admission: Admission
    refusal_cause: str | None
    refusal: RefusalV1 | None
    entry_price: Decimal | None
    stop_price: Decimal | None
    checks: tuple[CheckV1, ...]
    prices_after: tuple[PriceAfterV1, ...]
    prices_after_cause: str | None
    what_if: WhatIfV1
    # Who decided, from `strategy`. Added after version 1 shipped.
    decider: DeciderV1 | None = _derived(_decider_of_id)

    prices_after_cause_codes: tuple[ReasonV1, ...] = _reasons_of("prices_after_cause")

@dataclass(frozen=True)
class SkippedV1:
    """GET /skipped?date=: every skipped ENTER of the active strategy on one New York date,
    oldest first."""

    day: date
    signals: tuple[SkippedSignalV1, ...]
    api_version: int = _const(API_VERSION)


NOT_COMPUTED = "not computed on this path"
NO_WHAT_IF = WhatIfV1(None, None, None, NOT_COMPUTED)


def skipped_records(records: tuple[DecisionRecord, ...]) -> list[DecisionRecord]:
    """The ENTERs admission did not take, oldest first: the rows of `skipped_document`."""
    return [r for r in _oldest_first(records)
            if r.decision.verdict is Verdict.ENTER and r.admission in _SKIPPED]


def skipped_document(day: date, records: tuple[DecisionRecord, ...],
                     places: int | None = None) -> SkippedV1:
    """`records`: active-strategy records of `day`; keeps the ENTERs admission did not take,
    without prices after or what-if (api/after.py adds them)."""
    return SkippedV1(day=day, signals=tuple(
        SkippedSignalV1(
            at=r.bar_start, symbol=r.symbol,
            strategy=StrategyId(r.decision.strategy, r.decision.version, r.settings_version),
            admission=r.admission, refusal_cause=r.refusal_cause,
            refusal=refusal_of(r.refusal_cause), entry_price=_what_if(r.decision.entry_high),
            stop_price=_what_if(r.decision.stop),
            checks=checks_of(r.decision, places), prices_after=(), prices_after_cause=NOT_COMPUTED,
            what_if=NO_WHAT_IF)
        for r in skipped_records(records)))


# ---------------------------------------------------------------- overview flow (read-only)


class FlowStage(StrEnum):
    SCREENERS = "screeners"  # listed by a screener that day
    UNIVERSE = "universe"  # passed the universe filter in the latest pass that listed it
    STRATEGY = "strategy"  # the active strategy recorded a decision
    RISK = "risk"  # an ENTER that admission took
    ORDER = "order"  # an entry order of a trade opened that day filled
    STOP = "stop"  # that trade's broker stop was seen working (verified), or the bot watched it


class FlowStopState(StrEnum):
    """Not status-v1's StopState: a day's trades, closed ones included, from the journal."""

    VERIFIED = "verified"  # a broker read showed one of its stops working after the fill
    PENDING = "pending"  # open today, no such read yet
    NEVER_VERIFIED = "never_verified"  # closed, or a past day, without any such read
    UNKNOWN = "unknown"  # its journal rows cannot be read
    # No such read, and the trade was held outside the regular session, where no broker stop
    # acts: the bot watched its stop (StopState.WATCHED). Added after version 1 shipped.
    WATCHED = "watched"
    # No such read, and the broker refused one of its stops (the place was refused, or Detail
    # showed it REJECTED). Takes the place of `pending` and `never_verified`. Added after
    # version 1 shipped.
    REFUSED = "refused"


class Agreement(StrEnum):
    MATCH = "match"
    MISMATCH = "mismatch"


@dataclass(frozen=True)
class SymbolSourceV1:
    """A screener that listed the symbol that day, with its rank in the latest such list."""

    kind: ScreenerKind
    rank: int


@dataclass(frozen=True)
class FlowChipV1:
    """One symbol a screener listed that day. `sources`: every screener that listed it that
    day. `change_pct`: (price - pre_close) / pre_close x 100 from its latest captured row, null
    with `change_cause`. `excluded_cause`: the universe filter's refusal in the latest pass
    that listed it, `CAUSE: measured`; null when it passed."""

    symbol: str
    sources: tuple[ScreenerKind, ...]
    change_pct: Decimal | None
    change_cause: str | None
    excluded_cause: str | None
    ranks: tuple[SymbolSourceV1, ...] = _added_later(())
    """Each screener's rank of the symbol in its latest list that day, in `sources` order."""
    price: Decimal | None = _added_later(None)
    """The price in the latest captured row that listed it; null when that row has none."""

    change_cause_codes: tuple[ReasonV1, ...] = _reasons_of("change_cause")
    excluded_cause_codes: tuple[ReasonV1, ...] = _reasons_of("excluded_cause")

@dataclass(frozen=True)
class FlowStageV1:
    stage: FlowStage
    count: int
    symbols: tuple[str, ...]  # sorted


@dataclass(frozen=True)
class FlowStopV1:
    """The stop of one trade whose entry filled that day (FlowStopState), with the journal times
    behind it: the first read showing the entry filled, the first read showing its stop working,
    and the trade's close (null while open, or where the journal cannot be read)."""

    trade_id: str
    symbol: str
    state: FlowStopState
    filled_at: datetime | None = None
    stop_confirmed_at: datetime | None = None
    closed_at: datetime | None = None


@dataclass(frozen=True)
class FlowReconcileV1:
    """The bot's latest reconciliation (account file) and fences (status file), only when
    they are of the day asked for. Each part is null when unknown and its cause says why."""

    agreement: Agreement | None
    agreement_cause: str | None
    read_at: datetime | None
    mismatch: str | None
    fences: tuple[Fence, ...] | None
    fences_cause: str | None

    agreement_cause_codes: tuple[ReasonV1, ...] = _reasons_of("agreement_cause")
    fences_cause_codes: tuple[ReasonV1, ...] = _reasons_of("fences_cause")

@dataclass(frozen=True)
class FlowV1:
    """GET /flow?date=: the day's pipeline from screeners to broker stops (docs/api.md)."""

    environment: str
    day: date
    chips: tuple[FlowChipV1, ...]
    stages: tuple[FlowStageV1, ...]
    stops: tuple[FlowStopV1, ...]
    reconcile: FlowReconcileV1
    api_version: int = _const(API_VERSION)


# ---------------------------------------------------------------- watching closely (read-only)


@dataclass(frozen=True)
class WatchingRowV1:
    """The latest decision of one symbol. `decisive_check`: the first failed check, the one
    standing between the symbol and an ENTER (null when every recorded check passed).
    `closeness`: how near that check is to passing, 0..1 (see `closeness`), null with
    `closeness_cause`. `quote_age_seconds`: null with `quote_age_cause` (not recorded).
    `trigger` / `invalidation`: the decision's recorded levels (null when it recorded none).
    A decisive check `against_trigger` is measured from the invalidation (0) to the trigger
    (1)."""

    symbol: str
    at: datetime
    strategy: StrategyId
    verdict: Verdict
    decisive_check: CheckV1 | None
    closeness: Decimal | None
    closeness_cause: str | None
    quote_age_seconds: Decimal | None
    quote_age_cause: str | None
    trigger: Decimal | None = _added_later(None)
    invalidation: Decimal | None = _added_later(None)

    closeness_cause_codes: tuple[ReasonV1, ...] = _reasons_of("closeness_cause")
    quote_age_cause_codes: tuple[ReasonV1, ...] = _reasons_of("quote_age_cause")

class SizeBinding(StrEnum):
    """A limit that sizes an entry: the shares it allows are floor(limit / per share)."""

    PLANNED_LOSS = "planned_loss"  # the planned loss per trade / the sizing risk per share
    NOTIONAL_CAP = "notional_cap"  # the notional cap per position / the price per share
    DAILY_ROOM = "daily_room"  # the room the daily loss ceiling leaves / the risk per share


@dataclass(frozen=True)
class SizeLimitV1:
    """One sizing limit of a sized decision, from the inputs its strategy recorded: `limit_usd`
    divided by `per_share_usd` (the sizing risk per share, or the price for the notional cap),
    rounded down, is `shares`, the most that limit allows."""

    limit: SizeBinding
    limit_usd: Decimal
    per_share_usd: Decimal
    shares: Decimal


@dataclass(frozen=True)
class LatestSizeV1:
    """The size the active strategy gave its latest sized decision of the day: the measured
    value of its recorded `quantity` check (whole shares; below 1 = too small to enter), on any
    verdict: the last size given, not a forecast of the next one. `binding`: the limit that cut
    it, only where the record proves it; otherwise null with `binding_cause`. `limits`: what
    each sizing limit allowed (planned loss, notional cap, then the daily room when the platform
    gave one), from the sizing inputs the strategy recorded; their smallest is the quantity, and
    `binding` is the one that gave it (the daily room first when it lowered the planned loss).
    Empty for a record without those inputs (older strategies), where `binding` is `daily_room`
    only when a `daily_loss_budget_usd` check and floor(its room / the recorded
    `sizing_risk_per_share`) equal the quantity. `price`: the price per share the size was worked
    out at (the top of the entry window), null when not recorded. Read from the decision record,
    never resized."""

    symbol: str
    at: datetime  # the decision's bar start
    strategy: StrategyId
    verdict: Verdict
    quantity: Decimal
    binding: SizeBinding | None
    binding_cause: str | None

    binding_cause_codes: tuple[ReasonV1, ...] = _reasons_of("binding_cause")
    price: Decimal | None = _added_later(None)
    limits: tuple[SizeLimitV1, ...] = _added_later(())

@dataclass(frozen=True)
class WatchingV1:
    """GET /watching?date=: every symbol the active strategy is watching on the day, closest
    first; `total` is the number of rows.
    `latest_size`: see LatestSizeV1, null when no decision of the day was sized."""

    day: date
    total: int
    rows: tuple[WatchingRowV1, ...]
    latest_size: LatestSizeV1 | None
    api_version: int = _const(API_VERSION)


ALL_CHECKS_PASSED = "every recorded check passed"
QUOTE_AGE_NOT_RECORDED = "not recorded: decision records hold no quote time"
_RISE = (">", ">=")  # passes once measured rises to the threshold
_FALL = ("<", "<=")  # passes once measured falls to the threshold
# Rule names the strategies record for their sizing (strategy/price_action_v1.py, simple.py).
QUANTITY_RULE = "quantity"
DAILY_ROOM_RULE = "daily_loss_budget_usd"
SIZING_RISK_RULE = "sizing_risk_per_share"
SIZING_PRICE_RULE = "sizing_price"
PLANNED_LOSS_RULE = "planned_loss_limit_usd"
NOTIONAL_CAP_RULE = "notional_cap_usd"
ROOM_RULE = "daily_loss_room_usd"
BINDING_NOT_RECORDED = ("not proven by the record: the planned loss, the notional cap or "
                        "the daily room")


def closeness(check: Check | None, places: int,
              invalidation: Decimal | None = None) -> tuple[Decimal | None, str | None]:
    """(closeness, None) or (None, cause) for the decisive (failed) check, rounded down to
    `places`. A check against the trigger (its rule in `TRIGGER_RULES`: a price against the
    setup's trigger, which is its threshold) is measured from the decision's `invalidation`
    (0) to the trigger (1), (measured - invalidation) / (threshold - invalidation), with the
    invalidation on the side the check moves away from (below the trigger for `>` `>=`, above
    it for `<` `<=`). Any other check is measured from zero: `>` `>=`: measured / threshold
    (needs threshold > 0 and measured >= 0); `<` `<=`: threshold / measured (needs measured > 0
    and threshold >= 0). 1 is at the threshold; a value above 1 means the record contradicts
    itself and is refused."""
    if check is None:
        return None, ALL_CHECKS_PASSED
    measured, threshold = check.measured, check.threshold
    if measured is None or threshold is None:
        return None, f"{check.rule}: a yes/no check has no measured value"
    if check.operator not in _RISE + _FALL:
        return None, f"{check.rule}: operator {check.operator!r} has no direction"
    if check.rule in TRIGGER_RULES:
        if invalidation is None:
            return None, f"{check.rule}: no invalidation recorded to measure the trigger from"
        span = threshold - invalidation
        if span == 0 or (span > 0) != (check.operator in _RISE):
            return None, f"{check.rule}: the invalidation is not on the far side of the trigger"
        value = (measured - invalidation) / span
        if value < 0:
            return None, f"{check.rule}: measured is past the invalidation"
    elif check.operator in _RISE:
        if threshold <= 0 or measured < 0:
            return None, f"{check.rule}: needs threshold > 0 and measured >= 0"
        value = measured / threshold
    else:
        if measured <= 0 or threshold < 0:
            return None, f"{check.rule}: needs measured > 0 and threshold >= 0"
        value = threshold / measured
    if value > 1:
        return None, f"{check.rule}: recorded as failed but measured meets the threshold"
    return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_DOWN), None


def shown_check(check: Check, places: int) -> CheckV1:
    """`check` with measured and threshold rounded to `places` so the shown pair keeps the
    recorded verdict: a failed check rounds each away from passing (for `>` `>=` measured down
    and threshold up, for `<` `<=` the reverse), a passed one toward passing (the opposite).
    Closeness is computed from the recorded values. A value with no more than `places`
    decimals is shown as recorded. Other operators keep the recorded values."""
    if check.operator in _RISE:
        measured_way, threshold_way = ROUND_FLOOR, ROUND_CEILING
    elif check.operator in _FALL:
        measured_way, threshold_way = ROUND_CEILING, ROUND_FLOOR
    else:
        return check_v1(check)
    if check.passed:
        measured_way, threshold_way = threshold_way, measured_way
    step = Decimal(1).scaleb(-places)

    def shown(value: Decimal | None, way: str) -> Decimal | None:
        if value is None or value.as_tuple().exponent >= -places:
            return value  # already short enough: shown as recorded, no padding zeros
        return value.quantize(step, rounding=way)

    return CheckV1(check.rule, shown(check.measured, measured_way), check.operator,
                   shown(check.threshold, threshold_way), check.passed, check.note,
                   check.rule in TRIGGER_RULES)


def watching_document(day: date, records: tuple[DecisionRecord, ...], places: int,
                      check_places: int) -> WatchingV1:
    """`records`: active-strategy records of `day`. The symbols whose latest decision is WATCH
    (the strategy is waiting for its setup); IGNORE, ENTER, HOLD and EXIT are left out. Closest
    first, then by symbol."""
    latest = {r.symbol: r for r in _oldest_first(records)}
    rows = []
    for r in latest.values():
        d = r.decision
        if d.verdict is not Verdict.WATCH:
            continue
        decisive = d.decisive
        value, cause = closeness(decisive, places, d.invalidation)
        rows.append(WatchingRowV1(
            symbol=r.symbol, at=r.bar_start,
            strategy=StrategyId(d.strategy, d.version, r.settings_version),
            verdict=d.verdict,
            decisive_check=None if decisive is None else shown_check(decisive, check_places),
            closeness=value, closeness_cause=cause, quote_age_seconds=None,
            quote_age_cause=QUOTE_AGE_NOT_RECORDED, trigger=d.trigger,
            invalidation=d.invalidation))
    rows.sort(key=lambda w: (w.closeness is None, -(w.closeness or 0), w.symbol))
    return WatchingV1(day=day, total=len(rows), rows=tuple(rows),
                      latest_size=latest_size(records))


def _room_binds(checks: dict[str, Check], quantity: Decimal) -> bool:
    """True only when the record proves the daily room set the quantity: the planned loss was
    lowered to the room AND floor(room / recorded sizing risk per share) is the quantity. The
    room check alone does not prove it: the notional cap can still cut below that."""
    room, risk = checks.get(DAILY_ROOM_RULE), checks.get(SIZING_RISK_RULE)
    if room is None or risk is None or room.measured is None or risk.measured is None:
        return False
    if risk.measured <= 0:
        return False
    return (room.measured / risk.measured).to_integral_value(rounding=ROUND_FLOOR) == quantity


def _measured(checks: dict[str, Check], rule: str) -> Decimal | None:
    check = checks.get(rule)
    return None if check is None else check.measured


def size_limits(checks: dict[str, Check]) -> tuple[SizeLimitV1, ...]:
    """What each sizing limit allowed, from the sizing inputs a decision recorded
    (strategy/price_action_v1.sizing_inputs); empty when any input is missing or not positive."""
    risk, price = _measured(checks, SIZING_RISK_RULE), _measured(checks, SIZING_PRICE_RULE)
    planned, cap = _measured(checks, PLANNED_LOSS_RULE), _measured(checks, NOTIONAL_CAP_RULE)
    if risk is None or price is None or planned is None or cap is None:
        return ()
    if risk <= 0 or price <= 0:
        return ()

    def limit(kind: SizeBinding, usd: Decimal, per_share: Decimal) -> SizeLimitV1:
        return SizeLimitV1(kind, usd, per_share,
                           (usd / per_share).to_integral_value(rounding=ROUND_FLOOR))

    limits = [limit(SizeBinding.PLANNED_LOSS, planned, risk),
              limit(SizeBinding.NOTIONAL_CAP, cap, price)]
    room = _measured(checks, ROOM_RULE)
    if room is not None:
        limits.append(limit(SizeBinding.DAILY_ROOM, room, risk))
    return tuple(limits)


def _binding(limits: tuple[SizeLimitV1, ...], quantity: Decimal) -> SizeBinding | None:
    """The limit that gave `quantity`: the smallest allowance, only when it is the quantity (else
    the record does not prove it). The daily room first when it lowered the planned loss, then
    the limits in order."""
    if not limits or min(x.shares for x in limits) != quantity:
        return None
    by_kind = {x.limit: x for x in limits}
    room, planned = by_kind.get(SizeBinding.DAILY_ROOM), by_kind[SizeBinding.PLANNED_LOSS]
    if room is not None and room.shares == quantity and room.limit_usd < planned.limit_usd:
        return SizeBinding.DAILY_ROOM
    return next(x.limit for x in limits if x.shares == quantity)


def sized_quantity(record: DecisionRecord) -> Check | None:
    """The record's `quantity` check when it is measured, else None. With a rule recorded more
    than once the last one decides, as in `latest_size` (api/decision_cache.py keeps by it)."""
    quantity = {c.rule: c for c in record.decision.checks}.get(QUANTITY_RULE)
    return None if quantity is None or quantity.measured is None else quantity


def latest_size(records: tuple[DecisionRecord, ...]) -> LatestSizeV1 | None:
    """The newest record of `records` with a measured `quantity` check, as LatestSizeV1."""
    for r in reversed(_oldest_first(records)):
        quantity = sized_quantity(r)
        if quantity is None:
            continue
        checks = {c.rule: c for c in r.decision.checks}
        limits = size_limits(checks)
        if limits:
            binding = _binding(limits, quantity.measured)
        else:
            binding = SizeBinding.DAILY_ROOM if _room_binds(checks, quantity.measured) else None
        d = r.decision
        return LatestSizeV1(r.symbol, r.bar_start,
                            StrategyId(d.strategy, d.version, r.settings_version), d.verdict,
                            quantity.measured, binding,
                            None if binding else BINDING_NOT_RECORDED,
                            price=_measured(checks, SIZING_PRICE_RULE), limits=limits)
    return None


# ------------------------------------------------------- symbols and fast movers (read-only)


class SymbolStage(StrEnum):
    """The pipeline a screened symbol goes through, in order (the Overview funnel without the
    reconciliation, which is not per symbol)."""

    SCREENERS = "screeners"  # listed by a screener
    UNIVERSE = "universe"  # exchange, currency and security type allowed
    QUOTE = "quote"  # a valid, fresh snapshot quote that passed the strategy's quote rules
    BARS = "bars"  # session bars that passed the strategy's session rules: a candidate
    STRATEGY = "strategy"  # the active strategy recorded a decision
    RISK = "risk"  # an ENTER that admission took
    ORDER = "order"  # the entry order of a trade filled
    STOP = "stop"  # that trade's broker stop was seen working


class SymbolState(StrEnum):
    """Where a symbol stands now at its current stage (`SymbolRowV1.stage`)."""

    PASSED = "passed"  # through the last stage: in a trade whose stop was seen working
    WAITING = "waiting"  # nothing failed; the next stage has not happened yet (e.g. WATCH)
    DROPPED = "dropped"  # refused at this stage; `cause` and the check or detail say why
    NOT_REACHED = "not_reached"  # the latest pass stopped before deciding it (delayed data)


class NotReachedCause(StrEnum):
    """Why the latest pass stopped before deciding a symbol (`SymbolRowV1.cause` of a
    `not_reached` row): a code the apps translate, never the broker route's own text."""

    DELAYED_DATA = "DELAYED_DATA"  # the data provider answered with delayed data


@dataclass(frozen=True)
class SymbolReachV1:
    """When a symbol first got to `stage` that day: the end of the discovery pass, the time of
    the decision, for `screeners` the start of the first pass that listed it, for `order` the
    first read showing its entry filled and for `stop` the first read showing its stop working.
    Null where no record says when."""

    stage: SymbolStage
    at: datetime | None


@dataclass(frozen=True)
class SymbolRowV1:
    """One symbol seen on the day. `furthest`: the furthest stage it got to (judged or
    waiting there) at any time of the day, never before `stage`. `stage` and `state`: where
    it stands now, from the newer of its latest discovery pass and its latest active decision
    (trades win: a filled entry is at `order` or `stop`).
    `cause`: the code of why it was dropped or not reached (a discovery cause such as
    `QUOTE_STALE` or `STRATEGY_LIQUIDITY`, the verdict `IGNORE`, the admission `refused`, or
    for `not_reached` a `NotReachedCause`), null otherwise; never the broker's text.
    `check`: the failed check (a strategy rule, rounded like every shown check);
    `detail`: the measured value against the threshold of a platform cause, or the admission's
    refusal text. `at`: the time of the current state. `first_seen`: the start of the first
    pass that listed it; null for a symbol only known from decisions or trades."""

    symbol: str
    sources: tuple[SymbolSourceV1, ...]
    change_pct: Decimal | None
    first_seen: datetime | None
    furthest: SymbolStage
    stage: SymbolStage
    state: SymbolState
    cause: str | None
    check: CheckV1 | None
    detail: str | None
    verdict: Verdict | None
    setup: str | None
    at: datetime | None
    price: Decimal | None = _added_later(None)
    """The price in the latest screener row that listed it (FlowChipV1.price)."""
    reached: tuple[SymbolReachV1, ...] = _added_later(())
    """Each stage up to `furthest`, in pipeline order, with when it was first reached."""
    decided_at: datetime | None = _added_later(None)
    """The time of the active strategy's latest decision on it; null without one."""
    strategy: str | None = _added_later(None)
    """That decision's strategy and version, `name@version`."""
    checks: tuple[CheckV1, ...] = _added_later(())
    """That decision's checks, in the strategy's order, rounded like every shown check."""
    checked_at: datetime | None = _added_later(None)
    """When a discovery pass last decided it past the screeners (refused at the quote or bars
    stage, or kept as a candidate) this session; null when none has."""


@dataclass(frozen=True)
class SymbolStageCountV1:
    """How many symbols reached `stage` that day (`furthest` at or beyond it)."""

    stage: SymbolStage
    count: int


@dataclass(frozen=True)
class SymbolsV1:
    """GET /symbols?date=: every symbol the bot looked at that day, with its furthest stage
    and where and why it stands now; `stages` counts each stage, in pipeline order.
    `as_of`: the end of the latest recorded discovery pass, null with `as_of_cause`."""

    day: date
    as_of: datetime | None
    as_of_cause: str | None
    stages: tuple[SymbolStageCountV1, ...]
    rows: tuple[SymbolRowV1, ...]
    api_version: int = _const(API_VERSION)


@dataclass(frozen=True)
class FastMoverRulesV1:
    """The active strategy's fast-mover thresholds (its strategy.toml `[spike]`)."""

    lookback_bars: int
    min_volume_ratio: Decimal
    min_move_atr: Decimal
    min_dollar_volume_ratio: Decimal
    min_bar_dollar_volume_usd: Decimal


@dataclass(frozen=True)
class FastMoverV1:
    """The latest bar of the day that made `symbol` a fast mover. `move_atr` is signed (above
    0 the bar closed up); `fired` names the signals that reached their thresholds
    (`volume_ratio`, `move_atr`, `dollar_volume_ratio`); `spike_up`: what the strategy's spike
    setup trades. `watching`: its latest active decision of the day is WATCH."""

    symbol: str
    at: datetime  # the bar's start
    close: Decimal
    bar_dollar_volume: Decimal
    volume_ratio: Decimal
    move_atr: Decimal
    dollar_volume_ratio: Decimal
    fired: tuple[str, ...]
    spike_up: bool
    watching: bool


@dataclass(frozen=True)
class MoversV1:
    """GET /movers?date=: every symbol that was a fast mover that day, its latest such bar
    newest first. `rules`: the active strategy's thresholds, null with `rules_cause` when it
    defines none (then nothing is measured and `movers` is empty). A past day's are those of the
    settings version it recorded, null with `rules_cause` when it recorded none; its `movers` are
    listed either way."""

    day: date
    rules: FastMoverRulesV1 | None
    rules_cause: str | None
    movers: tuple[FastMoverV1, ...]
    api_version: int = _const(API_VERSION)

    rules_cause_codes: tuple[ReasonV1, ...] = _reasons_of("rules_cause")

# ---------------------------------------------------------------- performance (read-only)


@dataclass(frozen=True)
class ExclusionV1:
    """Closed trades left out of every performance number, counted by their single cause."""

    cause: str
    trades: int

    cause_codes: tuple[ReasonV1, ...] = _reasons_of("cause")

@dataclass(frozen=True)
class PerformanceDayV1:
    """One New York date with counted trades: its gross result and the running R total."""

    day: date
    trades: int
    result_gross_r: Decimal
    result_gross_usd: Decimal
    cumulative_gross_r: Decimal  # from the first counted trade of the range to this day's end


@dataclass(frozen=True)
class PerformanceV1:
    """GET /performance?from=&to=: gross (no fees) results of the trades closed in a range of
    New York dates, in R (result / planned loss) and USD (docs/api.md). Each nullable number
    has a `<name>_cause` that is null exactly when the number is not."""

    environment: str
    from_day: date
    to_day: date
    trades: int  # counted trades: closed in range, with a positive planned loss
    wins: int
    losses: int
    scratches: int  # result exactly 0
    exclusions: tuple[ExclusionV1, ...]
    win_rate: Decimal | None  # wins / trades
    win_rate_cause: str | None
    expectancy_gross_r: Decimal | None
    expectancy_gross_r_cause: str | None
    expectancy_gross_usd: Decimal | None
    expectancy_gross_usd_cause: str | None
    average_win_gross_r: Decimal | None
    average_win_gross_r_cause: str | None
    average_loss_gross_r: Decimal | None  # negative
    average_loss_gross_r_cause: str | None
    profit_factor_gross: Decimal | None  # USD won / USD lost
    profit_factor_gross_cause: str | None
    max_drawdown_gross_r: Decimal  # largest fall from a running peak (start = 0), >= 0
    max_drawdown_gross_usd: Decimal
    result_gross_r: Decimal
    result_gross_usd: Decimal
    days: tuple[PerformanceDayV1, ...]
    api_version: int = _const(API_VERSION)

    win_rate_cause_codes: tuple[ReasonV1, ...] = _reasons_of("win_rate_cause")
    expectancy_gross_r_cause_codes: tuple[ReasonV1, ...] = _reasons_of("expectancy_gross_r_cause")
    expectancy_gross_usd_cause_codes: tuple[ReasonV1, ...] = (
        _reasons_of("expectancy_gross_usd_cause"))
    average_win_gross_r_cause_codes: tuple[ReasonV1, ...] = _reasons_of("average_win_gross_r_cause")
    average_loss_gross_r_cause_codes: tuple[ReasonV1, ...] = (
        _reasons_of("average_loss_gross_r_cause"))
    profit_factor_gross_cause_codes: tuple[ReasonV1, ...] = _reasons_of("profit_factor_gross_cause")

# ---------------------------------------------------------------- the live socket (api/live.py)


class JsonObject(dict):  # noqa: FURB189 - a marker type: any JSON object, a route's own document
    """A route's answer carried whole in a live frame: its own schema is the route's."""


class JsonBody:
    """A command's JSON body carried in a live request frame: an object or a list."""

    def __init__(self, value: dict[str, Any] | list[Any]) -> None:
        self.value = value

    def __eq__(self, other: object) -> bool:
        return isinstance(other, JsonBody) and other.value == self.value

    __hash__ = None  # type: ignore[assignment] - mutable content


class LiveMethod(StrEnum):
    """The HTTP methods a live request frame may name."""

    GET = "GET"
    POST = "POST"
    PUT = "PUT"
    DELETE = "DELETE"


@dataclass(frozen=True)
class LiveRequestV1:
    """App to bot: run one route, answered by a live-reply-v1 with the same id. `path` holds
    its query as in the URL; `key` is the route's Idempotency-Key (None: none sent); `body`
    the JSON body of a command (None for a read)."""

    id: str
    method: LiveMethod
    path: str
    key: str | None
    body: JsonBody | None
    type: str = _const("request")


@dataclass(frozen=True)
class LiveHaveV1:
    """A document the app already holds: the epoch it came in and its sha256."""

    epoch: str
    sha256: str


@dataclass(frozen=True)
class LiveWatchItemV1:
    """One GET route the app wants pushed, under the app's name for it."""

    watch: str
    path: str
    have: LiveHaveV1 | None


@dataclass(frozen=True)
class LiveWatchV1:
    """App to bot: the whole set of watched routes (it replaces the previous set). `patches`:
    the app takes live-patch-v1 frames; without it every change is a whole live-doc-v1."""

    id: str
    watches: tuple[LiveWatchItemV1, ...]
    type: str = _const("watch")
    patches: bool = _added_later(False)


@dataclass(frozen=True)
class LiveHelloV1:
    """Bot to app, first frame: the protocol, this API process's epoch, its clock, when the
    socket's access token expires (the socket closes then) and the beat and silence limits.
    `patches`: this bot sends live-patch-v1 frames to an app that asks for them (an app names
    `patches` in a watch frame only then: an older bot refuses the key)."""

    protocol: int
    epoch: str
    server_now: datetime
    access_expires_at: datetime | None
    beat_seconds: Decimal
    silent_seconds: Decimal
    type: str = _const("hello")
    patches: bool = _added_later(False)


@dataclass(frozen=True)
class LiveReplyV1:
    """Bot to app: the answer to one live-request-v1 or live-watch-v1: the HTTP status the
    route answered, its Retry-After in seconds (None: none) and its JSON body."""

    id: str
    status: int
    retry_after_seconds: int | None
    body: JsonObject
    type: str = _const("reply")


@dataclass(frozen=True)
class LiveDocV1:
    """Bot to app: the current answer of one watched route, sent when it changed. `rev` grows
    by one per doc of the watch within the epoch; `sha256` names the answer (an app's `have`);
    `built_at` is when it was built; `status` and `body` are the route's answer."""

    watch: str
    rev: int
    status: int
    built_at: datetime
    sha256: str
    body: JsonObject
    type: str = _const("doc")


@dataclass(frozen=True)
class LivePatchV1:
    """Bot to app, instead of a live-doc-v1, when the app asked for patches: `change` turns the
    watch's document `base` (its sha256) into the current answer `sha256` (docs/api.md, "Live
    socket"). The other keys are a doc's; the status is the one of `base`."""

    watch: str
    rev: int
    status: int
    built_at: datetime
    base: str
    sha256: str
    change: JsonObject
    type: str = _const("patch")


@dataclass(frozen=True)
class LiveFreshV1:
    """When one watch was last built, whether or not its answer changed."""

    watch: str
    built_at: datetime


@dataclass(frozen=True)
class LiveBeatV1:
    """Bot to app every few seconds: the server's clock and every watch's last build time."""

    server_now: datetime
    fresh: tuple[LiveFreshV1, ...]
    type: str = _const("beat")


SCHEMA_TYPES: dict[str, type] = {
    "status-v1": StatusV1,
    "live-request-v1": LiveRequestV1,
    "live-watch-v1": LiveWatchV1,
    "live-hello-v1": LiveHelloV1,
    "live-reply-v1": LiveReplyV1,
    "live-doc-v1": LiveDocV1,
    "live-patch-v1": LivePatchV1,
    "live-beat-v1": LiveBeatV1,
    "run-facts-v1": RunFactsV1,
    "command-v1": CommandV1,
    "status-response-v1": StatusResponseV1,
    "command-accepted-v1": CommandAcceptedV1,
    "command-receipt-v1": CommandReceiptV1,
    "bot-start-v1": BotStartV1,
    "paired-v1": PairedV1,
    "session-v1": SessionV1,
    "devices-v1": DevicesV1,
    "devices-places-v1": DevicePlacesV1,
    "onboarding-v1": OnboardingV1,
    "command-challenge-v1": CommandChallengeV1,
    "signin-recovery-v1": SigninRecoveryV1,
    "signin-recovery-cancel-v1": SigninRecoveryCancelV1,
    "broker-v1": BrokerV1,
    "live-intent-v1": LiveIntentV1,
    "broker-key-answer-v1": BrokerKeyAnswerV1,
    "pending-commands-v1": PendingCommandsV1,
    "error-v1": ErrorV1,
    "days-v1": DaysV1,
    "day-v1": DayV1,
    "bars-v1": BarsV1,
    "chart-v1": ChartV1,
    "chart-live-response-v1": ChartLiveResponseV1,
    "chart-live-v1": ChartLiveV1,
    "chart-wants-v1": ChartWantsV1,
    "settings-v1": SettingsV1,
    "config-v1": ConfigV1,
    "settings-schema-v1": SettingsSchemaV1,
    "settings-values-v1": SettingsValuesV1,
    "settings-draft-v1": SettingsDraftV1,
    "settings-history-v1": SettingsHistoryV1,
    "settings-applied-v1": SettingsAppliedV1,
    "jobs-v1": JobsV1,
    "journal-v1": JournalV1,
    "system-v1": SystemV1,
    "readiness-v1": ReadinessV1,
    "alerts-v1": AlertsV1,
    "push-token-v1": PushTokenV1,
    "app-support-v1": AppSupportV1,
    "live-activity-v1": LiveActivityV1,
    "day-events-v1": DayEventsV1,
    "advisor-runs-v1": AdvisorRunsV1,
    "lab-replay-v1": LabReplayV1,
    "simulation-v1": SimulationV1,
    "simulation-run-v1": SimulationRunV1,
    "simulation-trades-v1": SimulationTradesV1,
    "simulation-day-v1": SimulationDayV1,
    "simulation-stock-v1": SimulationStockV1,
    "trade-whatif-v1": TradeWhatIfV1,
    "explain-v1": ExplainV1,
    "observers-v1": ObserversV1,
    "decisions-v1": DecisionsV1,
    "skipped-v1": SkippedV1,
    "flow-v1": FlowV1,
    "watching-v1": WatchingV1,
    "symbols-v1": SymbolsV1,
    "movers-v1": MoversV1,
    "performance-v1": PerformanceV1,
    "account-v1": AccountV1,
    "account-response-v1": AccountResponseV1,
    "broker-accounts-v1": BrokerAccountsV1,
    "quotes-v1": QuotesV1,
    "quotes-response-v1": QuotesResponseV1,
}


# ---------------------------------------------------------------- encoding


def format_time(value: datetime) -> str:
    if value.tzinfo is None:
        raise ContractError("naive datetime: times must be timezone-aware")
    utc = value.astimezone(UTC)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def parse_date(text: str) -> date:
    """A wire date "2026-11-13"; anything else raises ContractError."""
    return _decode("date", text, date)


def parse_time(text: str) -> datetime:
    """A wire time "2026-11-13T15:04:05.000Z"; anything else raises ContractError."""
    return _decode("time", text, datetime)


def to_jsonable(value: Any, *, derived: bool = True) -> Any:
    """`value` as JSON values. `derived` False leaves out every `_derived` key: the form of a
    file the bot writes (status.json, account.json, quotes, commands), which an older reader of
    the same version 1 still reads strictly (unknown keys refused), so a rollback or a mixed
    run never makes it unreadable. API responses carry them (`derived` True)."""
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_jsonable(_codes_for(value, f.metadata[REASONS_OF],
                                               f.metadata[REASONS_OTHERWISE])
                                    if REASONS_OF in f.metadata else
                                    f.metadata[DERIVED_FROM](value)
                                    if DERIVED_FROM in f.metadata else getattr(value, f.name),
                                    derived=derived)
                for f in fields(value) if derived or DERIVED_FROM not in f.metadata}
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, bool | int | str) or value is None:
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ContractError(f"non-finite decimal {value}")
        return format(value, "f")
    if isinstance(value, datetime):
        return format_time(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, tuple | list):
        return [to_jsonable(v, derived=derived) for v in value]
    if isinstance(value, JsonBody):
        return value.value
    if isinstance(value, dict):
        return {str(k): to_jsonable(v, derived=derived) for k, v in value.items()}
    raise ContractError(f"cannot encode {type(value).__name__}")


_MILLISECOND = Decimal("0.001")
_MICROSECONDS_PER_SECOND = 1_000_000


def seconds_between(earlier: datetime, later: datetime) -> Decimal:
    """Exact elapsed seconds, millisecond precision (wire times carry milliseconds)."""
    delta = later - earlier
    micro = (delta.days * 86400 + delta.seconds) * _MICROSECONDS_PER_SECOND + delta.microseconds
    return (Decimal(micro) / _MICROSECONDS_PER_SECOND).quantize(_MILLISECOND)


def dumps(value: Any, *, derived: bool = True) -> str:
    """An API response body; `derived=False` for a file the bot writes (see `to_jsonable`)."""
    return json.dumps(to_jsonable(value, derived=derived), ensure_ascii=False,
                      separators=(",", ":"))


def stored(value: Any) -> str:
    """The text of a file the bot or the API writes for another process to read: no derived
    keys, so a reader of any version 1 accepts it; the reader rebuilds them."""
    return dumps(value, derived=False)


# ---------------------------------------------------------------- strict decoding


def _optional_inner(hint: Any) -> Any | None:
    if get_origin(hint) in (Union, types.UnionType):
        args = [a for a in get_args(hint) if a is not type(None)]
        if len(args) == 1 and len(get_args(hint)) == 2:
            return args[0]
    return None


def _decode(where: str, raw: Any, hint: Any, meta: Any = None) -> Any:
    inner = _optional_inner(hint)
    if inner is not None:
        return None if raw is None else _decode(where, raw, inner)
    if meta is not None and "const" in meta:
        if isinstance(raw, bool) or raw != meta["const"]:
            raise ContractError(f"{where}: expected {meta['const']!r}, got {raw!r}")
        return raw
    if hint is bool:
        if not isinstance(raw, bool):
            raise ContractError(f"{where}: expected true/false, got {raw!r}")
        return raw
    if hint is type(None):
        if raw is not None:
            raise ContractError(f"{where}: expected null, got {raw!r}")
        return None
    if hint is int:
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ContractError(f"{where}: expected an integer, got {raw!r}")
        return raw
    if hint is str:
        if not isinstance(raw, str):
            raise ContractError(f"{where}: expected a string, got {raw!r}")
        return raw
    if hint is Decimal:
        if not isinstance(raw, str) or not _DECIMAL.match(raw):
            raise ContractError(f"{where}: expected a decimal string, got {raw!r}")
        try:
            return Decimal(raw)
        except InvalidOperation as exc:  # pragma: no cover - the pattern already guards
            raise ContractError(f"{where}: bad decimal {raw!r}") from exc
    if hint is datetime:
        if not isinstance(raw, str) or not _TIME.match(raw):
            raise ContractError(f"{where}: expected a UTC time like 2026-01-02T15:04:05.000Z, "
                                f"got {raw!r}")
        try:
            return datetime.strptime(raw, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        except ValueError as exc:
            raise ContractError(f"{where}: invalid time {raw!r}") from exc
    if hint is date:
        if not isinstance(raw, str) or not _DATE.match(raw):
            raise ContractError(f"{where}: expected a date like 2026-01-02, got {raw!r}")
        try:
            return date.fromisoformat(raw)
        except ValueError as exc:
            raise ContractError(f"{where}: invalid date {raw!r}") from exc
    if isinstance(hint, type) and issubclass(hint, StrEnum):
        try:
            return hint(raw)
        except ValueError as exc:
            allowed = ", ".join(m.value for m in hint)
            raise ContractError(f"{where}: {raw!r} is not one of: {allowed}") from exc
    if hint is JsonObject:
        if not isinstance(raw, dict):
            raise ContractError(f"{where}: expected an object, got {type(raw).__name__}")
        return JsonObject(raw)
    if hint is JsonBody:
        if not isinstance(raw, dict | list):
            raise ContractError(f"{where}: expected an object or a list, got "
                                f"{type(raw).__name__}")
        return JsonBody(raw)
    if hint == Params:
        if not isinstance(raw, dict) or not all(isinstance(v, str) for v in raw.values()):
            raise ContractError(f"{where}: expected an object of strings, got {raw!r}")
        return dict(raw)
    if get_origin(hint) is tuple:
        (item,) = [a for a in get_args(hint) if a is not Ellipsis]
        if not isinstance(raw, list):
            raise ContractError(f"{where}: expected a list, got {type(raw).__name__}")
        return tuple(_decode(f"{where}[{i}]", v, item) for i, v in enumerate(raw))
    if is_dataclass(hint):
        return from_jsonable(hint, raw, where)
    raise ContractError(f"{where}: unsupported type {hint!r}")  # pragma: no cover


def from_jsonable(cls: type, raw: Any, where: str = "$") -> Any:
    """Build `cls` from decoded JSON, refusing unknown, missing and mistyped keys. Only a key
    marked `_added_later` may be absent, so a document written by an older bot (a status file
    left on disk across an update) still reads; a field's plain default never makes its key
    optional (a flatten command without `symbol` is refused, not read as "everything")."""
    if not isinstance(raw, dict):
        raise ContractError(f"{where}: expected an object, got {type(raw).__name__}")
    hints = get_type_hints(cls)
    expected = [f.name for f in fields(cls)]
    unknown = sorted(set(raw) - set(expected))
    optional = {f.name for f in fields(cls) if f.metadata.get(ADDED_AFTER_V1)}
    missing = [name for name in expected if name not in raw and name not in optional]
    if unknown:
        raise ContractError(f"{where}: unknown keys: {', '.join(unknown)}")
    if missing:
        raise ContractError(f"{where}: missing keys: {', '.join(missing)}")
    meta = {f.name: f.metadata or None for f in fields(cls)}
    computed = {f.name for f in fields(cls) if not f.init}  # rebuilt from their source field
    return cls(**{n: _decode(f"{where}.{n}", raw[n], hints[n], meta[n])
                  for n in expected if n in raw and n not in computed})


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ContractError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _no_constant(name: str) -> Any:
    raise ContractError(f"{name} is not allowed")


def parse_json(text: str | bytes) -> Any:
    """Strict JSON: no duplicate keys, no NaN/Infinity."""
    try:
        return json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_no_constant)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ContractError(f"not valid JSON ({type(exc).__name__})") from exc


def loads(cls: type, text: str | bytes) -> Any:
    return from_jsonable(cls, parse_json(text))


# ---------------------------------------------------------------- JSON Schema


def _schema(hint: Any, meta: Any = None) -> dict[str, Any]:
    inner = _optional_inner(hint)
    if inner is not None:
        return {"anyOf": [_schema(inner), {"type": "null"}]}
    if meta is not None and "const" in meta:
        kind = "string" if isinstance(meta["const"], str) else "integer"
        return {"type": kind, "const": meta["const"]}
    if hint is type(None):  # a retired key kept for the apps
        return {"type": "null"}
    if hint is bool:
        return {"type": "boolean"}
    if hint is int:
        return {"type": "integer"}
    if hint is str:
        return {"type": "string"}
    if hint is Decimal:
        return {"type": "string", "pattern": DECIMAL_PATTERN}
    if hint is datetime:
        return {"type": "string", "pattern": TIME_PATTERN}
    if hint is date:
        return {"type": "string", "pattern": DATE_PATTERN}
    if isinstance(hint, type) and issubclass(hint, StrEnum):
        return {"type": "string", "enum": [m.value for m in hint]}
    if hint == Params:
        return {"type": "object", "additionalProperties": {"type": "string"}}
    if hint is JsonObject:
        return {"type": "object"}
    if hint is JsonBody:
        return {"anyOf": [{"type": "object"}, {"type": "array"}]}
    if get_origin(hint) is tuple:
        (item,) = [a for a in get_args(hint) if a is not Ellipsis]
        return {"type": "array", "items": _schema(item)}
    if is_dataclass(hint):
        hints = get_type_hints(hint)
        # A key added after version 1 shipped may be absent (from_jsonable reads it as its
        # default), so the schema does not require it: a document from an older bot, such as
        # the apps' recorded demo day, stays valid.
        names = [f.name for f in fields(hint) if not f.metadata.get(ADDED_AFTER_V1)]
        return {
            "type": "object",
            "properties": {f.name: _schema(hints[f.name], f.metadata or None)
                           for f in fields(hint)},
            "required": names,
            "additionalProperties": False,
        }
    raise ContractError(f"no schema for {hint!r}")  # pragma: no cover


def json_schema(cls: type) -> dict[str, Any]:
    name = next(k for k, v in SCHEMA_TYPES.items() if v is cls)
    return {"$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": f"tickr:{name}", "title": cls.__name__, **_schema(cls)}


SCHEMA_DIR = Path(__file__).resolve().parent / "schema"


# ---------------------------------------------------------------- summary in plain words


def summarize(status: StatusV1 | None, age_seconds: Decimal | None, stale: bool,
              unavailable_cause: str | None) -> str:
    """The one line a person should read first: why entries are blocked, or that they are not."""
    if status is None:
        return f"Bot status unavailable: {unavailable_cause}. Entries are not possible."
    if stale:
        return (f"Bot status is {age_seconds} s old: the bot may be down. "
                "Do not trust the rest of this page.")
    if status.entry_block is not None:
        return status.entry_block.text
    return "Entries allowed."


# ---------------------------------------------------------------- atomic files


def fsync_dir(path: Path) -> None:
    """Sync a directory, so an entry just created or replaced in it survives a power cut."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_atomic(path: Path, text: str) -> None:
    """Write `text` to `path` so readers see the old file or the new one, never a partial one."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        with open(temp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()
    fsync_dir(path.parent)


def write_status(path: Path | str, status: StatusV1) -> None:
    """Called by the bot after each loop step that changes what /status shows."""
    write_atomic(Path(path), stored(status))


def read_status(path: Path | str) -> StatusV1:
    """Raises FileNotFoundError when the bot has not written a status yet, else ContractError."""
    return loads(StatusV1, Path(path).read_bytes())


def write_run_facts(path: Path | str, facts: RunFactsV1) -> None:
    """Called by the bot at its start and after each change of its run facts, never per pass."""
    write_atomic(Path(path), stored(facts))


def read_run_facts(path: Path | str) -> RunFactsV1:
    """Raises FileNotFoundError when the bot has not written one yet, else ContractError."""
    return loads(RunFactsV1, Path(path).read_bytes())


def write_account(path: Path | str, account: AccountV1) -> None:
    """Called by the bot after each successful broker read of positions and open orders."""
    write_atomic(Path(path), stored(account))


def write_quotes(path: Path | str, quotes: QuotesV1) -> None:
    """Called by the bot's quotes file thread when a quote changed."""
    write_atomic(Path(path), stored(quotes))


def read_quotes(path: Path | str) -> QuotesV1:
    """Raises FileNotFoundError when the bot has not written one yet, else ContractError."""
    return loads(QuotesV1, Path(path).read_bytes())


def write_chart_live(path: Path | str, minutes: ChartLiveV1) -> None:
    """Called by the bot's chart minutes thread."""
    write_atomic(Path(path), stored(minutes))


def read_chart_live(path: Path | str) -> ChartLiveV1:
    """Raises FileNotFoundError when the bot has not written one yet, else ContractError."""
    return loads(ChartLiveV1, Path(path).read_bytes())


def write_chart_wants(path: Path | str, wants: ChartWantsV1) -> None:
    """Called by the API when the charted symbols change."""
    write_atomic(Path(path), stored(wants))


def read_chart_wants(path: Path | str) -> ChartWantsV1:
    """Raises FileNotFoundError when the API has not written one yet, else ContractError."""
    return loads(ChartWantsV1, Path(path).read_bytes())


LIVE_ACTIVITY_STATE_VERSION = 1  # layout of the watchdog's Live Activity state file


def read_live_activity(path: Path | str) -> LiveActivityV1:
    """The Live Activity the watchdog last pushed, from its state file ([live_activity]
    state_file: {"version", "active", "content", ...}): the content only while an activity is
    live. No file: none live. Raises ContractError for any other layout, OSError when unreadable."""
    try:
        raw = parse_json(Path(path).read_bytes())
    except FileNotFoundError:
        return LiveActivityV1(False, None)
    if not isinstance(raw, dict) or raw.get("version") != LIVE_ACTIVITY_STATE_VERSION:
        raise ContractError("live activity state file: unknown layout")
    active = raw.get("active")
    if not isinstance(active, bool):
        raise ContractError("live activity state file: active is not a boolean")
    if not active:
        return LiveActivityV1(False, None)
    return LiveActivityV1(True, from_jsonable(LiveActivityContentV1, raw.get("content"),
                                              "$.content"),
                          live_activity_channels(raw.get("channels")))


def live_activity_channels(value: object) -> dict[str, str]:
    """The state file's `channels` (APNs environment -> broadcast channel id): absent or null is
    none; anything but a table of non-empty texts raises ContractError."""
    if value is None:
        return {}
    if not (isinstance(value, dict) and all(
            isinstance(env, str) and env and isinstance(channel, str) and channel
            for env, channel in value.items())):
        raise ContractError("live activity state file: channels is not a table of names")
    return dict(value)


def read_account(path: Path | str) -> AccountV1:
    """Raises FileNotFoundError when the bot has not written one yet, else ContractError."""
    return loads(AccountV1, Path(path).read_bytes())


def new_command(kind: CommandKind, now: datetime, source: str,
                symbol: str | None = None, mode: StopMode | None = None,
                account: str | None = None) -> CommandV1:
    return CommandV1(command_id=str(uuid.uuid4()), kind=kind, requested_at=now, source=source,
                     symbol=symbol, mode=mode, account=account)


def write_broker_accounts(path: Path | str, accounts: BrokerAccountsV1) -> None:
    """Called by the bot after each account-list read and each change of `switch_blocked`."""
    write_atomic(Path(path), stored(accounts))


def read_broker_accounts(path: Path | str) -> BrokerAccountsV1:
    """Raises FileNotFoundError when the bot has not written one yet, else ContractError."""
    return loads(BrokerAccountsV1, Path(path).read_bytes())


def write_broker(path: Path | str, broker: BrokerV1) -> None:
    """Called by the bot when what the broker keys show changed."""
    write_atomic(Path(path), stored(broker))


def read_broker(path: Path | str) -> BrokerV1:
    """Raises FileNotFoundError when the bot has not written one yet, else ContractError."""
    return loads(BrokerV1, Path(path).read_bytes())


def write_command(inbox: Path | str, command: CommandV1) -> Path:
    """Write one command atomically as <inbox>/<command_id>.json."""
    if not _UUID.match(command.command_id):
        raise ContractError(f"command_id {command.command_id!r} is not a lowercase uuid")
    path = Path(inbox) / f"{command.command_id}.json"
    write_atomic(path, stored(command))
    return path


@dataclass(frozen=True)
class InboxItem:
    """One file in the inbox: a command to act on (no refusal), or a refusal (bad file, expired,
    future). A refusal with its command (superseded, withdrawn) is recorded as that command's
    outcome."""

    path: Path
    command: CommandV1 | None
    refusal: str | None
    # Why a command of `HELD_KINDS` would have been refused as too old; None when it is in time.
    late: str | None = None


# Commands that only hold trading back. They never expire: one sent while the bot was down or
# restarting still takes effect when the bot next reads its inbox, so a pause or a stop is never
# lost. Everything else is refused past its age, `entry-stop` off included.
HELD_KINDS = frozenset({CommandKind.ENTRY_STOP_ON, CommandKind.STOP_BOT})
COMMAND_SUPERSEDED = "superseded by a later entry-stop off"
COMMAND_WITHDRAWN = "withdrawn before the bot read it: starts were allowed again"


def read_commands(inbox: Path | str, now: datetime, max_age_seconds: Decimal) -> list[InboxItem]:
    """Read every command file in the inbox, oldest request first; refusals come first, and
    also the commands `withdraw_stops` took out of it, as refusals with their command.

    The bot's contract for each item: journal it (command_id, kind, outcome or refusal) in one
    transaction, act on it if it has no refusal, then `retire_command`. After a crash a retired-less
    file is read again: a command_id already in the journal must be retired without acting.
    A command of `HELD_KINDS` past its age is still returned, with `late` saying so, except an
    entry-stop on that an expired entry-stop off requested later ends: neither is executed. Those
    come before the off's refusal, so a crash between the two never leaves the on alone.
    """
    inbox = Path(inbox)
    withdrawn = _withdrawn_commands(inbox)
    if not inbox.is_dir():
        return withdrawn
    refused: list[InboxItem] = []
    valid: list[InboxItem] = []
    resumed: list[tuple[datetime, str]] = []  # the expired entry-stop offs
    for path in sorted(inbox.iterdir()):
        if not _COMMAND_FILE.match(path.name):
            continue  # temp files and anything else are not commands
        try:
            command: CommandV1 = loads(CommandV1, path.read_bytes())
        except (ContractError, OSError) as exc:
            refused.append(InboxItem(path, None, "unreadable command file: "
                                           + (str(exc) if isinstance(exc, ContractError)
                                              else type(exc).__name__)))
            continue
        age = seconds_between(command.requested_at, now)
        if path.name != f"{command.command_id}.json":
            refused.append(InboxItem(path, None, "file name does not match command_id"))
        elif age < 0:
            refused.append(InboxItem(path, None, f"requested {-age} s in the future"))
        elif age > max_age_seconds:
            expired = f"expired: requested {age} s ago (limit {max_age_seconds} s)"
            if command.kind in HELD_KINDS:
                valid.append(InboxItem(path, command, None, late=expired))
            else:
                refused.append(InboxItem(path, None, expired))
                if command.kind is CommandKind.ENTRY_STOP_OFF:
                    resumed.append((command.requested_at, command.command_id))
        else:
            valid.append(InboxItem(path, command, None))
    valid.sort(key=lambda item: (item.command.requested_at, item.command.command_id))
    superseded = [item for item in valid
                  if item.late is not None and item.command.kind is CommandKind.ENTRY_STOP_ON
                  and any(off > (item.command.requested_at, item.command.command_id)
                          for off in resumed)]
    return (withdrawn
            + [InboxItem(item.path, item.command, COMMAND_SUPERSEDED) for item in superseded]
            + refused + [item for item in valid if item not in superseded])


def withdraw_stops(inbox: Path | str) -> list[str]:
    """Move every stop-bot still waiting in the inbox to `WITHDRAWN` beside it; their command
    ids. The bot records each as refused when it next reads its inbox."""
    inbox = Path(inbox)
    target = inbox.parent / WITHDRAWN
    moved: list[str] = []
    for command in pending_commands(inbox):
        if command.kind is not CommandKind.STOP_BOT:
            continue
        target.mkdir(parents=True, exist_ok=True)
        name = f"{command.command_id}.json"
        try:
            os.replace(inbox / name, target / name)
        except FileNotFoundError:
            continue  # read by the bot meanwhile
        moved.append(command.command_id)
    if moved:
        fsync_dir(target)
        fsync_dir(inbox)
    return moved


def _withdrawn_commands(inbox: Path) -> list[InboxItem]:
    folder = inbox.parent / WITHDRAWN
    return [InboxItem(folder / f"{command.command_id}.json", command, COMMAND_WITHDRAWN)
            for command in pending_commands(folder)]


def pending_commands(inbox: Path | str) -> list[CommandV1]:
    """Valid commands still waiting in the inbox (no age check), oldest first."""
    inbox = Path(inbox)
    if not inbox.is_dir():
        return []
    found: list[CommandV1] = []
    for path in sorted(inbox.iterdir()):
        if _COMMAND_FILE.match(path.name):
            try:
                found.append(loads(CommandV1, path.read_bytes()))
            except (ContractError, OSError):
                continue
    return sorted(found, key=lambda c: (c.requested_at, c.command_id))


def count_inbox(inbox: Path | str) -> int:
    inbox = Path(inbox)
    if not inbox.is_dir():
        return 0
    return sum(1 for p in inbox.iterdir() if _COMMAND_FILE.match(p.name))


def retire_command(item: InboxItem, processed_dir: Path | str) -> Path:
    """Move a journaled command out of the inbox (atomic rename on the same file system)."""
    processed = Path(processed_dir)
    processed.mkdir(parents=True, exist_ok=True)
    target = processed / item.path.name
    os.replace(item.path, target)
    fsync_dir(item.path.parent)
    fsync_dir(processed)
    return target


def write_schemas(directory: Path = SCHEMA_DIR) -> None:
    """Regenerate the committed schema files: `python -m tickr.api.contract`."""
    directory.mkdir(parents=True, exist_ok=True)
    for name, cls in SCHEMA_TYPES.items():
        text = json.dumps(json_schema(cls), indent=2) + "\n"
        (directory / f"{name}.schema.json").write_text(text, "utf-8")


if __name__ == "__main__":
    write_schemas()
