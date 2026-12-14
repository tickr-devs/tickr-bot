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
