"""Removing a member whose own bot is on another server (docs/auth.md, "Invites"): the bot is
emptied first and the account closed last, so nobody is left with positions and a broker key that
no one can sign in to.

`begin` marks the account as closing, in the transaction of the owner's confirmation. From then on
nothing is signed that could connect a key or turn Live on; the member still signs in, to see and
sell what is held. The bot reports its broker keys with every fetch of its revoke events
(server._bot_events), and `heard` answers each key with a broker grant to remove it once flat, the
one a member's own removal gets (docs/broker-keys.md): buys stop at once, the positions end by the
bot's rules, the key is deleted. A report with no key and no change under way closes the account
(`close`).

The mark stays after that, so a key that a grant signed just before the removal still connected is
removed too. Inviting the member again ends the mark. A bot that reports no environment at all holds
its key elsewhere: that proves nothing, so its account stays open. Once the operator takes a bot out
of `[bots]`, removing its member again closes the account at once.
"""

from __future__ import annotations

import re
import secrets
from datetime import datetime
from enum import StrEnum
from typing import Any, NamedTuple

from tickr.auth import flows, keygrant
from tickr.auth.config import POSTED, AuthConfig, BotConfig
from tickr.auth.grant import Signer
from tickr.auth.passkey import b64url
from tickr.auth.store import Account, Ceremony, Closing, Refusal, Store, digest

WATCH_REFUSED = "removal_refused"  # an unknown or replaced watch token
UNDER_WAY = "removal_under_way"  # refused while the account is closing
STARTED = "member_removal_started"  # the journal event a removal begins with
REMOVING = frozenset({"remove_now", "remove_when_flat"})  # the key state's names of a removal
PENDING = re.compile(r"[a-z_]{1,32}")  # any change the key state names (fullmatch)


class State(StrEnum):
    """How far a removal is, by the bot's last report."""

    WAITING = "waiting"  # the bot has not taken the removal yet
    CLOSING_POSITIONS = "closing_positions"  # no new buys; the key goes once the account is flat
    DELETING_KEY = "deleting_key"  # no process uses the key any more
    CLOSED = "closed"  # the account is disabled


class Key(NamedTuple):
    """One environment's broker key as the bot reports it."""

    generation: int | None  # None: none is connected
    pending: str | None  # the change under way


def parse(report: Any) -> dict[str, Key] | None:
    """The bot's `keys`: environment to {generation, pending}; None for anything else."""
    if not isinstance(report, dict):
        return None
    keys = {}
    for name, row in report.items():
        if not isinstance(row, dict) or set(row) != {"generation", "pending"} \
                or not keygrant.ENVIRONMENT.fullmatch(name) \
                or not keygrant.generation(row["generation"]):
            return None
        pending = row["pending"]
        if pending is not None and not (isinstance(pending, str) and PENDING.fullmatch(pending)):
            return None
        keys[name] = Key(row["generation"], pending)
    return keys


def possible(cfg: AuthConfig, bot: BotConfig) -> bool:
    """Whether the bot can be told: it reports here, and broker grants are signed."""
    return bot.events_token_sha256 != POSTED and cfg.broker.enabled


def close(work: Ceremony, member: Account, now: datetime) -> None:
    """The removal itself, in the caller's transaction; who may ask for it is checked before."""
    if work.closing(member.id) is not None:
        work.advance_closing(member.id, State.CLOSED, now.isoformat())
    work.disable_account(member.id)
    work.advance(member.id, "member_removed", now)
    work.journal(now, "member_removed", member.id, "ok")


def under_way(work: Ceremony, account_id: str) -> bool:
    found = work.closing(account_id)
    return found is not None and found.state != State.CLOSED


def begin(work: Ceremony, member: Account, owner: Account, now: datetime) -> tuple[str, Closing]:
    """Mark the account as closing; a token that reads how far it is, and how far. Asked again, it
    goes on with the same removal and a new token."""
    token = secrets.token_bytes(flows.PENDING_TOKEN_BYTES)
    closing = Closing(member.id, owner.id, State.WAITING, None)
    if under_way(work, member.id):
        closing = work.closing(member.id)._replace(asked_by=owner.id)
    else:
        work.journal(now, STARTED, member.id, "its bot is emptied first")
    work.set_closing(closing, digest(token))
    return b64url(token), closing


def shown(closing: Closing) -> dict[str, Any]:
    """A removal under way as the two routes answer it."""
    return {"status": "closing", "state": closing.state, "buys_stopped_at": closing.stopped_at}


def heard(store: Store, cfg: AuthConfig, signer: Signer, bot: BotConfig, keys: dict[str, Key],
          now: datetime) -> list[dict[str, str]]:
    """Take the bot's report; the grants it relays to its credentials worker, none unless its
    owner is being removed and broker grants are signed at all."""
    if store.read().closing(bot.owner) is None:
        return []
    with store.ceremony() as work:
        found = work.closing(bot.owner)
        if found is None:
            return []
        state = _state(keys)
        if found.state != State.CLOSED and state != found.state:
            work.advance_closing(bot.owner, state,
                                 None if state == State.WAITING else now.isoformat())
            if state == State.CLOSED:
                close(work, work.account(bot.owner), now)
        due = [(name, key.generation) for name, key in sorted(keys.items())
               if key.generation is not None and key.pending is None] if possible(cfg, bot) else []
        for name, generation in due:
            work.journal_once(now, "broker_removal_signed", bot.owner, f"{name} {generation}",
                              since=STARTED)
    rules = cfg.at(bot.origin).broker
    return [{"environment": name, "grant": signer.broker_grant(
        rules, bot.owner, {"action": "remove", "environment": name, "generation": generation,
                           "mode": "when_flat"}, now)[0]} for name, generation in due]


def _state(keys: dict[str, Key]) -> State:
    left = [key for key in keys.values() if key != Key(None, None)]
    if not keys or any(key.pending not in REMOVING for key in left):
        return State.WAITING  # no report, or a key no removal is under way for yet
    if any(key.generation is not None for key in left):
        return State.CLOSING_POSITIONS
    return State.DELETING_KEY if left else State.CLOSED


def status(store: Store, token: object) -> tuple[Closing, Account, Account]:
    """How far the removal is, the member, and the owner who asked for it."""
    raw = flows.token_of(token)
    work = store.read()
    found = work.closing_watched(digest(raw)) if raw else None
    if found is None:
        raise Refusal(WATCH_REFUSED, "no such removal")
    return found, work.account(found.account), work.account(found.asked_by)
