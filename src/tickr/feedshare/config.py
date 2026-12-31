"""config/feed-share.toml, read into frozen sections. Every key is required and typed: a missing,
extra or mistyped key is a ConfigError naming it (refuse, never guess)."""

from __future__ import annotations

import ipaddress
import os
import re
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, get_type_hints

NAME = re.compile(r"[a-z][a-z0-9]{0,31}")  # a bot's name in [bots] names (fullmatch)
# A host without a port (fullmatch): a bot follows a next-page link only when the link's host name,
# which never holds the port, is its own api_host.
HOST = re.compile(r"[a-z0-9.-]+")
EVERY_ADDRESS = ipaddress.IPv4Address("0.0.0.0")


class ConfigError(ValueError):
    """The configuration or a credential is not one this service runs with; names the key."""


@dataclass(frozen=True)
class ServerConfig:
    enabled: bool
    listen_host: str
    listen_port: int
    public_host: str
    auth_timeout_seconds: int
    max_request_bytes: int
    max_waiting_bytes: int


@dataclass(frozen=True)
class MassiveConfig:
    api_host: str
    stream_host: str
    stream_path: str
    api_key_variable: str
    rest_paths: tuple[str, ...]
    rest_timeout_seconds: int
    max_concurrent_rest: int
    max_message_bytes: int
    read_wait_seconds: int
    release_pause_seconds: int
    refused_retry_seconds: int
    refused_retry_max_seconds: int


@dataclass(frozen=True)
class BotsConfig:
    names: tuple[str, ...]
    token_variable_prefix: str
    min_token_chars: int

    def variable(self, name: str) -> str:
        return self.token_variable_prefix + name.upper()


@dataclass(frozen=True)
class FeedConfig:
    server: ServerConfig
    massive: MassiveConfig
    bots: BotsConfig


SECTIONS = {"server": ServerConfig, "massive": MassiveConfig, "bots": BotsConfig}


def load(path: Path | str) -> FeedConfig:
    path = Path(path)
    try:
        raw = tomllib.loads(path.read_text("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{path.name}: unreadable ({type(exc).__name__})") from exc
    return parse(raw)


def parse(raw: dict[str, Any]) -> FeedConfig:
    extra = sorted(set(raw) - set(SECTIONS))
    if extra:
        raise ConfigError(f"unknown section [{extra[0]}]")
    cfg = FeedConfig(**{name: _section(name, raw.get(name), cls)
                        for name, cls in SECTIONS.items()})
    _check(cfg)
    return cfg


def _section(name: str, table: Any, cls: type) -> Any:
    if not isinstance(table, dict):
        raise ConfigError(f"missing section [{name}]")
    hints = get_type_hints(cls)
    names = {f.name for f in fields(cls)}
    extra = sorted(set(table) - names)
    if extra:
        raise ConfigError(f"[{name}] {extra[0]}: unknown key")
    missing = sorted(names - set(table))
    if missing:
        raise ConfigError(f"[{name}] {missing[0]}: missing")
    return cls(**{key: _typed(f"[{name}] {key}", table[key], hints[key]) for key in names})


def _typed(where: str, value: Any, target: Any) -> Any:
    if target is bool:
        if not isinstance(value, bool):
            raise ConfigError(f"{where}: expected true or false")
    elif target is int:
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ConfigError(f"{where}: expected a whole number above 0")
    elif target is str:
        if not isinstance(value, str) or not value:
            raise ConfigError(f"{where}: expected a non-empty string")
    else:
        if not isinstance(value, list) or not value \
                or not all(isinstance(v, str) and v for v in value):
            raise ConfigError(f"{where}: expected a non-empty list of strings")
        return tuple(value)
    return value


def _check(cfg: FeedConfig) -> None:
    # 0.0.0.0 is safe only in the container of ops/feedshare/compose.yaml, which has a network of
    # its own and publishes the port on the host's loopback (tests/feedshare/test_feed.py holds
    # that); run without it, the wildcard opens the feed past the proxy and its list of servers.
    try:
        address = ipaddress.IPv4Address(cfg.server.listen_host)
    except ValueError:
        address = None
    if address is None or not (address.is_loopback or address == EVERY_ADDRESS):
        raise ConfigError("[server] listen_host: neither an IPv4 loopback address nor 0.0.0.0")
    for where, host in (("[server] public_host", cfg.server.public_host),
                        ("[massive] api_host", cfg.massive.api_host),
                        ("[massive] stream_host", cfg.massive.stream_host)):
        if not HOST.fullmatch(host):
            raise ConfigError(f"{where}: not a host name without a port")
    if cfg.server.public_host in (cfg.massive.api_host, cfg.massive.stream_host):
        raise ConfigError("[server] public_host: the feed would connect to itself")
    if not cfg.massive.stream_path.startswith("/"):
        raise ConfigError("[massive] stream_path: must start with /")
    for path in cfg.massive.rest_paths:
        if not path.startswith("/") or path == "/":
            raise ConfigError("[massive] rest_paths: each must start with / and name a path")
    if cfg.massive.refused_retry_max_seconds < cfg.massive.refused_retry_seconds:
        raise ConfigError("[massive] refused_retry_max_seconds: below refused_retry_seconds")
    if len(set(cfg.bots.names)) != len(cfg.bots.names):
        raise ConfigError("[bots] names: a name repeats")
    for name in cfg.bots.names:
        if not NAME.fullmatch(name):
            raise ConfigError("[bots] names: small letters and digits, a letter first")


def secret(variable: str) -> str:
    """The value of one named credential variable, or a refusal naming the variable."""
    value = os.environ.get(variable)
    if not value:
        raise ConfigError(f"{variable}: not set")
    return value


def tokens(cfg: FeedConfig) -> dict[str, str]:
    """Each bot's token by its name; a missing, short or shared one refuses the start."""
    out: dict[str, str] = {}
    for name in cfg.bots.names:
        variable = cfg.bots.variable(name)
        value = secret(variable)
        if len(value) < cfg.bots.min_token_chars:
            raise ConfigError(f"{variable}: shorter than [bots] min_token_chars")
        if value in out.values():
            raise ConfigError(f"{variable}: the same token as another bot's")
        out[name] = value
    return out
