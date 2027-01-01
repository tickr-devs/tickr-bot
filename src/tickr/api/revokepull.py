"""Revoke events for a bot on another server than tickr-auth: this side fetches them, so neither
server opens a way in for the other. Runs while `[api] revoke_pull_url` is set and the bot takes
sign-ins of an account: with none there is no sign-out to miss (`puller_for`).

Every `[api] revoke_pull_seconds` one POST with the token in `revoke_pull_token_file` names the
events applied since the last answer (`delivered`) and gets those still waiting for this bot's
accounts. Each is applied as the listener applies a posted one (api/revoke.py `take`) and named in
the next request, sent at once unless another could not be applied; until then tickr-auth signs no
grant for its account. The first good answer of a process also holds the newest event of every
account (`newest`), applied before or not, so a bot restored from an older backup gets its floors
back; events are idempotent.

Each answer also says whether a self-service recovery of each account is open (`recoveries`), kept
and alerted as a posted notice (api/revoke.py `take_notice`). One that cannot be kept holds back no
event.

Each request names this bot's broker keys (`keys`, by the key states), unless one cannot be read or
the bot trades with a key that is not entered on the site. While the bot's user is being removed
tickr-auth answers each key with a broker grant to remove it once the account is flat (`removals`,
docs/auth.md "Invites"); it goes to the credentials worker as a page's own removal does
(api/keyrelay.py), and the worker checks it the same way. One that fails is answered with a new
grant at the next fetch, for as long as the key state names no removal under way. A removal under
way is alerted once, also when only the key state tells that the worker took it; one that could not
be handed over for `revoke_pull_alert_seconds` is alerted once too, since the bot goes on buying.
One out of shape is logged and holds back neither an event nor another removal.

A failure is tried again at the next fetch and changes nothing here. stderr gets one line when the
outcome changes, never the token or an answer's content. `revoke_pull_alert_seconds` without one
good answer is alerted once, and so is the return. Only https to the configured url: a redirect is
a failure, so the token goes nowhere else. No error ends the thread.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from tickr.api import keyrelay, revoke
from tickr.api.brokergrant import Action
from tickr.api.contract import BrokerChangeKind
from tickr.api.server import ApiServer, ApiSettings, ConfigError, RevokePull, _write_private
from tickr.broker.keystate import KeyState, KeyStateRefused

FETCHED = "fetched"  # the outcome logged for a good answer
NO_TOKEN = "no token (run events-token)"  # noqa: S105 - an outcome, not a secret
UNREADABLE = "unreadable answer"
TOKEN_BYTES = 32  # 256 random bits: tickr-auth keeps only its plain SHA-256
SILENT = ("sign-outs and other security changes of the account do not reach this bot "
          "({outcome}); new sign-ins may be refused until they do")
REMOVING = ("this bot's user is being removed: it buys no more, and its broker key ({environment}) "
            "is deleted once the account is flat")
STUCK = ("this bot's user is being removed, but the removal of its broker key ({environment}) does "
         "not start ({outcome}); the bot may go on buying until it does")
# The key state's names of a removal under way.
REMOVALS = frozenset({BrokerChangeKind.REMOVE_NOW, BrokerChangeKind.REMOVE_WHEN_FLAT})
TAKEN = "taken"  # the logged outcome of a removal the worker accepted
BACK = "security changes of the account reach this bot again"


class FetchError(Exception):
    """No good answer, and why: `outcome` is one of this module's texts, never the token."""

    def __init__(self, outcome: str) -> None:
        super().__init__(outcome)
        self.outcome = outcome


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        raise urllib.error.URLError("redirect refused")


_OPENER = urllib.request.build_opener(_RefuseRedirects)


def new_token(settings: ApiSettings) -> str:
    """Write a new token for `[api] revoke_pull_url` (0600) and give its SHA-256, which goes into
    tickr-auth's `[bots.<name>] events_token_sha256`; the token itself is never shown."""
    if settings.revoke_pull is None:
        raise ConfigError("[api] revoke_pull_url is empty: this bot fetches no revoke events")
    token = secrets.token_urlsafe(TOKEN_BYTES)
    _write_private(settings.revoke_pull.token_path, token + "\n")
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def fetch(rules: RevokePull, body: dict[str, Any],
          opener: urllib.request.OpenerDirector = _OPENER) -> Any:
    """One request's JSON answer; FetchError when there is none."""
    try:
        token = rules.token_path.read_text("ascii").strip()
    except (OSError, UnicodeDecodeError):
        token = ""
    if not token:
        raise FetchError(NO_TOKEN)
    request = urllib.request.Request(
        rules.url, data=json.dumps(body).encode("ascii"), method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with opener.open(request, timeout=rules.timeout_seconds) as answer:
            raw = answer.read(rules.max_bytes + 1)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise FetchError(f"HTTP {exc.code}") from None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise FetchError(type(exc).__name__) from None
    try:
        if len(raw) <= rules.max_bytes:
            return json.loads(raw)
    except ValueError:
        pass
    raise FetchError(UNREADABLE)


def held_keys(settings: ApiSettings) -> dict[str, dict[str, Any]] | None:
    """Each environment's broker key as the request names it; None when that is not known for
    every key this bot may trade with."""
    if settings.history.environment not in settings.key_states:
        return None
    keys = {}
    for name, path in settings.key_states.items():
        try:
            record = KeyState(path, name).read()
        except KeyStateRefused:
            return None
        keys[name] = {"generation": record.generation or None, "pending": record.pending}
    return keys


class Puller:
    """One background thread fetching and applying events until stopped."""

    def __init__(self, api: ApiServer, rules: RevokePull,
                 send: Callable[[RevokePull, dict[str, Any]], Any] = fetch,
                 log: Callable[[str], object] = sys.stderr.write,
                 alert: Callable[[str], None] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.api = api
        self.rules = rules
        self._send = send
        self._log = log
        self._alert = alert
        self._clock = clock
        self._stop = threading.Event()
        self._applied: list[str] = []  # event ids to acknowledge with the next request
        self._newest = True  # until the first answer: also ask for every account's newest event
        self._last: str | None = None  # the outcome last logged
        self._unkept: str | None = None  # why a recovery notice was last not kept, as logged
        self._misshapen = False  # whether the last removals were out of shape, as logged
        self._removal: dict[str, str] = {}  # each environment's removal: the outcome last logged
        self._due: set[str] = set()  # a grant came, and no removal is known to be under way yet
        self._taken: set[str] = set()  # removals under way and not yet alerted
        self._stuck: dict[str, float] = {}  # since when a removal could not be handed over
        self._stuck_told: set[str] = set()  # those of them already alerted
        self._good_at = clock()  # when the last good answer came (at first: the start)
        self._silent = False  # whether the silence has been alerted

    def pull_once(self) -> bool:
        """Fetch and apply once; True when the next request, with what to acknowledge, goes now."""
        named = list(self._applied)
        keys = held_keys(self.api.settings)
        self._look_for_removals(keys or {})
        try:
            asked = {"delivered": named, "newest": self._newest}
            answer = self._send(self.rules, asked if keys is None else {**asked, "keys": keys})
            events = answer.get("events") if isinstance(answer, dict) else None
            sync = self.api.settings.auth_sync is not None
            if not isinstance(events, list) \
                    or not all(revoke.parse_event(event, sync=sync) for event in events):
                raise FetchError(UNREADABLE)
        except FetchError as exc:
            self._outcome(exc.outcome)
            return False
        self._applied = []
        causes = set()
        for event in events:
            cause = revoke.take(self.api, event)
            if cause is None:
                self._applied.append(event["event_id"])
            else:
                causes.add(cause)
        # Asked again until every newest event is applied: one that was not is in no floor yet.
        self._newest = self._newest and bool(causes)
        self._outcome(f"not applied: {', '.join(sorted(causes))}" if causes else FETCHED)
        self._notices(answer.get("recoveries", []))
        self._removals(answer.get("removals", []), keys or {})
        # With one left over the next request waits its turn: it brings the others here again, so
        # asking at once would never end.
        return bool(self._applied) and not causes

    def _notices(self, said: Any) -> None:
        refused = [revoke.take_notice(self.api, notice)
                   for notice in (said if isinstance(said, list) else [said])]
        unkept = next((r.cause for r in refused if r is not None), None)
        if unkept != self._unkept:
            self._unkept = unkept
            self._log("api revoke fetch: recovery notices "
                      + (f"not kept ({unkept})" if unkept else "kept again") + "\n")

    def _look_for_removals(self, keys: dict[str, dict[str, Any]]) -> None:
        """Learn from the key states which due removal is under way, and alert it. The worker may
        have begun one whatever its last answer was: an earlier grant's was lost, or came late."""
        for name in self._due & keys.keys():
            key = keys[name]
            if key["pending"] in REMOVALS or key == {"generation": None, "pending": None}:
                self._due.discard(name)
                self._taken.add(name)
                self._removal_outcome(name, TAKEN)
        self._tell_taken()

    def _tell_taken(self) -> None:
        for name in sorted(self._taken):
            if self._told(REMOVING.format(environment=name)):
                self._taken.discard(name)

    def _removals(self, said: Any, keys: dict[str, dict[str, Any]]) -> None:
        """Hand each grant to the worker; `keys` are those the request named."""
        rows = said if isinstance(said, list) else [said]
        due = {row["environment"]: row["grant"] for row in rows
               if isinstance(row, dict) and isinstance(row.get("grant"), str)
               and isinstance(row.get("environment"), str) and row["environment"] in keys}
        misshapen = len(due) != len(rows)
        if misshapen != self._misshapen:
            self._misshapen = misshapen
            self._log("api revoke fetch: removals "
                      + ("out of shape" if misshapen else "in shape again") + "\n")
        for name, grant in due.items():
            self._remove_key(name, grant)
        if not misshapen:
            for name in self._stuck.keys() - due.keys():
                self._unstick(name)
            # Named as held with nothing under way, and no grant: tickr-auth wants it gone no more.
            self._due -= {name for name, key in keys.items()
                          if key["pending"] is None and name not in due}
        self._tell_taken()

    def _remove_key(self, environment: str, grant: str) -> None:
        self._due.add(environment)
        web = self.api.settings.web
        relay = None if web is None else web.keys
        if relay is None:
            outcome = "broker keys from the site are off"
        else:
            try:
                answer = keyrelay.relay(relay, {
                    "action": Action.REMOVE, "environment": environment, "grant": grant})
                outcome = TAKEN if answer.refused is None else answer.refused.text
            except (keyrelay.BadKeyRequest, keyrelay.RelayFailed) as failed:
                outcome = failed.cause
        self._removal_outcome(environment, outcome)
        if outcome == TAKEN:
            self._due.discard(environment)
            self._taken.add(environment)
            self._unstick(environment)
            return
        since = self._stuck.setdefault(environment, self._clock())
        if environment not in self._stuck_told \
                and self._clock() - since >= self.rules.alert_seconds \
                and self._told(STUCK.format(environment=environment, outcome=outcome)):
            self._stuck_told.add(environment)

    def _unstick(self, environment: str) -> None:
        self._stuck.pop(environment, None)
        self._stuck_told.discard(environment)

    def _removal_outcome(self, environment: str, outcome: str) -> None:
        if outcome != self._removal.get(environment):
            self._removal[environment] = outcome
            self._log(f"api revoke fetch: removal of the broker key ({environment}): {outcome}\n")

    def _outcome(self, outcome: str) -> None:
        if outcome != self._last:
            self._last = outcome
            self._log(f"api revoke fetch: {outcome}\n")
        if outcome == FETCHED:
            self._good_at = self._clock()
            if self._silent and self._told(BACK):
                self._silent = False
        elif not self._silent and self._clock() - self._good_at >= self.rules.alert_seconds:
            self._silent = self._told(SILENT.format(outcome=outcome))

    def _told(self, text: str) -> bool:
        if self._alert is not None:
            try:
                self._alert(text)
            except Exception as exc:  # noqa: BLE001 - tried again at the next fetch
                self._log(f"api revoke fetch: alert failed ({type(exc).__name__})\n")
                return False
        return True

    def run(self) -> None:
        while not self._stop.is_set():
            again = False
            try:
                again = self.pull_once()
            except Exception as exc:  # noqa: BLE001 - the thread outlives any one failure
                self._outcome(f"failed: {type(exc).__name__}")
            if not again:
                self._stop.wait(self.rules.seconds)

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run, name="revoke-pull", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()


def puller_for(api: ApiServer, alert: Callable[[str], None]) -> Puller | None:
    """The puller this API runs, or None: its events are posted, or it has no sign-in account."""
    rules = api.settings.revoke_pull
    if rules is None or api.settings.signin_rules is None:
        return None
    return Puller(api, rules, alert=alert)
