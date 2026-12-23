"""The owner's settings over config/bot.toml: the file the apps' settings changes are written to.

config/bot.toml ships with the release (a deploy replaces it, and the server mounts it read-only),
so a change made from an app is kept beside the bot's data, in
`<[run] data_dir>/<[api] settings_overrides_file>`:

    [platform]
    "risk.max_daily_loss_usd" = 4000

`config.load` lays these values over bot.toml's text line by line (`overlaid`) and validates the
result as one file, so every reader (the bot, the API, the watchdog, the preflight) runs on the
same values and one digest covers both files. Without the file the text is bot.toml's, byte for
byte.

Only a platform setting of the settings schema may be here, with a value of its kind within its
bounds and on its step (`bounds`: the numbers of `[api] settings_schema_file`, as the API reads
them). The API can write this file and is reachable from outside, so
the loader decides this itself: any other key (the environment, trading authorization, a file name,
a host) or an unusable value refuses the whole configuration, whoever wrote it. Only a setting the
bot no longer has (`settings_schema.RETIRED`) is left out instead.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tickr import settings_schema as schema

if TYPE_CHECKING:
    from tickr.config import Config

HEADER = ("# Settings changed from the apps, over config/bot.toml (tickr.overrides). Written by\n"
          "# the settings API and by the bot at its start; every change is in the settings\n"
          "# history file beside it.\n")
_TABLE = re.compile(r"^\s*\[\s*([A-Za-z0-9_.\-]+)\s*\]\s*(#.*)?$")


class OverridesRefused(ValueError):
    """The owner's settings cannot be read or laid over the file; the message is the one cause."""


def location(raw: bytes, root: Path) -> Path | None:
    """Where the owner's settings of the bot.toml text `raw` are kept; None when the text does
    not say (its own validation then refuses it)."""
    try:
        data = tomllib.loads(raw.decode("utf-8"))
        folder, name = data["run"]["data_dir"], data["api"]["settings_overrides_file"]
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, KeyError, TypeError):
        return None
    if not isinstance(folder, str) or not isinstance(name, str) or not name:
        return None
    return root / folder / name


def bounds(raw: bytes, root: Path) -> tuple[schema.Setting, ...]:
    """The settings schema the bot.toml text `raw` names, with every setting's bounds and step."""
    try:
        name = tomllib.loads(raw.decode("utf-8"))["api"]["settings_schema_file"]
        return schema.load(root / name)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise OverridesRefused(f"settings schema unreadable: {type(exc).__name__}") from exc


def parse(raw: bytes, name: str, settings: tuple[schema.Setting, ...]) -> dict[str, str]:
    """Dotted key -> value as TOML text. Refuses anything but usable platform settings, checked
    against `settings` (`bounds`). A setting the bot no longer has (`schema.RETIRED`) is left
    out."""
    try:
        data = tomllib.loads(raw.decode("utf-8"), parse_float=Decimal)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise OverridesRefused(f"{name}: not readable as TOML ({type(exc).__name__})") from exc
    if set(data) - {schema.PLATFORM} or not isinstance(data.get(schema.PLATFORM, {}), dict):
        raise OverridesRefused(f"{name}: only a [{schema.PLATFORM}] table may be here")
    specs = schema.settings_of(settings, schema.PLATFORM)
    found: dict[str, str] = {}
    for key, value in data.get(schema.PLATFORM, {}).items():
        if key in schema.RETIRED:
            continue
        spec = specs.get(key)
        if spec is None:
            raise OverridesRefused(f"{name}: {key} is not a setting the owner may change")
        refusal = schema.check_value(spec, value)
        if refusal is not None:
            raise OverridesRefused(f"{name}: {key}: {refusal.detail}")
        found[key] = str(value).lower() if isinstance(value, bool) else str(value)
    return found


def read(path: Path | None) -> bytes:
    """The file's bytes; empty when there is none (nothing was changed from an app yet)."""
    if path is None:
        return b""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""


def text_of(values: Mapping[str, str]) -> str:
    lines = [f'"{key}" = {values[key]}\n' for key in sorted(values)]
    return f"{HEADER}\n[{schema.PLATFORM}]\n{''.join(lines)}"


def overlaid(text: str, values: Mapping[str, str]) -> str:
    """`text` (a TOML file) with the one line of each dotted key holding its value instead, its
    comment and every other line untouched. Refuses a key that is not exactly one
    `name = scalar` line of its table, and a result that parses to anything but the old document
    with those values replaced."""
    if not values:
        return text
    lines = text.splitlines(keepends=True)
    for key, value in values.items():
        _replace(lines, key, value)
    new = "".join(lines)
    try:
        before = schema.flatten(tomllib.loads(text, parse_float=Decimal))
        after = schema.flatten(tomllib.loads(new, parse_float=Decimal))
        expected: dict[str, Any] = {**before, **{
            k: tomllib.loads(f"v = {v}", parse_float=Decimal)["v"] for k, v in values.items()}}
    except tomllib.TOMLDecodeError as exc:
        raise OverridesRefused(f"{', '.join(values)}: the edited file does not parse "
                               f"({type(exc).__name__})") from exc
    if after != expected:
        raise OverridesRefused(f"{', '.join(values)}: the edit would change more than its value")
    return new


def _replace(lines: list[str], key: str, value: str) -> None:
    table, _, name = key.rpartition(".")
    line_of = re.compile(rf"^(\s*{re.escape(name)}\s*=\s*)([^#\s][^#]*?)(\s*(#.*)?)$")
    current: str | None = ""
    hits: list[int] = []
    for i, line in enumerate(lines):
        if line.lstrip().startswith("[["):
            current = None
            continue
        header = _TABLE.match(line)
        if header:
            current = header.group(1)
            continue
        if current == table and line_of.match(line.rstrip("\r\n")):
            hits.append(i)
    line = lines[hits[0]] if len(hits) == 1 else ""
    body = line.rstrip("\r\n")
    match = line_of.match(body)
    if match is None:
        raise OverridesRefused(f"{key}: not exactly one `{name} = value` line in [{table}]")
    lines[hits[0]] = match.group(1) + value + match.group(3) + line[len(body):]


def current(cfg: Config) -> dict[str, str]:
    """The owner's settings that stand over `cfg`'s file now, for the bot's start line."""
    path = cfg.root / cfg.run.data_dir / cfg.api.settings_overrides_file
    raw = read(path)
    return (parse(raw, path.name, schema.load(cfg.root / cfg.api.settings_schema_file))
            if raw else {})


class Effective:
    """Reads bot.toml with the owner's settings over it. Kept by a caller that reads often (the
    running bot, once per loop pass): the text is built again only when one of the two files
    changed."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._base: bytes | None = None
        self._owner = b""
        self._path: Path | None = None
        self._built: bytes | None = None  # None: not built, or refused last time

    def __call__(self, config_file: Path) -> bytes:
        """OSError when a file cannot be read, OverridesRefused when the owner's cannot be used."""
        base = config_file.read_bytes()
        if base != self._base:
            self._base, self._path, self._built = base, location(base, self._root), None
        owner = read(self._path)
        if self._built is None or owner != self._owner:
            self._owner, self._built = owner, None
            # A bot.toml that is not UTF-8 names no path: it comes back as it is, and its own
            # validation refuses it.
            values = (parse(owner, self._path.name, bounds(base, self._root))
                      if owner and self._path else {})
            self._built = overlaid(base.decode("utf-8"), values).encode() if values else base
        return self._built
