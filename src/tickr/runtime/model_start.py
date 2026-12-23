"""What the bot runs instead of the active strategy while `[model] enabled` is true.

`model_evaluator` builds the model's evaluator (`runtime.model_evaluation`), its process of the day
(`runtime.model_process`, on the bot's own Massive stream) and the entry desk, whose records
carry the settings version of both bundles. A bundle that is missing or does not verify gives no
settings version: the caller refuses entries for the run, as for a strategy that cannot load. The
process checks more once it starts (the feature code, the libraries, the day's data) and names
its cause then. The observers get no contexts from the model's path, so none are started."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from tickr import settings_version
from tickr.api.contract import StrategyId
from tickr.calendar import SessionCalendar
from tickr.config import Config
from tickr.data.base import MarketData
from tickr.engine.core import Engine
from tickr.model.decide import STRATEGY, ModelDecider
from tickr.model.stream import SharedStream
from tickr.observers.loader import settings_version_recorded
from tickr.observers.log import DecisionLog
from tickr.runtime.entries import EntryDesk
from tickr.runtime.market import StreamInbox
from tickr.runtime.model_evaluation import ModelEvaluator
from tickr.runtime.model_process import ModelProcess


def model_id(config: Config) -> StrategyId:
    """The name and version the model's decisions, trades and runs carry: both bundles' names."""
    return StrategyId(STRATEGY, f"{config.model.bundle}+{config.model.exit_bundle}")


def model_evaluator(config: Config, engine: Engine, source: MarketData, inbox: StreamInbox,
                    calendar: SessionCalendar, stream: SharedStream, *,
                    last_broker_read_at: Callable[[], datetime | None],
                    now: Callable[[], datetime], alert: Callable[[str], None],
                    ) -> tuple[ModelEvaluator, ModelProcess]:
    """See the module docstring. `alert` tells the owner that a day has no scores."""
    name = model_id(config)

    def version(cfg: Config) -> settings_version.SettingsVersion:
        return settings_version.for_active(cfg, {})

    recorded = settings_version_recorded(STRATEGY, lambda: version(config), engine.store)
    desk = EntryDesk(engine, config, calendar=calendar, last_broker_read_at=last_broker_read_at,
                     log=DecisionLog.from_config(config), settings_version=recorded,
                     versions=version)
    process = ModelProcess(config, stream, calendar, now)
    return ModelEvaluator(engine, config, source, scores=process,
                          decider=lambda: ModelDecider(config.model, name.version), desk=desk,
                          inbox=inbox, calendar=calendar, now=now, alert=alert), process
