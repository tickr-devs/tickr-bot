"""What the bot runs instead of the active strategy while `[model] enabled` is true.

`model_evaluator` builds the model's evaluator (`runtime.model_evaluation`), its process of the day
(`runtime.model_process`, on the bot's own Massive stream) and the entry desk, whose records
carry the settings version of both bundles. A bundle that is missing or does not verify gives no
settings version: the caller refuses entries for the run, as for a strategy that cannot load. The
process checks more once it starts (the feature code, the libraries, the day's data) and names
its cause then. The run decides by the bundles it started with: files that changed since give no
decisions until a restart (`bundles_changed`). The observers get no contexts from the model's path,
so none are started."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from tickr import settings_version
from tickr.api.contract import StrategyId
from tickr.calendar import SessionCalendar
from tickr.config import Config
from tickr.engine.core import Engine
from tickr.model.bundle import ENTRY_BUNDLE, EXIT_BUNDLE, bundle_folder, read_bundle
from tickr.model.decide import STRATEGY, ModelDecider
from tickr.model.errors import ModelRefused
from tickr.model.rules import entry_rules, exit_rules
from tickr.model.stream import SharedStream
from tickr.observers.loader import settings_version_recorded
from tickr.observers.log import DecisionLog
from tickr.runtime.entries import EntryDesk
from tickr.runtime.market import StreamInbox
from tickr.runtime.model_evaluation import ModelEvaluator
from tickr.runtime.model_process import ModelProcess
from tickr.runtime.model_versions import ModelVersions


def model_id(config: Config) -> StrategyId:
    """The name and version the model's decisions, trades and runs carry: both bundles' names."""
    return StrategyId(STRATEGY, config.model.version)


def model_evaluator(config: Config, engine: Engine, inbox: StreamInbox,
                    calendar: SessionCalendar, stream: SharedStream, *,
                    last_broker_read_at: Callable[[], datetime | None],
                    now: Callable[[], datetime], alert: Callable[[str], None],
                    ) -> tuple[ModelEvaluator, ModelProcess]:
    """See the module docstring. `alert` tells the owner that a day has no scores."""
    name = model_id(config)

    recorded = settings_version_recorded(
        STRATEGY, lambda: settings_version.for_active(config, {}), engine.store)
    running = ModelVersions.of(engine.store, recorded)

    def version(cfg: Config) -> settings_version.SettingsVersion:
        """Of an adopted protection: the bundles stay those of the start, never read again, so no
        trade of this run is stored under bundles that did not decide it."""
        return settings_version.compute(settings_version.platform_part(cfg), running.running)

    desk = EntryDesk(engine, config, calendar=calendar, last_broker_read_at=last_broker_read_at,
                     log=DecisionLog.from_config(config), settings_version=recorded,
                     versions=version)
    process = ModelProcess(config, stream, calendar, now)

    def decider() -> ModelDecider:  # a day's first scores: its process verified the same bundles
        entry = read_bundle(bundle_folder(config, ENTRY_BUNDLE))
        exits = read_bundle(bundle_folder(config, EXIT_BUNDLE))
        if settings_version.bundles_part(entry, exits) != running.running:
            raise ModelRefused("bundles_changed", "their files are not those of the start")
        return ModelDecider(entry_rules(entry), exit_rules(exits, entry), name.version)

    return ModelEvaluator(engine, config, scores=process,
                          decider=decider, versions=running, desk=desk, inbox=inbox,
                          calendar=calendar, now=now, alert=alert), process
