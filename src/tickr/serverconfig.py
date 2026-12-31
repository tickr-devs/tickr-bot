"""The bot.toml of one server: the release's `config/bot.toml` with that server's own values.

Each user's bot runs on a server of its own from the same release. `config/servers/<name>.toml`
holds what one server changes, and only the keys in `OWN` may be there: its addresses, its
accounts, its alert channel and the hosts its market data comes from. A trading rule, a limit or
the environment is the same on every server, so a change to `config/bot.toml` reaches all of them.
The first server has no such file and runs `config/bot.toml` as it is.

`python -m tickr.serverconfig <name>` prints the text a deploy writes to the server's bot.toml;
`ops/systemd/deploy-server.sh` refuses a further server whose bot.toml is not exactly that text.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path

from tickr import overrides
from tickr.api.server import settings_from_config
from tickr.config import ConfigError, loads
from tickr.settings_schema import flatten
from tickr.version import CODE_ROOT

NAME = re.compile(r"[a-z][a-z0-9-]*")  # a Terraform workspace name of tickr-infra ops/aws/bot
FOLDER = Path("config") / "servers"
OWN = frozenset({
    "api.remote_signin_accounts", "api.remote_signin_audience", "api.bound_session_origin",
    "api.web_session_enabled", "api.web_signin_audience", "api.web_places_proof_audience",
    "api.revoke_port", "api.revoke_pull_url", "broker_keys.grant_audience",
    "massive.api_host", "massive.stream_host",
    "alerts.main_channel", "offsite_alarm.telegram_text",
})
# A further server must say these itself: with the first server's value it would take the sign-ins
# of the first server's user, or its alarm would name the wrong server.
REQUIRED = frozenset({
    "api.remote_signin_accounts", "api.remote_signin_audience", "api.bound_session_origin",
    "api.web_signin_audience", "api.web_places_proof_audience", "broker_keys.grant_audience",
    "offsite_alarm.telegram_text",
})

# One grant or proof must never pass for another kind.
AUDIENCES = ("api.remote_signin_audience", "api.web_signin_audience",
             "api.web_places_proof_audience", "broker_keys.grant_audience")


def _read(path: Path) -> str:
    try:
        return path.read_text("utf-8")
    except FileNotFoundError:
        raise
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path.name}: unreadable ({type(exc).__name__})") from exc


def _plain(value: object) -> bool:
    """A value JSON and TOML write alike: text, a boolean, a whole number or a list of texts."""
    return isinstance(value, str | int) or (
        isinstance(value, list) and all(isinstance(item, str) for item in value))


def text_for(name: str, root: Path = CODE_ROOT) -> str:
    """The bot.toml of server `name`, held to the loader's and the API's own start checks; `root`
    holds the release's config."""
    if not NAME.fullmatch(name):
        raise ConfigError("the server's name must be lowercase letters, digits and dashes")
    base_file, own_file = root / "config" / "bot.toml", root / FOLDER / f"{name}.toml"
    try:
        base = _read(base_file)
    except FileNotFoundError as exc:
        raise ConfigError(f"{base_file.name} is missing") from exc
    try:
        own = flatten(tomllib.loads(_read(own_file)))
    except FileNotFoundError as exc:
        raise ConfigError(f"{FOLDER / own_file.name} is missing: this release does not know "
                          f"the server {name}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{own_file.name}: not readable as TOML ({type(exc).__name__})") from exc
    if foreign := sorted(own.keys() - OWN):
        raise ConfigError(f"{own_file.name}: {', '.join(foreign)} may not differ between servers")
    if odd := sorted(k for k, value in own.items() if not _plain(value)):
        raise ConfigError(f"{own_file.name}: {', '.join(odd)} must be text, a boolean, a whole "
                          "number or a list of texts")
    loads(base.encode("utf-8"), base_file, root)  # its own faults are named before it is compared
    first = flatten(tomllib.loads(base))
    if same := sorted(k for k in REQUIRED if k not in own or own[k] == first[k]):
        raise ConfigError(f"{own_file.name}: {', '.join(same)} must be this server's own")
    if not own.get("api.revoke_pull_url"):  # the same on every further server, and never empty
        raise ConfigError(f"{own_file.name}: api.revoke_pull_url must be set: tickr-auth does not "
                          "post this server's revoke events")
    try:
        text = overrides.overlaid(base, {key: json.dumps(value) for key, value in own.items()})
    except overrides.OverridesRefused as exc:
        raise ConfigError(f"{own_file.name}: {exc}") from exc
    cfg = loads(text.encode("utf-8"), base_file, root)
    audiences = {cfg.api.remote_signin_audience, cfg.api.web_signin_audience,
                 cfg.api.web_places_proof_audience, cfg.broker_keys.grant_audience}
    if len(audiences) < len(AUDIENCES):
        raise ConfigError(f"{own_file.name}: {', '.join(AUDIENCES)} must all differ")
    settings_from_config(cfg)
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tickr.serverconfig", description=__doc__)
    parser.add_argument("name", help="the server: its file in config/servers without .toml")
    try:
        sys.stdout.write(text_for(parser.parse_args(argv).name))
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
