"""Which environments the Live switch is for, and where it is kept."""

from __future__ import annotations

from tickr.config import Config
from tickr.live.control import Store


def live_environments(config: Config) -> tuple[str, ...]:
    """The environments Live can be turned on for: each needs the owner's authorization and a
    broker key entered on the site."""
    return tuple(name for name, env in config.environments.items()
                 if env.requires_owner_authorization and env.trading_enabled
                 and env.credential_state_file)


def open_store(config: Config) -> Store:
    folder = config.root / config.run.data_dir
    folder.mkdir(parents=True, exist_ok=True)
    return Store(folder / config.live.store_file)
