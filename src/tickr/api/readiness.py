"""GET /readiness: the readiness view for enabling another environment (readiness-v1), read-only.

Every `[environments.<name>]` section is evaluated as if it were loaded, without switching to
it: `trading_gate()` itself runs on a copy of the loaded config whose `[run] environment` names
that section, so the view shows exactly what the gate would say to a bot started now (the API
itself runs no broker key) and never re-implements it. The authorization record is
shown field by field next to the gate's own authorization check; its `statement` is never served.

The checklist only informs. Which environments it is about comes from the config alone: those
with `requires_owner_authorization`. Code never names an environment (CLAUDE.md rule 5). The
evidence checks (clean days, today's preflight, the watchdog) are of the loaded environment,
where the bot runs now.

Nothing here writes: not the config, not the authorization file (`tickr
authorize-environment` writes it, live/authorize.py),
not the bot's files. Credential variables are checked by NAME for presence only (rule 4); the API
process holds no broker credential, so what it cannot see itself the latest preflight's record says.
"""

from __future__ import annotations

import json
import os
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path

from tickr.api import contract as api
from tickr.api import reasons
from tickr.api.causes import safe_cause
from tickr.api.history import HistoryUnavailable
from tickr.api.system import _read_json, morning_check
from tickr.calendar import ny_date_of
from tickr.config import (
    Config,
    EnvironmentConfig,
    GateResult,
    _authorization_valid,
    committed_key,
    config_digests,
    trading_gate,
)
from tickr.runtime import watchdog
from tickr.runtime.preflight import RECORD_SCHEMA_VERSION, keys_present, record_path

NOT_HELD = ("this process holds none of them (the API job is started without broker "
            "credentials) and no preflight has recorded whether they are set")
NOT_ALL_SET = "not all of them are set"
NEVER_STARTED = "the watchdog has not started yet"
NOT_RUNNING = "the watchdog started today and was stopped"
PREFLIGHT_FAILED = (api.PreflightOutcome.FAILED, api.PreflightOutcome.CONFIG_INVALID)

# Counts the loaded environment's clean days now; raises HistoryUnavailable (or OSError) when
# history cannot be read. The server passes its History reader.
CleanDays = Callable[[date], int]


@dataclass(frozen=True)
class ReadinessSettings:
    config: Config  # as the API process loaded it: its digest is what a record must carry
    clean_days: int  # [api] readiness_clean_days
    preflight_record: Path
    watchdog_journal: Path
    watchdog_running: Path  # there from the watchdog's start until a stop signal ends it

    @classmethod
    def from_config(cls, config: Config) -> ReadinessSettings:
        return cls(config=config, clean_days=config.api.readiness_clean_days,
                   preflight_record=record_path(config),
                   watchdog_journal=config.root / config.run.data_dir
                   / config.runtime.watchdog_journal_file,
                   watchdog_running=config.root / config.run.data_dir
                   / config.runtime.watchdog_running_file)


def readiness_document(settings: ReadinessSettings, served_at: datetime,
                       clean_days: CleanDays, environ: Mapping[str, str] = os.environ,
                       ) -> api.ReadinessV1:
    cfg = settings.config
    today = ny_date_of(served_at)
    recorded, recorded_day = _recorded_keys(settings.preflight_record)
    todays = recorded if recorded_day == today else {}
    environments = tuple(_environment(cfg, name, environ, todays) for name in cfg.environments)
    checklist = [_clean(settings, today, clean_days), _preflight(settings, today),
                 _safeguard(settings, today)]
    for env in environments:
        if env.requires_owner_authorization:
            checklist += _target(env, recorded_day if env.name in recorded else None)
    return api.ReadinessV1(
        served_at=served_at, environment=cfg.environment_name,
        config_digest=config_digests(cfg).fixed,
        gate=_gate(trading_gate(cfg, started_now=True)), environments=environments,
        checklist=tuple(checklist))


def _as_loaded(cfg: Config, name: str) -> Config:
    """The loaded config with `name` as its environment: nothing else changes."""
    return replace(cfg, run=replace(cfg.run, environment=name))


def _gate(result: GateResult) -> api.Gate:
    reason = reasons.gate_reason(result.cause)
    return api.Gate(result.open, result.cause, reason.code, reason.params)


def _recorded_keys(record: Path) -> tuple[dict[str, bool], date | None]:
    """What the latest preflight, which runs with the credentials, recorded per environment, and
    the New York day it ran on; nothing when there is no record, it cannot be read, or it is
    from before it said so."""
    try:
        body = _read_json(record, RECORD_SCHEMA_VERSION)
        if body is None or not isinstance(body.get("keys_present"), dict):
            return {}, None
        day = date.fromisoformat(body["ny_date"])
    except (OSError, ValueError, KeyError, TypeError):
        return {}, None
    return {n: said for n, said in body["keys_present"].items() if isinstance(said, bool)}, day


def _environment(cfg: Config, name: str, environ: Mapping[str, str],
                 recorded: Mapping[str, bool]) -> api.EnvironmentReadinessV1:
    env = cfg.environments[name]
    as_loaded = _as_loaded(cfg, name)
    held = keys_present(cfg.webull_connections[name], environ)
    return api.EnvironmentReadinessV1(
        name=name, loaded=name == cfg.environment_name, trading_enabled=env.trading_enabled,
        requires_owner_authorization=env.requires_owner_authorization,
        keys_present=recorded.get(name) if held is None else held,
        gate=_gate(trading_gate(as_loaded, started_now=True)),
        authorization=(_authorization(as_loaded, env) if env.requires_owner_authorization
                       else None))


def _shown(value: object) -> str | None:
    return None if value is None else str(value)


def _authorization(cfg: Config, env: EnvironmentConfig) -> api.AuthorizationRecordV1:
    """The gate's own check, plus what the file says (never its statement)."""
    # Bound to the committed broker key when keys come from the site: the same state the gate
    # reads; a state that closes the gate is the cause shown.
    state = committed_key(cfg, env) if env.credential_state_file else None
    check = state if isinstance(state, GateResult) else _authorization_valid(
        cfg, env, None if state is None else state.bound)
    path = cfg.root / env.authorization_file if env.authorization_file else None
    present = path is not None and path.is_file()
    record: dict[str, object] = {}
    if path is not None and present:
        try:
            record = tomllib.loads(path.read_text("utf-8"))
        except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
            record = {}  # the gate's cause says why
    digest = record.get("config_digest")
    reason = reasons.gate_reason(check.cause)
    return api.AuthorizationRecordV1(
        file=env.authorization_file, present=present,
        environment=_shown(record.get("environment")),
        approved_on=_shown(record.get("approved_on")),
        digest_matches=None if digest is None else digest == config_digests(cfg).fixed,
        valid=check.open, cause=check.cause, code=reason.code, params=reason.params)


def _check(code: api.ReadinessCode, environment: str, state: api.ReadinessState,
           value: str | None = None, cause: str | None = None) -> api.ReadinessCheckV1:
    return api.ReadinessCheckV1(code, environment, state, value, cause)


PASS, FAIL, UNKNOWN = api.ReadinessState.PASS, api.ReadinessState.FAIL, api.ReadinessState.UNKNOWN


def _clean(settings: ReadinessSettings, today: date,
           clean_days: CleanDays) -> api.ReadinessCheckV1:
    name = settings.config.environment_name
    try:
        count = clean_days(today)
    except (HistoryUnavailable, OSError) as exc:
        return _check(api.ReadinessCode.CLEAN_DAYS, name, UNKNOWN,
                      cause=safe_cause(exc))
    value = f"{count} / {settings.clean_days}"
    if count >= settings.clean_days:
        return _check(api.ReadinessCode.CLEAN_DAYS, name, PASS, value)
    return _check(api.ReadinessCode.CLEAN_DAYS, name, FAIL, value,
                  f"{count} clean days of {settings.clean_days}")


def _preflight(settings: ReadinessSettings, today: date) -> api.ReadinessCheckV1:
    name = settings.config.environment_name
    morning, cause = morning_check(settings.preflight_record)
    if morning is None:
        return _check(api.ReadinessCode.PREFLIGHT, name, UNKNOWN, cause=cause)
    value = morning.day.isoformat()
    if morning.day != today:
        return _check(api.ReadinessCode.PREFLIGHT, name, UNKNOWN, value,
                      f"the latest preflight ran on {value}, not today")
    if morning.outcome is api.PreflightOutcome.READY:
        return _check(api.ReadinessCode.PREFLIGHT, name, PASS, value)
    if morning.outcome in PREFLIGHT_FAILED:
        return _check(api.ReadinessCode.PREFLIGHT, name, FAIL, value,
                      f"preflight {morning.outcome.value}: {morning.cause}")
    return _check(api.ReadinessCode.PREFLIGHT, name, UNKNOWN, value,
                  f"preflight {morning.outcome.value}")


def _watchdog_started_day(path: Path) -> date | None:
    """The New York date of the watchdog's latest start on a session day, from its journal; None
    when there is none. Raises when a line cannot be read."""
    try:
        lines = path.read_text("utf-8").splitlines()
    except FileNotFoundError:
        return None
    started: date | None = None
    for line in lines:
        if not line.strip():
            continue
        record = json.loads(line)
        if record["record"] == watchdog.START and "no_session" not in record:
            started = date.fromisoformat(record["day"])
    return started


def _safeguard(settings: ReadinessSettings, today: date) -> api.ReadinessCheckV1:
    name = settings.config.environment_name
    try:
        started = _watchdog_started_day(settings.watchdog_journal)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return _check(api.ReadinessCode.UNATTENDED_SAFEGUARD, name, UNKNOWN,
                      cause=f"watchdog journal unreadable ({type(exc).__name__})")
    if started is None:
        return _check(api.ReadinessCode.UNATTENDED_SAFEGUARD, name, FAIL, cause=NEVER_STARTED)
    value = started.isoformat()
    if started == today and not settings.watchdog_running.is_file():
        return _check(api.ReadinessCode.UNATTENDED_SAFEGUARD, name, FAIL, value, NOT_RUNNING)
    if started == today:
        return _check(api.ReadinessCode.UNATTENDED_SAFEGUARD, name, PASS, value)
    return _check(api.ReadinessCode.UNATTENDED_SAFEGUARD, name, UNKNOWN, value,
                  f"the watchdog last started on {value}, not today")


def _target(env: api.EnvironmentReadinessV1,
            recorded_day: date | None) -> list[api.ReadinessCheckV1]:
    """The checks of one environment that requires owner authorization. `recorded_day`: when a
    preflight last recorded whether its keys are set; an earlier day's answer proves nothing
    about today, so only its date is shown."""
    name = env.name
    keys = (_check(api.ReadinessCode.KEYS, name, PASS) if env.keys_present else
            _check(api.ReadinessCode.KEYS, name, FAIL, cause=NOT_ALL_SET)
            if env.keys_present is False else
            _check(api.ReadinessCode.KEYS, name, UNKNOWN, cause=NOT_HELD)
            if recorded_day is None else
            _check(api.ReadinessCode.KEYS, name, UNKNOWN, recorded_day.isoformat(),
                   f"a preflight last checked them on {recorded_day.isoformat()}, not today"))
    enabled = (_check(api.ReadinessCode.TRADING_ENABLED, name, PASS) if env.trading_enabled
               else _check(api.ReadinessCode.TRADING_ENABLED, name, FAIL,
                           cause=f"[environments.{name}] trading_enabled is false"))
    record = env.authorization
    if record is None:  # pragma: no cover - only environments that require one come here
        raise ValueError(f"{name} requires no owner authorization")
    authorization = (_check(api.ReadinessCode.AUTHORIZATION, name, PASS) if record.valid else
                     _check(api.ReadinessCode.AUTHORIZATION, name, FAIL, cause=record.cause))
    return [keys, enabled, authorization]
