"""Turning live trading on and off from the apps (docs/api.md, docs/live-control.md):

- POST /live-trading/intent asks what the owner is about to confirm: the exact text to sign, made
  for this sign-in and what is in force now. It changes nothing;
- POST /live-trading/confirm brings that text's signature by the device's step-up key, which
  needs Face ID or Touch ID. This is what turns it on, or takes changed money limits;
- POST /live-trading/off needs no confirmation.

The switch itself is live/control.py; the bot follows it (runtime/live_switch.py) and its broker
adapter asks it before every order. This server holds no broker key and sends no order.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path

from tickr import config as config_module
from tickr.api import stepup
from tickr.api.contract import LiveConfirms, LiveIntentV1, LiveLimitsV1, LiveState
from tickr.api.devices import Session as SignIn
from tickr.api.settingsapply import SettingsPaths, next_day_text
from tickr.config import Config, CredentialState, SessionConfig
from tickr.live.control import (
    Authority,
    Cause,
    LiveRefused,
    Session,
    State,
    Store,
    Switch,
    Winding,
    unlike,
)

INTENT_ROUTE = "/live-trading/intent"
CONFIRM_ROUTE = "/live-trading/confirm"
OFF_ROUTE = "/live-trading/off"
ROUTES = (INTENT_ROUTE, CONFIRM_ROUTE, OFF_ROUTE)

# What the owner reads for each refusal; the app has its own words by the code (api/reasons.py).
TEXTS = {
    Cause.NOT_OFF: "live trading is already on",
    Cause.STILL_ENDING: "live trading is still ending for an earlier key, account or "
                        "authorization: ask again once it is off",
    Cause.PENDING: "no valid authorization for live trading with this key",
    Cause.NOT_OWNER: "only the owner can turn live trading on",
    Cause.BELOW_FLOOR: "this sign-in is older than the account's last security change: sign in "
                       "again",
    Cause.UNKNOWN_INTENT: "this confirmation is not known: ask again",
    Cause.INTENT_CLOSED: "this confirmation was already used or replaced: ask again",
    Cause.EXPIRED: "the confirmation came too late: ask again",
    Cause.STALE: "something changed since you looked: ask again",
    Cause.PROOF_USED: "this confirmation was already used or replaced: ask again",
    Cause.PROOF_MISMATCH: "the step-up signature does not verify",
}
NO_KEY = stepup.CAUSE_TEXT[stepup.StepUpCause.KEY_MISSING]


@lru_cache(maxsize=4)  # today's text and the next day's, for the environments of the switch
def _parsed(text: bytes, path: Path, root: Path, environment: str) -> Config:
    return config_module.loads(text, path, root, environment)


@dataclass(frozen=True)
class View:
    """What GET /broker says of one environment."""

    ready: bool  # it can be turned on: a key, and an authorization for it
    state: LiveState
    limits_to_confirm: bool


class LiveTrading:
    """`environments`: those of live/environments.py; `running`: the one this server was started
    in, which is the bot's (`[live] environment_file`). `opening`: the store, opened at the first
    use, so one that cannot be opened (StoreUnusable) refuses that request and nothing else."""

    def __init__(self, opening: Callable[[], Store], paths: SettingsPaths,
                 environments: tuple[str, ...], running: str, lifetime: timedelta, keep: timedelta,
                 opens: Callable[[SessionConfig, datetime], datetime | None]) -> None:
        self._opening = opening
        self._opened: Store | None = None
        self._paths = paths
        self.environments = environments
        self._running = running
        self._lifetime = lifetime
        self._keep = keep
        self._opens = opens  # when the bot's next day starts (api/jobs.py)

    @property
    def _store(self) -> Store:
        if self._opened is None:
            self._opened = self._opening()
        return self._opened

    def _config(self, environment: str) -> Config:
        path, root = self._paths.config_file, self._paths.root
        return _parsed(config_module.effective(path, root), path, root, environment)

    def _next(self, environment: str) -> Config:
        """The config the bot's next day starts with: today's, unless a saved change waits."""
        text = next_day_text(self._paths)
        if text is None:
            raise config_module.ConfigError("the next trading day's limits cannot be told")
        return _parsed(text, self._paths.config_file, self._paths.root, environment)

    def _authority(self, config: Config, following: Config | None) -> Authority:
        """What the bot would trade under. No key or no authorization: `pending`. `following`:
        None where the next day's limits are not asked about."""
        env = config.environment
        limits = config_module.config_digests(config).limits
        after = None if following is None else config_module.config_digests(following).limits
        key = config_module.committed_key(config, env)
        gate = config_module.trading_gate(config, started_now=True)
        known = key if isinstance(key, CredentialState) else CredentialState("", 0, "", "", "")
        return Authority(config.environment_name, known.owner, known.account_digest,
                         known.generation, limits,
                         config_module.authorization_revision(config, env),
                         pending=not gate.open, next_limits_digest=None if after == limits
                         else after)

    def view(self, environment: str) -> View:
        switch = self._store.switch(environment)
        authority = self._authority(self._config(environment), self._next(environment)
                                    if switch.state is State.ON else None)
        state = self._state(switch, authority)
        return View(not authority.pending, state, state is LiveState.LIMITS_CHANGED or (
            switch.state is State.ON and authority.next_limits_digest not in (
                None, switch.limits_digest, switch.next_limits_digest)))

    def _state(self, switch: Switch, authority: Authority) -> LiveState:
        if switch.state is State.OFF:
            return LiveState.OFF
        # The bot winds down within one pass of its loop: said here already.
        why = unlike(switch, authority)
        winding = why if why is Winding.AUTHORITY else switch.winding or why
        if winding is Winding.LIMITS:
            return LiveState.LIMITS_CHANGED
        if winding is not None:
            return LiveState.TURNING_OFF
        return LiveState.ON if self._running == switch.environment else LiveState.STARTING

    def intent(self, environment: str, sign_in: SignIn, now: datetime) -> LiveIntentV1:
        """Raises LiveRefused; ConfigError, sqlite3.Error and StoreUnusable when it cannot be
        told."""
        config, following = self._config(environment), self._next(environment)
        authority = self._authority(config, following)
        intent, switch = self._store.issue(authority, _session(sign_in), now, self._lifetime)
        on = switch.state is State.ON  # maybe the bot did not see today's changed limits yet
        winding = unlike(switch, authority) if on else switch.winding
        confirms = (LiveConfirms.LIMITS if winding is Winding.LIMITS
                    else LiveConfirms.NEXT_LIMITS if on else LiveConfirms.LIVE_ON)
        waits = following if authority.next_limits_digest is not None else None
        asked = [config_module.config_digests(c) for c in (config, waits) if c is not None]
        for found in asked:
            self._store.remember_limits(found.limits, found.limit_values)
        before = {LiveConfirms.LIVE_ON: None,
                  LiveConfirms.LIMITS: self._store.limits(switch.limits_digest),
                  LiveConfirms.NEXT_LIMITS: asked[0].limit_values}[confirms]
        after = asked[-1 if confirms is LiveConfirms.NEXT_LIMITS else 0].limit_values
        return LiveIntentV1(environment, intent.intent_id, confirms,
                            intent.message().decode("ascii"), _limits(config),
                            None if waits is None else _limits(waits),
                            None if waits is None else self._opens(waits.session, now),
                            () if before is None else tuple(sorted(
                                key for key in after if after[key] != before.get(key))),
                            intent.expires_at)

    def confirm(self, environment: str, intent_id: str, signature: str, sign_in: SignIn,
                now: datetime) -> None:
        """Raises like `intent`."""
        authority = self._authority(self._config(environment), self._next(environment))
        done = self._store.commit_native(intent_id, _session(sign_in), _key(sign_in), signature,
                                         authority, now, self._keep)
        if done.outcome != State.ON.value:
            raise LiveRefused(Cause(done.outcome))

    def off(self, environment: str) -> None:
        self._store.off(environment)

    def raise_floor(self, account: str, version: int) -> None:
        """An account-wide security change ends what a sign-in before it turned on."""
        self._store.raise_floor(account, version)


def _key(sign_in: SignIn) -> bytes:
    return stepup.parse_key(sign_in.step_up_key or "")


def _session(sign_in: SignIn) -> Session:
    return Session(sign_in.family, sign_in.account or "",
                   sign_in.security_version or 0, hashlib.sha256(_key(sign_in)).hexdigest())


def _limits(config: Config) -> LiveLimitsV1:
    risk = config.risk
    return LiveLimitsV1(risk.max_daily_loss_usd, risk.position_notional_cap_usd,
                        risk.max_open_positions)
