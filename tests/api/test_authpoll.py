"""The snapshot poller (api/authpoll.py): fetch, apply, log once per outcome."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from tickr import config
from tickr.api import __main__ as cli
from tickr.api import authpoll, authsocket
from tickr.api import authsync as s
from tickr.runtime.alerts import FEED, Alerter, AlertKind, Channels, FeedNotifier

from .test_authsync import ADMIN, FRESH, OWNER, Clock, body, start

AT = datetime(2026, 12, 22, 12, tzinfo=UTC)
CONFIG = config.load(Path(__file__).parents[2] / "config" / "bot.toml").alerts


class Recorder:
    def __init__(self) -> None:
        self.shown: list[tuple[str, str]] = []

    def notify(self, title: str, text: str) -> None:
        self.shown.append((title, text))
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
    polls = [line for line in lines if " tickr.bot " not in line]
    assert polls == ["auth sync: poll failed (RuntimeError)\n",
                     "auth sync: snapshots applied\n",
                     "auth sync: poll failed (RuntimeError)\n"]
    # The standing is checked after the polls that raised too: stale, then reconciled.
    standing = [line.split(" (since")[0] for line in lines if " tickr.bot " in line]
    assert standing == [f"auth sync: {authpoll.STANDING[s.STALE]}",
                        f"auth sync: {authpoll.STANDING[s.READY]}"]


def test_each_change_of_standing_is_alerted_once_by_cause_never_by_account(tmp_path):
    other = "f" * 32
    p, r, lines = poller(tmp_path, [
        authsocket.FetchError(authsocket.UNREACHABLE), body(6, dict([OWNER, ADMIN])),
        body(7, dict([OWNER, ADMIN])), body(8, dict([OWNER])),
        body(9, dict([OWNER]), generation=other)])
    alerts = []
    p._alert = alerts.append
    p._now = lambda: AT
    states = []
    for _ in range(5):
        p.poll_once()
        p.check_standing()
        states.append(r.condition())
    assert [c.state for c in states] == [s.STALE, s.READY, s.READY, s.READY, s.DISTRUSTED]
    assert states[3].blocked == ((s.ACCOUNT_MISSING, 1),)
    assert states[4].cause == s.GENERATION_CHANGED
    since = " (since 2026-12-22T12:00:00.000Z)"
    block = "accounts blocked until an operator clears them: 1 by account_missing"
    # Stale, reconciled again, a new block (led by the block, never "again"), then distrust of
    # the whole checkpoint, kept apart from the account block.
    assert alerts == [
        authpoll.STANDING[s.STALE] + since, authpoll.STANDING[s.READY] + since,
        f"{block}; other tickr.bot sign-ins are reconciled{since}",
        authpoll.STANDING[s.DISTRUSTED].format(cause="generation_changed") + f"; {block}{since}"]
    assert all("'2'" not in a and " 2 " not in a for a in alerts)
    assert lines[-1] == f"auth sync: {alerts[-1]}\n"


def test_a_standing_that_returns_is_alerted_again_through_a_real_alerter(tmp_path):
    """Stale, ready, stale within the repeat window: each change reaches the feed, because
    each text carries its own time."""
    p, r, _ = poller(tmp_path, [body(6, dict([OWNER, ADMIN])), body(7, dict([OWNER, ADMIN]))])
    recorder = Recorder()
    alerter = Alerter(CONFIG, "Tickr", recorder)
    p._alert = lambda text: alerter.alert(AlertKind.AUTH_AUTHORITY, text)
    clock = r._clock
    times = iter([AT + timedelta(seconds=n) for n in range(10)])
    p._now = lambda: next(times)
    p.check_standing()  # stale before any poll
    p.poll_once()
    p.check_standing()  # reconciled
    clock.now += FRESH.max_age_seconds + 1
    p.check_standing()  # stale again, seconds later
    assert [t.split(" (since")[0] for _, t in recorder.shown] == [
        authpoll.STANDING[s.STALE], authpoll.STANDING[s.READY], authpoll.STANDING[s.STALE]]


def test_an_alert_that_raises_is_tried_again_at_the_next_poll(tmp_path):
    p, _, lines = poller(tmp_path, [])
    calls = []

    def alert(text):
        calls.append(text)
        if len(calls) == 1:
            raise OSError("feed")

    p._alert = alert
    assert p.check_standing() is None
    assert lines == ["auth sync: alert failed (OSError)\n"]
    assert p.check_standing() is not None and len(calls) == 2
    assert p.check_standing() is None and len(calls) == 2


def test_run_alerts_even_while_every_poll_raises(tmp_path):
    p, _, lines = poller(tmp_path, [RuntimeError("boom")] * 3)
    alerts = []
    p._alert = alerts.append
    calls = []

    def wait(seconds):
        calls.append(seconds)
        if len(calls) == 3:
            p._stop.set()

    p._stop.wait = wait
    p.run()
    assert len(alerts) == 1 and alerts[0].startswith(authpoll.STANDING[s.STALE])
    assert "auth sync: poll failed (RuntimeError)\n" in lines


def test_a_ready_start_with_a_block_leads_with_the_block_never_again():
    ready = s.Condition(s.READY, None, ((s.VERSION_LOWER, 2),))
    text = authpoll.standing_text(ready)
    assert text.startswith("accounts blocked") and "again" not in text
    assert authpoll.standing_text(s.Condition(s.READY), s.Condition(s.STALE)) \
        == authpoll.STANDING[s.READY]
    assert authpoll.standing_text(s.Condition(s.READY)) == authpoll.RECONCILED


def test_a_start_without_a_checkpoint_alerts_uninitialized_once_and_a_ready_start_nothing(
        tmp_path):
    rules = authpoll.SyncSettings(tmp_path / "none.json", FRESH, SOURCE, 20)
    alerts = []
    empty = authpoll.Poller(s.Reconciler(rules.checkpoint, FRESH, Clock()), rules, [].append,
                            lambda source: body(6, dict([OWNER])), alerts.append)
    for _ in range(3):
        empty.poll_once()
        empty.check_standing()
    assert [a.split(" (since")[0] for a in alerts] == [authpoll.STANDING[s.UNINITIALIZED]]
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


def test_the_api_s_authority_alert_settles_and_logs_sends_under_the_alert_lock(
        tmp_path, capsys):
    """Through the API's own feed-only channels (sent in the background): the next call logs
    the finished send's real outcome, and every alerter call holds the alert lock."""
    import threading
    from types import SimpleNamespace

    path = tmp_path / "alerts.jsonl"
    alerter = Alerter(CONFIG, "Tickr", Channels((), ((FEED, FeedNotifier(path)),)))
    lock = threading.Lock()
    server = SimpleNamespace(alerter=alerter, alert_lock=lock)
    cli.authority_alert(server, "a (since 1)")
    alerter._channels.wait()  # this alerter's background write only
    cli.authority_alert(server, "b (since 2)")
    err = capsys.readouterr().err
    assert "alert auth-authority sending" in err and "alert auth-authority shown" in err
    assert "a (since 1)" in path.read_text("utf-8")

    broken = Alerter(CONFIG, "Tickr",
                     Channels((), ((FEED, FeedNotifier(tmp_path / "missing" / "dir" / "x")),)))
    (tmp_path / "missing").write_text("a file where the folder should be", "utf-8")
    server.alerter = broken
    cli.authority_alert(server, "c (since 3)")
    broken._channels.wait()
    cli.authority_alert(server, "d (since 4)")
    assert "alert auth-authority failed" in capsys.readouterr().err

    held = []

    class Recording:
        def alert(self, kind, text, origin=None):
            held.append(("alert", lock.locked()))
            return alerter.alert(kind, text, origin)

        def completed(self):
            held.append(("completed", lock.locked()))
            return []

    server.alerter = Recording()
    cli.authority_alert(server, "e (since 5)")
    assert held == [("completed", True), ("alert", True), ("completed", True)]
    assert not lock.locked()
