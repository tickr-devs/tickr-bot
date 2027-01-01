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

from tickr.api import revoke
from tickr.api.server import ApiServer, ApiSettings, ConfigError, RevokePull, _write_private

FETCHED = "fetched"  # the outcome logged for a good answer
NO_TOKEN = "no token (run events-token)"  # noqa: S105 - an outcome, not a secret
UNREADABLE = "unreadable answer"
TOKEN_BYTES = 32  # 256 random bits: tickr-auth keeps only its plain SHA-256
SILENT = ("sign-outs and other security changes of the account do not reach this bot "
          "({outcome}); new sign-ins may be refused until they do")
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
        self._good_at = clock()  # when the last good answer came (at first: the start)
        self._silent = False  # whether the silence has been alerted

    def pull_once(self) -> bool:
        """Fetch and apply once; True when the next request, with what to acknowledge, goes now."""
        named = list(self._applied)
        try:
            answer = self._send(self.rules, {"delivered": named, "newest": self._newest})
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
