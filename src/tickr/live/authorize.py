"""Writes the owner authorization of an environment that requires one (`trading_gate`).

It runs on the server from the owner's own terminal session, never in the API or the bot: both
mount the folder read-only, so nothing reachable from outside can write the record. The record
names the committed broker key (owner, account digest, generation) and the fingerprint of every
value no app can change (`config.config_digests`; not which environment runs: the record names its
own), so another key, account or release needs a new
one. It opens no trading by itself: Live is turned on after it, in an app or on the site
(docs/live-control.md).
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from tickr.api.contract import write_atomic
from tickr.calendar import ny_date_of
from tickr.config import (
    AUTHORIZATION_FIELDS,
    AUTHORIZATION_KEY_FIELDS,
    Config,
    CredentialState,
    committed_key,
    config_digests,
)

STATEMENT = "I authorize this bot to trade real money in this environment with this broker key."
FILE_MODE = 0o644  # read by the accounts of the bot and the API; it holds no secret


class AuthorizeRefused(Exception):
    """Nothing was written; the message is the one cause."""


@dataclass(frozen=True)
class Draft:
    """What the owner is asked to approve."""

    path: Path
    key: CredentialState
    config_digest: str
    revision: int
    approved_on: str
    environment: str

    def text(self) -> str:
        values = {"environment": self.environment, "revision": self.revision,
                  "owner": self.key.owner, "account_digest": self.key.account_digest,
                  "generation": self.key.generation, "config_digest": self.config_digest,
                  "approved_on": self.approved_on, "statement": STATEMENT}
        assert set(values) == AUTHORIZATION_FIELDS | AUTHORIZATION_KEY_FIELDS
        return "".join(f"{name} = {json.dumps(value)}\n" for name, value in values.items())


def draft(config: Config, environment: str, now: datetime) -> Draft:
    """The record for the key and configuration in place now, or AuthorizeRefused."""
    env = config.environments.get(environment)
    if env is None:
        raise AuthorizeRefused(f"no environment {environment!r} in the configuration")
    if not env.requires_owner_authorization:
        raise AuthorizeRefused(f"environment {environment!r} needs no owner authorization")
    if not env.authorization_file:
        raise AuthorizeRefused("no authorization_file is set for it")
    if not env.trading_enabled:
        raise AuthorizeRefused("trading is disabled for it in the configuration, and enabling it "
                               "later would void this record")
    if not env.credential_state_file:
        raise AuthorizeRefused("its broker keys are not entered on the site, so no key can be "
                               "named")
    as_loaded = replace(config, run=replace(config.run, environment=environment))
    key = committed_key(as_loaded, env)
    if not isinstance(key, CredentialState):
        raise AuthorizeRefused(key.cause)
    path = config.root / env.authorization_file
    # The clock keeps the number rising even after the file was lost.
    revision = max(_last_revision(path) + 1, int(now.timestamp()))
    return Draft(path, key, config_digests(as_loaded).fixed, revision,
                 ny_date_of(now).isoformat(), environment)


def _last_revision(path: Path) -> int:
    try:
        found = tomllib.loads(path.read_text("utf-8")).get("revision")
    except FileNotFoundError:
        return 0
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise AuthorizeRefused(f"the present record is unreadable ({type(exc).__name__}): look "
                               "at it and remove it first") from exc
    return found if type(found) is int else 0


def write(found: Draft) -> None:
    write_atomic(found.path, found.text())
    found.path.chmod(FILE_MODE)

