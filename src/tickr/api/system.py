"""GET /system: the apps' System card (read-only).

The links (the status file's last broker read, from Webull, and the Massive stream's health), the
latest preflight (its record file, written by the preflight and bot jobs), model training (the
training job's own progress file) and `model`: the trained model's switch and bundle from
`[model]`, and its state only where the API can know it. Nothing here is written, and the bot
neither reads nor writes anything for it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from tickr.api import contract as api
from tickr.config import Config
from tickr.runtime.preflight import RECORD_SCHEMA_VERSION, record_path

NO_PREFLIGHT = "no preflight recorded yet"
NO_TRAINING = "no training job is reporting"
NO_HOST = "no machine services on this host"
NO_BROKER_READ = "no broker read recorded yet"
TRAINING_SCHEMA_VERSION = 1  # training-progress-v1, docs/api.md "GET /system"


@dataclass(frozen=True)
class SystemSettings:
    warn_seconds: Decimal  # [api] broker_read_warn_seconds
    max_age_seconds: Decimal  # [orders] broker_read_max_age_seconds
    preflight_record: Path
    training_progress: Path
    model_enabled: bool  # [model] enabled
    model_bundle: str  # [model] bundle, "" = none chosen

    @classmethod
    def from_config(cls, config: Config) -> SystemSettings:
        data = config.root / config.run.data_dir
        return cls(
            warn_seconds=config.api.broker_read_warn_seconds,
            max_age_seconds=config.orders.broker_read_max_age_seconds,
            preflight_record=record_path(config),
            training_progress=data / Path(config.api.training_progress_file).expanduser(),
            model_enabled=config.model.enabled,
            model_bundle=config.model.bundle,
        )


def system_document(settings: SystemSettings, response: api.StatusResponseV1) -> api.SystemV1:
    """The System card at `response.served_at`, from the status the server just read."""
    status = response.status
    morning, morning_cause = morning_check(settings.preflight_record)
    training, training_cause = _training(settings.training_progress)
    return api.SystemV1(
        served_at=response.served_at,
        bot_state=status.bot_state if status is not None else None,
        status_stale=response.stale,
        broker_link=_link(settings, response),
        morning_check=morning,
        morning_check_cause=morning_cause,
        training=training,
        training_cause=training_cause,
        host=None,
        host_cause=NO_HOST,
        model=_model(settings),
    )


def _model(settings: SystemSettings) -> api.ModelV1:
    """Off while `[model] enabled` is false. While it is true the bot is the one that loads the
    bundle, and it records no load result yet, so the state is unknown here: null with its cause
    (rule 7), never `not_loaded` or `refused` guessed from the config."""
    bundle = settings.model_bundle or None
    if not settings.model_enabled:
        return api.ModelV1(False, bundle, api.ModelState.OFF, None)
    return api.ModelV1(True, bundle, None, api.MODEL_LOAD_NOT_RECORDED)


def _link(settings: SystemSettings, response: api.StatusResponseV1) -> api.BrokerLinkV1:
    status = response.status
    last = status.freshness.last_broker_read_at if status is not None else None
    if status is None:
        state, cause = api.LinkState.UNKNOWN, response.unavailable_cause
    elif last is None:
        state, cause = api.LinkState.UNKNOWN, NO_BROKER_READ
    else:
        age = api.seconds_between(last, response.served_at)
        state = (api.LinkState.STALE if age > settings.max_age_seconds else
                 api.LinkState.AGING if age > settings.warn_seconds else api.LinkState.FRESH)
        cause = None
    return api.BrokerLinkV1(last, settings.warn_seconds, settings.max_age_seconds, state,
                            status.freshness.stream if status is not None else None, cause)


def _read_json(path: Path, version: int) -> dict[str, Any] | None:
    """A JSON object file of this schema version, None when missing. Anything else raises."""
    try:
        text = path.read_text("utf-8")
    except FileNotFoundError:
        return None
    body = json.loads(text)
    if not isinstance(body, dict) or body.get("schema_version") != version:
        raise ValueError("schema_version")
    return body


def _aware(text: object) -> datetime:
    value = datetime.fromisoformat(str(text))
    if value.tzinfo is None:
        raise ValueError("naive time")
    return value


def morning_check(path: Path) -> tuple[api.MorningCheckV1 | None, str | None]:
    try:
        body = _read_json(path, RECORD_SCHEMA_VERSION)
        if body is None:
            return None, NO_PREFLIGHT
        checks = tuple(api.PreflightCheckV1(str(c["name"]), _flag(c["passed"]),
                                            None if c["cause"] is None else str(c["cause"]))
                       for c in body["checks"])
        cause = body["cause"]
        return api.MorningCheckV1(
            job=api.PreflightJobName(body["job"]),
            started_at=_aware(body["started_at"]),
            finished_at=_aware(body["finished_at"]),
            day=date.fromisoformat(body["ny_date"]),
            outcome=api.PreflightOutcome(body["outcome"]),
            blocks_start=_flag(body["blocks_start"]),
            cause=None if cause is None else str(cause),
            checks=checks), None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return None, f"preflight record unreadable ({type(exc).__name__})"


def _flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise TypeError("not a boolean")
    return value


def _count(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("not a count")
    return value


def _training(path: Path) -> tuple[api.TrainingV1 | None, str | None]:
    try:
        body = _read_json(path, TRAINING_SCHEMA_VERSION)
        if body is None:
            return None, NO_TRAINING
        done, total = _count(body["done"]), _count(body["total"])
        if done > total:
            raise ValueError("done above total")
        cause = body["cause"]
        return api.TrainingV1(
            job=str(body["job"]), state=api.TrainingState(body["state"]), done=done,
            total=total, started_at=_aware(body["started_at"]),
            updated_at=_aware(body["updated_at"]),
            cause=None if cause is None else str(cause)), None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return None, f"training progress unreadable ({type(exc).__name__})"
