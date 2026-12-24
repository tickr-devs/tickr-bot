"""GET /flow: the day's pipeline from screeners to broker stops, from records only.

Read-only. Sources (docs/api.md, "GET /flow"):
- screener chips, the screeners and universe stages: the day's captured `screener.jsonl` (every
  discovery pass, in the regular session and in an extended one the active strategy decides
  in); each chip's universe outcome is the one the bot recorded in `discovery.jsonl`
  (`recorded_outcomes`), so a later change of the allowed lists never rewrites a past day. A
  symbol no record made since its latest row names (its pass is still running or failed before
  its record, or it is the second symbol of a conflicting instrument) is judged here with the
  discovery code itself (`merge`, `universe_cause`) and the configured allowed lists; its row's
  exchange code is first read in the allowed lists' words (listing-exchange MICs), since days
  captured from another list provider name the same exchanges in that provider's codes
  (`LISTING_MIC`);
- strategy and risk stages: the decision file (active strategy);
- order and stop stages: the bot database (trades, orders, journal), via `History.entries`;
- reconcile: the bot's account and status files, which hold only the latest state.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from operator import itemgetter
from pathlib import Path
from typing import Any, NamedTuple

from tickr.api import contract as api
from tickr.api.causes import RowRefused, safe_cause
from tickr.archive import GZ_SUFFIX, complete_lines, existing, lines_from, open_text
from tickr.calendar import ny_date_of
from tickr.data.base import ScreenerKind, ScreenerRow, ScreenerSession
from tickr.data.capture import SCREENER_FILE, CaptureError
from tickr.data.discovery import DiscoverySettings, Instrument, merge, universe_cause
from tickr.research.records import Admission, DecisionRecord
from tickr.strategy.base import Verdict

_RECORD_KEYS = frozenset({"kind", "rank", "instrument_id", "symbol", "exchange_code", "currency",
                          "security_type", "fields", "provider", "receipt_time"})
# A discovery pass outside the regular session also names the session its lists rank by.
_SESSION_KEY = "session"
_EXTENDED_SESSIONS = frozenset({ScreenerSession.PRE.value, ScreenerSession.POST.value})
_TEXTS = itemgetter("instrument_id", "symbol", "exchange_code", "currency")
_TEXT_ONLY = frozenset({str})
_WRONG_TYPE = "a screener record field has the wrong type"
# Where a captured line is cut (`_Lines`): between these texts stand the parts of one row.
_CUT_FIELDS, _CUT_ID = '"fields":{', '},"instrument_id":'
_CUT_RANK, _CUT_TIME, _CUT_TYPE = ',"rank":', ',"receipt_time":', ',"security_type":'
_ANY_TIME = "2000-01-01T00:00:00+00:00"  # stands in for the time of a line's repeated parts
_KIND_ORDER = {kind: index for index, kind in enumerate(ScreenerKind)}
PERCENT = Decimal(100)
PRICE, PRE_CLOSE = "price", "pre_close"  # list row keys (data/massive_lists.py)
CONFLICTING = "CONFLICTING_ROWS: listed under an instrument with conflicting rows"
PAST_DAY = "only the latest {} is kept; it is not recorded per day"
# Listing-exchange MIC of each exchange code the retired Webull screener lists carried (their
# instrument profiles' `exchange_code`, docs/webull-facts.md: Nasdaq NSQ/NMS/NAS, NYSE NYSE/NYS,
# NYSE American ASE, NYSE Arca PSE). Days captured before the lists came from Massive hold these
# codes, and `[market_data] allowed_exchanges` names MICs only: judged as written, every row of
# such a day read as an exchange the universe refuses. A code missing here stays as captured and
# is refused, as that day's own allowed list refused it.
WEBULL_PROVIDER = "webull"
LISTING_MIC = {"NSQ": "XNAS", "NMS": "XNAS", "NAS": "XNAS", "NYSE": "XNYS", "NYS": "XNYS",
               "ASE": "XASE", "PSE": "ARCX"}


def screener_path(capture: Path, day: date) -> Path | None:
    """The day's screener capture, plain or archived; None when there is none."""
    return existing(capture / day.isoformat() / SCREENER_FILE)


def _receipt_time(text: Any) -> datetime:
    at = datetime.fromisoformat(text)
    if at.tzinfo is None:
        raise RowRefused("receipt_time has no UTC offset")
    return at


def _row(raw: Any, receipt_time: Callable[[Any], datetime]) -> tuple[datetime, ScreenerRow]:
    if not isinstance(raw, dict) or set(raw) - {_SESSION_KEY} != _RECORD_KEYS:
        raise RowRefused("not a captured screener record")
    if _SESSION_KEY in raw and raw[_SESSION_KEY] not in _EXTENDED_SESSIONS:
        raise RowRefused("a screener record names an unknown session")
    fields = raw["fields"]
    if (not _TEXT_ONLY.issuperset(map(type, _TEXTS(raw)))
            or not isinstance(raw["security_type"], str | None)
            or not isinstance(raw["rank"], int) or isinstance(raw["rank"], bool)
            or not isinstance(fields, dict)
            or not _TEXT_ONLY.issuperset(map(type, fields.values()))):
        raise RowRefused(_WRONG_TYPE)
    at = receipt_time(raw["receipt_time"])
    return at, ScreenerRow(ScreenerKind(raw["kind"]), raw["rank"], raw["instrument_id"],
                           raw["symbol"], listing_exchange(raw["provider"], raw["exchange_code"]),
                           raw["currency"], raw["security_type"], fields)


class _Fields(Mapping[str, str]):
    """A captured row's `fields`, parsed when first read: a day's lists hold hundreds of rows
    per symbol and only the latest one's price is ever shown. Text that is not an object of
    texts raises RowRefused then."""

    __slots__ = ("_read", "_text")

    def __init__(self, text: str) -> None:
        self._text = text
        self._read: dict[str, str] | None = None

    def _fields(self) -> dict[str, str]:
        if self._read is None:
            try:
                found = json.loads(self._text)
            except ValueError as exc:
                raise RowRefused(f"screener record fields: {safe_cause(exc)}") from exc
            if not isinstance(found, dict) or not _TEXT_ONLY.issuperset(map(type, found.values())):
                raise RowRefused(_WRONG_TYPE)
            self._read = found
        return self._read

    def __getitem__(self, key: str) -> str:
        return self._fields()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._fields())

    def __len__(self) -> int:
        return len(self._fields())


class _Lines:
    """The rows of captured lines, without decoding again what earlier lines already said. A
    line as `CaptureWriter` writes it (sorted keys, no spaces) is cut at four of its key names;
    a cut never falls inside a value, where JSON writes a quote as `\\"`. What names the
    instrument and the list repeats all day, the receipt time for one read of a list: each
    distinct text goes through `_row` once. The fields are parsed when read (`_Fields`). A line
    written any other way is decoded whole, and so is one with a brace among its fields: two
    records run together by a torn write, or a key between the fields and the instrument, always
    leave one there. Fields that are not texts are refused only in a row
    whose fields are read, a symbol's latest: no other row's decide anything."""

    def __init__(self) -> None:
        self._rows = lru_cache(maxsize=None)(self._template)  # a few per symbol and list
        # The rows of one screener read (hundreds) repeat its receipt time: parsed once.
        self._receipt_time = lru_cache(maxsize=1)(_receipt_time)
        self._time = lru_cache(maxsize=1)(lambda text: _receipt_time(json.loads(text)))
        self._ranks = lru_cache(maxsize=None)(_rank)

    def row(self, text: str) -> tuple[datetime, ScreenerRow]:
        head, cut_fields, rest = text.partition(_CUT_FIELDS)
        fields, cut_id, rest = rest.partition(_CUT_ID)
        listed, cut_rank, rest = rest.partition(_CUT_RANK)
        rank, cut_time, rest = rest.partition(_CUT_TIME)
        at, cut_type, tail = rest.partition(_CUT_TYPE)
        if (not (cut_fields and cut_id and cut_rank and cut_time and cut_type)
                or "{" in fields or "}" in fields):
            return _row(json.loads(text), self._receipt_time)
        same = self._rows(head, listed, tail)
        return self._time(at), ScreenerRow(
            same.kind, self._ranks(rank), same.instrument_id, same.symbol, same.exchange_code,
            same.currency, same.security_type, _Fields(f"{{{fields}}}"))

    @staticmethod
    def _template(head: str, listed: str, tail: str) -> ScreenerRow:
        """The row of a line with these parts; its rank, time and fields are not the line's."""
        text = "".join((head, _CUT_FIELDS, _CUT_ID, listed, _CUT_RANK, "1", _CUT_TIME,
                        json.dumps(_ANY_TIME), _CUT_TYPE, tail))
        return _row(json.loads(text), _receipt_time)[1]


def _rank(text: str) -> int:
    rank = json.loads(text)
    if type(rank) is not int:
        raise RowRefused(_WRONG_TYPE)
    return rank


def listing_exchange(provider: object, code: str) -> str:
    """A captured row's exchange code in the allowed lists' words (`LISTING_MIC`)."""
    if provider == WEBULL_PROVIDER:
        return LISTING_MIC.get(code, code)
    return code


class _Passes:
    """Splits captured screener lines into discovery passes as they arrive. The rows of one
    screener read share a receipt time, and a pass reads the screeners in `ScreenerKind`
    order, so a pass starts at a read whose kind does not come after the previous read's."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lines = 0  # lines consumed, for error messages
        self._previous: tuple[ScreenerKind, datetime] | None = None
        self._parse = _Lines()

    @property
    def last_read_at(self) -> datetime | None:
        """Receipt time of the last row added."""
        return None if self._previous is None else self._previous[1]

    def add(self, text: str, passes: list[list[ScreenerRow]]) -> bool:
        """Parse one line into `passes`; True when it opened a new pass. Raises CaptureError."""
        self.lines += 1
        if not text.strip():
            return False
        try:
            at, row = self._parse.row(text)
        except (ValueError, TypeError) as exc:  # JSONDecodeError is a ValueError
            raise CaptureError(f"line {self.lines}: {safe_cause(exc)}") from exc
        read = (row.kind, at)
        previous = self._previous
        opened = previous is None or (read != previous
                                      and _KIND_ORDER[row.kind] <= _KIND_ORDER[previous[0]])
        if opened:
            passes.append([])
        passes[-1].append(row)
        self._previous = read
        return opened


def read_passes(path: Path, *, open_tail: bool) -> list[list[ScreenerRow]]:
    """The discovery passes of a captured screener.jsonl, oldest first (see `_Passes`). With
    `open_tail` a last line without its newline is not read yet. Raises CaptureError."""
    passes: list[list[ScreenerRow]] = []
    splitter = _Passes(path)
    with open_text(path) as handle:  # plain or archived (.gz)
        for text in complete_lines(handle, open_tail):
            splitter.add(text, passes)
    return passes


def row_price(row: ScreenerRow) -> Decimal | None:
    """The provider row's price as recorded; None when it has none or it is not a positive
    number."""
    try:
        price = Decimal(row.fields.get(PRICE) or "")
    except InvalidOperation:
        return None
    return price if price.is_finite() and price > 0 else None


def change_pct(row: ScreenerRow, places: int) -> tuple[Decimal | None, str | None]:
    """(price - pre_close) / pre_close x 100 of the provider row, rounded half-even to
    `places`; (None, cause) when the row cannot give it."""
    values = []
    for key in (PRICE, PRE_CLOSE):
        text = row.fields.get(key)
        if text is None:
            return None, f"the captured row has no {key}"
        try:
            value = Decimal(text)
        except InvalidOperation:
            return None, f"the captured {key} is not a number: {text!r}"
        if not value.is_finite():
            return None, f"the captured {key} is not a number: {text!r}"
        values.append(value)
    price, pre_close = values
    if pre_close <= 0:
        return None, f"the captured pre_close is not positive: {pre_close}"
    return ((price - pre_close) / pre_close * PERCENT).quantize(Decimal(1).scaleb(-places)), None


class _ChipState:
    """What `chips` needs from the passes folded so far: per symbol its screeners with
    its latest rank in each, its latest row, the universe outcome of its latest pass, and where
    it was last listed (pass number, first position in that pass) for the
    most-recently-listed-first order."""

    def __init__(self) -> None:
        self.latest: dict[str, ScreenerRow] = {}
        self.outcome: dict[str, str | None] = {}
        self.listed: dict[str, tuple[int, int]] = {}
        self.ranks: dict[str, dict[ScreenerKind, int]] = {}  # latest per screener that listed it
        self.passes = 0
        # The universe filter's answer per (exchange, currency, security type), under the one
        # `settings` a state is folded with.
        self.judged: dict[tuple[str, str, str | None], str | None] = {}

    def copy(self) -> _ChipState:
        state = _ChipState()
        state.latest, state.outcome = dict(self.latest), dict(self.outcome)
        state.listed, state.passes = dict(self.listed), self.passes
        state.ranks = {k: dict(v) for k, v in self.ranks.items()}
        return state

    def fold(self, rows: Sequence[ScreenerRow], settings: DiscoverySettings) -> None:
        found = self._outcomes(rows, settings)
        number = self.passes
        seen: set[str] = set()
        for position, row in enumerate(rows):
            symbol = row.symbol
            if symbol not in seen:
                seen.add(symbol)
                self.listed[symbol] = (number, position)
                self.outcome[symbol] = found.get(symbol, CONFLICTING)
                if symbol not in self.ranks:
                    self.ranks[symbol] = {}
            self.ranks[symbol][row.kind] = row.rank
            self.latest[symbol] = row
        self.passes += 1

    def _outcomes(self, rows: Sequence[ScreenerRow],
                  settings: DiscoverySettings) -> dict[str, str | None]:
        """Each symbol's universe outcome in one pass. `merge` decides only a pass whose rows
        conflict (one instrument id with two identities, or one symbol under two ids). Without
        a conflict it would keep every identity as listed, and the outcome then depends only on
        the exchange, currency and security type: a day has a few of those and up to 900,000
        rows."""
        identities: dict[str, tuple[str, str, str, str | None]] = {}
        ids: dict[str, str] = {}
        for row in rows:
            identity = (row.symbol, row.exchange_code, row.currency, row.security_type)
            if (identities.setdefault(row.instrument_id, identity) != identity
                    or ids.setdefault(row.symbol, row.instrument_id) != row.instrument_id):
                break
        else:
            return {symbol: self._universe(iid, *identities[iid], settings)
                    for symbol, iid in ids.items()}
        instruments, rejections = merge(rows)
        found: dict[str, str | None] = {r.symbol: f"{r.cause}: {r.measured}"
                                        for r in rejections}
        found.update((i.symbol, self._universe(i.instrument_id, i.symbol, i.exchange_code,
                                               i.currency, i.security_type, settings))
                     for i in instruments)
        return found

    def _universe(self, instrument_id: str, symbol: str, exchange: str, currency: str,
                  security_type: str | None, settings: DiscoverySettings) -> str | None:
        key = (exchange, currency, security_type)
        if key not in self.judged:
            refusal = universe_cause(Instrument(instrument_id, symbol, *key, ()), settings)
            self.judged[key] = None if refusal is None else f"{refusal.cause}: {refusal.measured}"
        return self.judged[key]

    def chips(self, places: int) -> tuple[api.FlowChipV1, ...]:
        order = sorted(self.listed, key=lambda s: (-self.listed[s][0], self.listed[s][1]))
        result = []
        for symbol in order:
            change, cause = change_pct(self.latest[symbol], places)
            sources = tuple(k for k in ScreenerKind if k in self.ranks[symbol])
            result.append(api.FlowChipV1(
                symbol=symbol, sources=sources,
                change_pct=change, change_cause=cause, excluded_cause=self.outcome[symbol],
                ranks=tuple(api.SymbolSourceV1(k, self.ranks[symbol][k]) for k in sources),
                price=row_price(self.latest[symbol])))
        return tuple(result)


def chips(passes: Sequence[Sequence[ScreenerRow]], settings: DiscoverySettings,
          places: int) -> tuple[api.FlowChipV1, ...]:
    """One chip per symbol listed that day, most recently listed first (within a pass in read
    order: screener, then rank). The universe outcome and the change come from the latest
    pass and row that listed the symbol; `sources` from every pass."""
    state = _ChipState()
    for rows in passes:
        state.fold(rows, settings)
    return state.chips(places)


class UniverseOutcome(NamedTuple):
    """The universe filter's answer in one recorded discovery pass."""

    refusal: str | None  # `CAUSE: measured`; None when the symbol passed
    at: datetime  # the end of that pass


def recorded_outcomes(chip_list: tuple[api.FlowChipV1, ...], listed_at: Mapping[str, datetime],
                      recorded: Mapping[str, UniverseOutcome]) -> tuple[api.FlowChipV1, ...]:
    """`chip_list` with the universe outcome the bot recorded that day in place of the one
    judged here. A record that ended before the symbol's latest row (`listed_at`) is of an
    earlier pass and says nothing about that row: the chip keeps its own outcome."""
    def judged(chip: api.FlowChipV1) -> api.FlowChipV1:
        outcome = recorded.get(chip.symbol)
        if (outcome is None or outcome.at < listed_at[chip.symbol]
                or outcome.refusal == chip.excluded_cause):
            return chip
        return replace(chip, excluded_cause=outcome.refusal)

    return tuple(judged(c) for c in chip_list)


class ScreenerChips:
    """`chips` of one day's captured screeners, read incrementally. The bot appends a pass
    about once a minute while the apps read GET /flow every few seconds; parsing and folding
    the whole day's capture on every change grew with the day (2026-11-16: 18 MB by 10:15 ET,
    seconds per read, GET /flow timing out under load). Now only the bytes appended since the
    last read are parsed and only finished passes are folded; the open last pass is folded on
    a copy. A file that is replaced, shrinks or is archived (its .gz twin) is read anew from
    the start. Raises CaptureError like `read_passes`."""

    def __init__(self, settings: DiscoverySettings, places: int) -> None:
        self.settings = settings
        self.places = places
        self._lock = threading.Lock()
        self._reset(None)

    def _reset(self, identity: tuple[object, ...] | None) -> None:
        self._identity = identity
        self._offset = 0  # bytes of the file consumed (complete lines only)
        self._state = _ChipState()  # finished passes
        self._open: list[list[ScreenerRow]] = []  # the last pass, still being written
        self._splitter: _Passes | None = None
        self._key: tuple[object, ...] | None = None
        self._chips: tuple[api.FlowChipV1, ...] = ()
        self._rows_at: dict[str, datetime] = {}  # receipt time of each symbol's latest row
        self._listed_at: dict[str, datetime] = {}  # the same, as of `_chips`

    def release_past(self) -> None:
        """Drop the fold of a past day's file (one read without `open_tail`); today's is kept."""
        with self._lock:
            if self._identity is not None and not self._identity[-1]:
                self._reset(None)

    def chips(self, path: Path | None, open_tail: bool) -> tuple[api.FlowChipV1, ...]:
        return self.listed(path, open_tail)[0]

    def listed(self, path: Path | None,
               open_tail: bool) -> tuple[tuple[api.FlowChipV1, ...], Mapping[str, datetime]]:
        """The chips, and the receipt time of each one's latest row."""
        if path is None:
            return chips([], self.settings, self.places), {}
        with self._lock:
            try:
                path = existing(path) or path  # archived meanwhile: its .gz twin
                stat = path.stat()
                identity = (str(path), stat.st_dev, stat.st_ino, open_tail)
                if identity != self._identity or stat.st_size < self._offset:
                    self._reset(identity)
                key = (stat.st_mtime_ns, stat.st_size)
                if key != self._key:
                    self._read(path, open_tail)
                    state = self._state.copy() if self._open else self._state
                    for rows in self._open:
                        state.fold(rows, self.settings)
                    try:
                        self._chips = state.chips(self.places)
                    except RowRefused as exc:  # the latest row's fields (`_Fields`)
                        raise CaptureError(safe_cause(exc)) from exc
                    self._listed_at = dict(self._rows_at)
                    self._key = key
            except OSError as exc:
                raise CaptureError(f"capture file unreadable ({type(exc).__name__})") from exc
            except CaptureError:
                self._reset(None)  # read the file anew next time
                raise
            return self._chips, self._listed_at

    def _read(self, path: Path, open_tail: bool) -> None:
        if self._splitter is None:
            self._splitter = _Passes(path)
        if path.name.endswith(GZ_SUFFIX):  # archived: read once, never appended to
            if self._offset:
                return
            with open_text(path) as handle:
                for text in complete_lines(handle, open_tail=False):
                    self._add(text)
            self._offset = path.stat().st_size
            return
        for raw in lines_from(path, self._offset, open_tail):  # never the whole file at once
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise CaptureError(f"capture file is not UTF-8 ({type(exc).__name__})") from exc
            self._add(text)
            self._offset += len(raw)

    def _add(self, text: str) -> None:
        """Parse one line; fold the pass it finished, if any. Raises CaptureError (the caller
        then reads the file anew)."""
        assert self._splitter is not None
        opened = self._splitter.add(text, self._open)
        at = self._splitter.last_read_at
        if at is not None:
            self._rows_at[self._open[-1][-1].symbol] = at
        if opened and len(self._open) > 1:
            finished = self._open.pop(0)
            self._state.fold(finished, self.settings)


def reconcile(day: date, today: date, status_path: Path,
              account_path: Path) -> api.FlowReconcileV1:
    """Agreement from the account file and fences from the status file, each only when that
    file was written on `day`; otherwise null with the cause."""
    agreement = read_at = mismatch = fences = None
    agreement_cause = fences_cause = None
    if day != today:
        agreement_cause = PAST_DAY.format("reconciliation")
        fences_cause = PAST_DAY.format("status")
    else:
        try:
            account = api.read_account(account_path)
        except FileNotFoundError:
            agreement_cause = "the bot has not written an account file"
        except (api.ContractError, OSError) as exc:
            agreement_cause = f"account file is invalid ({safe_cause(exc)})"
        else:
            if ny_date_of(account.read_at) != day:
                agreement_cause = f"the latest broker read was on {ny_date_of(account.read_at)}"
            else:
                agreement = (api.Agreement.MATCH if account.matches_records
                             else api.Agreement.MISMATCH)
                read_at, mismatch = account.read_at, account.mismatch
        try:
            status = api.read_status(status_path)
        except FileNotFoundError:
            fences_cause = "the bot has not written a status file"
        except (api.ContractError, OSError) as exc:
            fences_cause = f"status file is invalid ({safe_cause(exc)})"
        else:
            if ny_date_of(status.written_at) != day:
                fences_cause = f"the latest status was written on {ny_date_of(status.written_at)}"
            else:
                fences = status.fences
    return api.FlowReconcileV1(agreement, agreement_cause, read_at, mismatch, fences,
                               fences_cause)


# A trade's stop that protected it: a broker stop seen working, or outside the regular session
# the stop the bot watched itself.
PROTECTED = frozenset({api.FlowStopState.VERIFIED, api.FlowStopState.WATCHED})


def flow_document(environment: str, day: date, chip_list: tuple[api.FlowChipV1, ...],
                  records: tuple[DecisionRecord, ...], stops: tuple[api.FlowStopV1, ...],
                  reconciled: api.FlowReconcileV1) -> api.FlowV1:
    """`records`: the active strategy's records of `day`; `stops`: one per trade whose entry
    filled that day (`History.entries`). The order and stop stages count trades (a symbol
    bought twice is two), the earlier stages symbols; every stage lists distinct symbols."""
    protected = [s for s in stops if s.state in PROTECTED]
    verified = [s.symbol for s in protected]
    stages = (
        (api.FlowStage.SCREENERS, [c.symbol for c in chip_list]),
        (api.FlowStage.UNIVERSE, [c.symbol for c in chip_list if c.excluded_cause is None]),
        (api.FlowStage.STRATEGY, [r.symbol for r in records]),
        (api.FlowStage.RISK, [r.symbol for r in records if r.decision.verdict is Verdict.ENTER
                              and r.admission is Admission.TAKEN]),
        (api.FlowStage.ORDER, [s.symbol for s in stops]),
        (api.FlowStage.STOP, verified),
    )
    trades = {api.FlowStage.ORDER: len(stops), api.FlowStage.STOP: len(protected)}
    return api.FlowV1(
        environment=environment, day=day, chips=chip_list,
        stages=tuple(api.FlowStageV1(stage, trades.get(stage, len(set(symbols))),
                                     tuple(sorted(set(symbols))))
                     for stage, symbols in stages),
        stops=stops, reconcile=reconciled)
