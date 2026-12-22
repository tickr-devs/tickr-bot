"""The snapshot poller (api/authpoll.py): fetch, apply, log once per outcome."""

from __future__ import annotations

from pathlib import Path

from tickr.api import authpoll, authsocket
from tickr.api import authsync as s

from .test_authsync import ADMIN, FRESH, OWNER, Clock, body, start

SOURCE = authsocket.Source(Path("/run/x/snapshot.sock"), 1501, 2, 1024)


def poller(tmp_path, answers):
    path = tmp_path / "auth-sync.json"
    s.save(path, start())
    clock = Clock()
    reconciler = s.Reconciler(path, FRESH, clock)
    lines = []

    def fetch(source):
        assert source == SOURCE
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    rules = authpoll.SyncSettings(path, FRESH, SOURCE, 20)
    return authpoll.Poller(reconciler, rules, lines.append, fetch), reconciler, lines


def test_an_applied_snapshot_renews_freshness_and_failures_do_not(tmp_path):
    p, r, lines = poller(tmp_path, [
        authsocket.FetchError(authsocket.UNREACHABLE), body(6, dict([OWNER, ADMIN])),
        body(7, dict([OWNER, ADMIN])), "[" * 100_000, authsocket.FetchError(authsocket.TIMEOUT),
        authsocket.FetchError(authsocket.TIMEOUT), body(4, dict([OWNER, ADMIN]))])
    assert p.poll_once() == authsocket.UNREACHABLE and r.refused("1") == s.STALE
    assert p.poll_once() is None and r.refused("1") is None
    assert p.poll_once() is None
    assert p.poll_once() == authpoll.MALFORMED
    assert p.poll_once() == authsocket.TIMEOUT
    assert p.poll_once() == authsocket.TIMEOUT
    assert p.poll_once() == s.SNAPSHOT_OLDER
    # One line per change of outcome, naming only the cause.
    assert lines == ["auth sync: snapshot not applied (snapshot_unreachable)\n",
                     "auth sync: snapshots applied\n",
                     "auth sync: snapshot not applied (snapshot_malformed)\n",
                     "auth sync: snapshot not applied (snapshot_timeout)\n",
                     "auth sync: snapshot not applied (snapshot_older)\n"]


def test_no_error_ends_the_poller_and_a_lasting_one_is_logged_once(tmp_path):
    p, _, lines = poller(tmp_path, [RuntimeError("boom"), RuntimeError("boom"),
                                    body(6, dict([OWNER, ADMIN])), RuntimeError("boom")])
    calls = []

    def wait(seconds):
        calls.append(seconds)
        if len(calls) == 4:
            p.stop()

    p._stop.wait = wait
    p.run()
    assert calls == [20] * 4
    assert lines == ["auth sync: poll failed (RuntimeError)\n",
                     "auth sync: snapshots applied\n",
                     "auth sync: poll failed (RuntimeError)\n"]


def test_each_change_of_standing_is_alerted_once_by_cause_never_by_account(tmp_path):
    other = "f" * 32
    p, r, lines = poller(tmp_path, [
        authsocket.FetchError(authsocket.UNREACHABLE), body(6, dict([OWNER, ADMIN])),
        body(7, dict([OWNER, ADMIN])), body(8, dict([OWNER])),
        body(9, dict([OWNER]), generation=other)])
    alerts = []
    p._alert = alerts.append
    states = []
    for _ in range(5):
        p.poll_once()
        p.check_standing()
        states.append(r.condition())
    assert [c.state for c in states] == [s.STALE, s.READY, s.READY, s.READY, s.DISTRUSTED]
    assert states[3].blocked == ((s.ACCOUNT_MISSING, 1),)
    assert states[4].cause == s.GENERATION_CHANGED
    # Stale, ready, one account blocked (the same "ready" snapshot repeated is not alerted),
    # then distrust of the whole checkpoint, kept apart from the account block.
    assert alerts == [
        authpoll.STANDING[s.STALE], authpoll.STANDING[s.READY],
        authpoll.STANDING[s.READY] + "; accounts blocked until an operator clears them: "
        "1 by account_missing",
        authpoll.STANDING[s.DISTRUSTED].format(cause="generation_changed")
        + "; accounts blocked until an operator clears them: 1 by account_missing"]
    assert all("'2'" not in a and " 2 " not in a for a in alerts)
    assert lines[-1] == f"auth sync: {alerts[-1]}\n"


def test_a_start_without_a_checkpoint_alerts_uninitialized_once_and_a_ready_start_nothing(
        tmp_path):
    rules = authpoll.SyncSettings(tmp_path / "none.json", FRESH, SOURCE, 20)
    alerts = []
    empty = authpoll.Poller(s.Reconciler(rules.checkpoint, FRESH, Clock()), rules, [].append,
                            lambda source: body(6, dict([OWNER])), alerts.append)
    for _ in range(3):
        empty.poll_once()
        empty.check_standing()
    assert alerts == [authpoll.STANDING[s.UNINITIALIZED]]
    (tmp_path / "b").mkdir()
    p, _, _ = poller(tmp_path / "b", [body(6, dict([OWNER, ADMIN]))])
    quiet = []
    p._alert = quiet.append
    p.poll_once()
    assert p.check_standing() is None and quiet == []


def test_an_unreadable_checkpoint_is_its_own_standing(tmp_path):
    path = tmp_path / "auth-sync.json"
    path.write_text("not a checkpoint\n", "ascii")
    r = s.Reconciler(path, FRESH, Clock())
    assert r.condition() == s.Condition(s.UNREADABLE)
    assert authpoll.standing_text(r.condition()) == authpoll.STANDING[s.UNREADABLE]
