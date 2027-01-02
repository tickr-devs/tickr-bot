"""Render the systemd units for a Linux server from `ops/systemd/*.template`.

The jobs, their `[runtime]` times and weekdays, and their
validation (`jobtimes.schedule`, `jobtimes.check_timings`). The units run `docker compose` with the
services and profiles of the server's copy of `ops/docker/compose.yaml`, a host file named by its
absolute path (`/srv/tickr/etc/compose.yaml`, docs/deploy-server.md; the server has no clone):
the API always on; preflight, bot, watchdog and nightly fetch as scheduled jobs. Nothing is
installed by this code: it writes the units, the timers, `ports.env` and `limits.env` into an
output folder; `ops/systemd/deploy-server.sh` runs it inside the release image and installs
them, and only when the bot is flat.

Secrets: a job unit names the env file by path (`TICKR_ENV_FILE_HOST=`, mounted read-only into
the container by compose) and never holds a value. Every job unit requires and follows
`tickr-secrets.service`, the unit that writes that file (installed by the server bootstrap, not
rendered here).

Bot restart on request: `tickr-bot-restart.path` watches the request file the watchdog's restart
command writes inside its container (runtime/restartrequest.py) at the same place under the host
data folder, and `tickr-bot-restart.service` restarts the compose service `bot` once, with the
bot's own `stop_grace_period` read from that compose.yaml here (`bot_stop_grace`), never a number of
its own.

Bot start on request: `tickr-bot-start.path` watches the start request the API's Start writes
inside its container, and `tickr-bot-start.service` runs `up -d --no-recreate` for the compose
service `bot` once: a running bot container is never touched, a stopped or missing one is
started. The start request lives in the restart request's folder (the one control folder
deploy-server.sh creates). These two units and the scheduled bot unit hold the lock file
`COMPOSE_LOCK` in that folder around their compose command, so no two of them run compose on the
bot at once.

Times are wall-clock times in a zone the caller names (an IANA name): the server's own zone is
never assumed, so a host on UTC still starts the bot at 04:00 New York time.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, fields, is_dataclass
from pathlib import Path, PurePosixPath
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from tickr.config import PLAIN_FOLDER, Config, ConfigError, key_variables
from tickr.runtime import jobtimes, restartrequest

SERVICE_SUFFIX = ".service.template"
TIMER_SUFFIX = ".timer.template"
PATH_SUFFIX = ".path.template"
BOT_SERVICE = "bot"
PORTS_ENV = "ports.env"
COMPOSE_ENV = "limits.env"
# Where compose.yaml mounts the owner authorizations, relative to the repo root (/app).
AUTHORIZATION_DIR = Path("authorization")
# The lock file, in the request files' control folder, that the bot, restart and start units
# hold with `flock` around their compose command (and deploy-server.sh from its running-bot check
# to its removal of a stopped bot container), so two compose commands never act on the bot at
# once.
COMPOSE_LOCK = "compose.lock"
# Where tickr-bot-restart.service mounts the control folder, read-only, in the container that
# checks the taken request's day (`restartrequest.check_today`).
CHECK_MOUNT = PurePosixPath("/control")

# systemd weekday names, indexed by the [runtime] launch_weekdays number (0 and 7 are both Sunday).
_WEEKDAYS = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_WEEK_ORDER = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
# A value written into a unit unquoted: no whitespace, quote, backslash, `$` or `%` (systemd
# expands them), so nothing in it can change what the unit runs.
_SAFE = re.compile(r"^[A-Za-z0-9._/@+:=,-]+$")
# An image reference compose runs: a repository and a tag (`<registry>/tickr-bot:<commit>` on
# the server), never a bare name, which Docker would read as `:latest`.
_IMAGE = re.compile(r"^[a-z0-9][a-z0-9._/:-]*:[A-Za-z0-9_][A-Za-z0-9_.-]*$")


@dataclass(frozen=True)
class Paths:
    """Server names that go into the units: absolute `compose` (the host's compose.yaml every
    unit runs), `config_host`, `env_file` and `data` (host paths compose mounts into the
    containers; `data` is the data folder, [run] data_dir in the containers), the service
    account `user`, and `image`, the image reference every compose service runs (TICKR_IMAGE in
    limits.env)."""

    compose: Path
    config_host: Path
    env_file: Path
    data: Path
    user: str
    image: str


# The compose.yaml variables of the token folders hidden from the API, one empty read-only tmpfs
# each: the active environment's first, then every other environment's in name order. Hiding a
# folder needs its own tmpfs entry in compose.yaml, so a bot.toml with another number of
# environments is refused until compose.yaml has one entry per environment.
TOKEN_DIR_VARIABLES = ("TICKR_TOKEN_DIR", "TICKR_OTHER_TOKEN_DIR")


def _token_dirs(config: Config) -> dict[str, str]:
    """Every environment's Webull token folder, hidden from the API container: each one plain
    folder name under the data folder, so its mask covers exactly it, and all different."""
    names = [config.run.environment] + sorted(n for n in config.environments
                                              if n != config.run.environment)
    if len(names) != len(TOKEN_DIR_VARIABLES):
        raise ConfigError(f"compose.yaml hides {len(TOKEN_DIR_VARIABLES)} Webull token folders "
                          f"from the API ({', '.join(TOKEN_DIR_VARIABLES)}), one per environment, "
                          f"but [environments] has {len(names)}: add or remove a tmpfs entry "
                          "of the api service and its variable here")
    dirs = {}
    for variable, env in zip(TOKEN_DIR_VARIABLES, names, strict=True):
        name = config.webull_connections[env].token_dir
        if not PLAIN_FOLDER.match(name):
            raise ConfigError(f"[brokers.webull.{env}] token_dir must be one plain folder name "
                              f"under [run] data_dir to be hidden from the API, not {name!r}")
        dirs[variable] = name
    if len(set(dirs.values())) != len(dirs):
        raise ConfigError("[brokers.webull.*] token_dir must differ between environments: each "
                          "environment's token folder is hidden from the API on its own")
    return dirs


# The fields of Config that bot.toml has under another table name, for messages that name a key.
CONFIG_TABLES = {"webull_connections": "brokers.webull"}


def _data_folders(section: object, name: str = "") -> Iterator[tuple[str, str]]:
    """The first folder of every path in the config and the key that names it: each `*_dir` and
    `*_file` of `section` and of the sections in it. A path without one (empty, `.`, absolute)
    gives a part that is no plain folder name."""
    if isinstance(section, dict):
        for key, value in section.items():
            yield from _data_folders(value, f"{name}.{key}")
    elif is_dataclass(section):
        for item in fields(section):
            value = getattr(section, item.name)
            if isinstance(value, str) and item.name.endswith(("_dir", "_file")):
                yield posixpath.normpath(value).split("/")[0], f"[{name}] {item.name}"
            else:
                part = CONFIG_TABLES.get(item.name, item.name)
                yield from _data_folders(value, f"{name}.{part}" if name else part)


def _backtest_dir(config: Config) -> dict[str, str]:
    """The backtest's folder ([api] backtest_dir), the only part of the data folder the
    backtest-ai service sees, and may write: one plain folder name under the data folder that no
    other `*_dir` or `*_file` of the config lies in, such as a broker token, a request to the
    bot, a model or a backup."""
    name = config.api.backtest_dir
    if not PLAIN_FOLDER.match(name):
        raise ConfigError("[api] backtest_dir must be one plain folder name under [run] data_dir "
                          f"to be mounted alone into the backtest's AI, not {name!r}")
    others = [key for folder, key in _data_folders(config)
              if folder == name and key != "[api] backtest_dir"]
    if others:
        raise ConfigError(f"[api] backtest_dir {name!r} is also the folder of {others[0]}, which "
                          "the backtest's AI must not see")
    return {"TICKR_BACKTEST_DIR": name}


def _auth_sync_mount(config: Config) -> dict[str, str]:
    """tickr-auth's socket folder: the host folder ([api] auth_sync_host_dir) and where the API
    sees it (the folder of [api] auth_sync_socket), both absolute; mounted read-only."""
    host = Path(config.api.auth_sync_host_dir)
    mount = Path(config.api.auth_sync_socket).parent
    for key, path in (("auth_sync_host_dir", host), ("auth_sync_socket", mount)):
        if not path.is_absolute() or path == Path(path.anchor) or ".." in path.parts:
            raise ConfigError(f"[api] {key} must be an absolute path below /, without ..")
    return {"TICKR_AUTH_SYNC_HOST": _safe("auth_sync_host_dir", str(host)),
            "TICKR_AUTH_SYNC_MOUNT": _safe("auth_sync_socket", str(mount))}


def _authorization_mount(config: Config) -> dict[str, str]:
    """The host folder of the owner authorizations ([runtime] authorization_host_dir), mounted
    read-only at AUTHORIZATION_DIR; every environment's record lies directly in it."""
    host = Path(config.runtime.authorization_host_dir)
    if not host.is_absolute() or host == Path(host.anchor) or ".." in host.parts:
        raise ConfigError("[runtime] authorization_host_dir must be an absolute path below /, "
                          "without ..")
    for name, env in config.environments.items():
        if env.authorization_file and Path(env.authorization_file).parent != AUTHORIZATION_DIR:
            raise ConfigError(f"[environments.{name}] authorization_file must lie directly in "
                              f"{AUTHORIZATION_DIR}/, the folder the containers are given")
    return {"TICKR_AUTHORIZATION_HOST": _safe("authorization_host_dir", str(host))}


def _key_mounts(config: Config) -> dict[str, str]:
    """The credentials worker's folders ([broker_keys]), at the same path on the host and in the
    containers, whether they may be missing (no environment takes its key from the site), and
    for the entrypoint the key file of every environment that does, with the variables only those
    files may set (the bot may start in any of them, see runtime/live_switch.py). Every key state
    lies in the one mounted folder (`config.check_key_states`)."""
    keys = config.broker_keys
    entered = [name for name, env in config.environments.items() if env.credential_state_file]
    folders = {"STATE": keys.state_dir, "SOCKET": keys.socket_dir,
               "HANDOVER": keys.handover_dir, "REPORT": keys.report_dir}
    if len(set(folders.values())) != len(folders):
        raise ConfigError("[broker_keys] the folders must differ: each container gets its own")
    for name, folder in folders.items():
        path = Path(folder)
        if not path.is_absolute() or path == Path(path.anchor) or ".." in path.parts:
            raise ConfigError(f"[broker_keys] {name.lower()}_dir must be an absolute path below "
                              "/, without ..")
    variables = [v for name in config.environments for v in key_variables(config, name)]
    if entered and len(set(variables)) != len(variables):
        raise ConfigError("two environments read their broker key from one variable: the key of "
                          "one would reach the other")
    return {**{f"TICKR_KEYS_{name}": _safe(f"{name.lower()}_dir", folder)
               for name, folder in folders.items()},
            "TICKR_KEYS_OFF": "false" if entered else "true",
            "TICKR_KEY_FILES": ",".join(f"{keys.handover_dir}/{name}.env" for name in entered),
            "TICKR_KEY_NAMES": ",".join(_safe("broker key variable", v) for name in entered
                                        for v in key_variables(config, name))}


def _safe(name: str, value: str) -> str:
    if not _SAFE.match(value):
        raise ConfigError(f"systemd {name} {value!r} has a character a unit cannot hold safely "
                          "(allowed: letters, digits and . _ / @ + : = , -)")
    return value


def _calendar(at: jobtimes.LocalTime, weekdays: tuple[int, ...], zone: str) -> str:
    days = {_WEEKDAYS[day] for day in weekdays}
    names = ",".join(day for day in _WEEK_ORDER if day in days)
    return f"{names} *-*-* {at.hour:02d}:{at.minute:02d}:00 {zone}"


def check_image(image: str) -> str:
    if not _IMAGE.match(image):
        raise ConfigError(f"image {image!r} is not a repository and tag "
                          "(for example <registry>/tickr-bot:<commit>)")
    return _safe("image", image)


def check_zone(zone: str) -> str:
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ConfigError(f"timezone {zone!r} is not an IANA zone name "
                          "(for example America/New_York)") from exc
    return _safe("timezone", zone)


_GRACE_VARIABLE = re.compile(r"^\$\{([A-Z_][A-Z0-9_]*)(?::?[?-][^}]*)?\}s?$")
_GRACE_SECONDS = re.compile(r"^(\d+)s?$")


def bot_stop_grace(compose_text: str, compose_values: Mapping[str, str]) -> int:
    """Seconds of the bot service's `stop_grace_period` in compose.yaml: a whole number of
    seconds, or `${NAME...}s` resolved from `compose_values` (the limits.env compose reads).
    Refuses (ConfigError) when the bot service or its stop_grace_period is missing, or the value
    is any other form: there is no default."""
    lines = compose_text.splitlines()
    try:
        start = lines.index("services:")
    except ValueError:
        raise ConfigError("compose.yaml has no top-level services:") from None
    bot = None
    for index in range(start + 1, len(lines)):
        if re.match(r"^\S", lines[index]):
            break
        if lines[index].rstrip() == f"  {BOT_SERVICE}:":
            bot = index
            break
    if bot is None:
        raise ConfigError(f"compose.yaml has no service {BOT_SERVICE!r}")
    raw = None
    for line in lines[bot + 1:]:
        if line.strip() and not line.lstrip().startswith("#") and not line.startswith("   "):
            break  # the next service or top-level key: the bot's block ended
        found = re.match(r"^    stop_grace_period:\s*(.+?)\s*$", line)
        if found:
            raw = found.group(1).strip("\"'")
            break
    if raw is None:
        raise ConfigError(f"compose.yaml service {BOT_SERVICE!r} has no stop_grace_period; "
                          "the restart unit never invents one")
    variable = _GRACE_VARIABLE.match(raw)
    if variable:
        name = variable.group(1)
        if name not in compose_values:
            raise ConfigError(f"compose.yaml stop_grace_period reads {name}, which "
                              "render-systemd does not write")
        raw = compose_values[name]
    seconds = _GRACE_SECONDS.match(raw)
    if not seconds or int(seconds.group(1)) <= 0:
        raise ConfigError(f"compose.yaml stop_grace_period {raw!r} is not a positive whole "
                          "number of seconds")
    return int(seconds.group(1))


def values(config: Config, paths: Paths, zone: str, compose_text: str) -> dict[str, str]:
    """Placeholder values for the templates. `compose_text` is the text of `paths.compose` (the
    caller reads it): the source of the bot's stop grace."""
    runtime = config.runtime
    sched = jobtimes.schedule(runtime)
    for name in ("compose", "config_host", "env_file", "data"):
        if not Path(getattr(paths, name)).is_absolute():
            raise ConfigError(f"systemd path {name} must be absolute, got {getattr(paths, name)}")
    zone = check_zone(zone)
    data = _safe("data", str(paths.data))
    image = check_image(paths.image)
    request = _safe("server_restart_request_file",
                    str(paths.data / restartrequest.relative_request_file(config)))
    start = _safe("server_start_request_file",
                  str(paths.data / restartrequest.relative_start_request_file(config)))
    grace = bot_stop_grace(compose_text, compose_values(config, data, image))
    return {
        "COMPOSE": _safe("compose", str(paths.compose)),
        "CONFIG_HOST": _safe("config", str(paths.config_host)),
        "ENV_FILE": _safe("env_file", str(paths.env_file)),
        "COMPOSE_ENV": _safe("config", str(paths.config_host.parent / COMPOSE_ENV)),
        "USER": _safe("user", paths.user),
        "DATA_HOST": data,
        "IMAGE": image,
        "RESTART_REQUEST": request,
        "RESTART_TAKEN": request + restartrequest.TAKEN_SUFFIX,
        # The control folder as the restart unit's day check mounts it (read-only, at
        # CHECK_MOUNT in a throwaway container), and the taken request's path there.
        "CONTROL_HOST": str(Path(request).parent),
        "CHECK_MOUNT": str(CHECK_MOUNT),
        "CHECK_TAKEN": str(CHECK_MOUNT / (Path(request).name + restartrequest.TAKEN_SUFFIX)),
        "START_REQUEST": start,
        "START_TAKEN": start + restartrequest.TAKEN_SUFFIX,
        "COMPOSE_LOCK": str(Path(request).parent / COMPOSE_LOCK),
        "BOT_STOP_GRACE": str(grace),
        "PREFLIGHT_CALENDAR": _calendar(sched.preflight, sched.weekdays, zone),
        "BOT_CALENDAR": _calendar(sched.bot, sched.weekdays, zone),
        "NIGHTLY_CALENDAR": _calendar(sched.nightly, sched.weekdays, zone),
        "WATCHDOG_CALENDAR": _calendar(sched.watchdog, sched.weekdays, zone),
    }


def ports_env(config: Config) -> str:
    """`ports.env` text: the API's two ports from [api], for the server's own tooling."""
    return (f"TICKR_API_PORT={config.api.port}\n"
            f"TICKR_API_REMOTE_PORT={config.api.remote_port}\n")


def compose_values(config: Config, data_host: str, image: str) -> dict[str, str]:
    """The values compose.yaml interpolates: from [runtime] (the bot's stop_grace_period is its
    exit timeout; the API's memory limit; the env-file variable NAMES the chart feed may read,
    as on the Mac; every environment's token folder, hidden from the API; the backtest's folder,
    all its AI sees of the data folder; the nightly fetch's folders and the one env-file variable
    NAME it may read), the host data folder, the owner authorizations' folder and the image."""
    runtime = config.runtime
    return {"TICKR_BOT_EXIT_TIMEOUT": str(runtime.bot_exit_timeout_seconds),
            "TICKR_API_MEMORY_LIMIT_MB": str(runtime.api_memory_limit_mb),
            "TICKR_CHART_FEED_ENV_VARIABLES": ",".join(
                jobtimes.chart_feed_credential_variables(config)),
            **_token_dirs(config),
            **_backtest_dir(config),
            "TICKR_NIGHTLY_OUT": _safe("nightly_fetch_out", runtime.nightly_fetch_out),
            "TICKR_NIGHTLY_ENV_VARIABLES": ",".join(
                jobtimes.nightly_credential_variables(config)),
            "TICKR_DATA_HOST": _safe("data", data_host),
            **_auth_sync_mount(config),
            **_key_mounts(config),
            **_authorization_mount(config),
            "TICKR_IMAGE": check_image(image)}


def compose_env(config: Config, data_host: str, image: str) -> str:
    """`limits.env` text: `compose_values`, one NAME=value line each."""
    return "".join(f"{name}={value}\n"
                   for name, value in compose_values(config, data_host, image).items())


def render_all(config: Config, template_dir: Path, out_dir: Path,
               filled: dict[str, str]) -> list[Path]:
    """Render every service, timer and path template in `template_dir`, and `ports.env`, into
    `out_dir` (created if missing)."""
    templates = sorted(p for p in template_dir.iterdir()
                       if p.name.endswith((SERVICE_SUFFIX, TIMER_SUFFIX, PATH_SUFFIX)))
    if not templates:
        raise ConfigError(f"no unit templates in {template_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for template in templates:
        target = out_dir / template.name.removesuffix(".template")
        target.write_text(jobtimes.render_text(template.read_text("utf-8"), filled), "utf-8")
        written.append(target)
    ports = out_dir / PORTS_ENV
    ports.write_text(ports_env(config), "utf-8")
    compose = out_dir / COMPOSE_ENV
    compose.write_text(compose_env(config, filled["DATA_HOST"], filled["IMAGE"]), "utf-8")
    return [*written, ports, compose]
