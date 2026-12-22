"""api.warm: past days are built ahead, the newest at once and the others in quiet hours."""

from __future__ import annotations

from datetime import date, timedelta

from tickr.api.warm import PastDayWarmer

TODAY = date(2026, 11, 18)
DAYS = [date(2026, 11, 17), date(2026, 11, 16), date(2026, 11, 13)]


class Rig:
    """A warmer over `days`, whose warms and quiet hours the test decides."""

    def __init__(self, days=DAYS, quiet=True, fail=()):
        self.quiet = quiet
        self.kept: set[date] = set()
        self.warmed: list[tuple[date, date]] = []
        self.fail = fail  # days whose build raises
        self.warmer = PastDayWarmer(lambda today: days, lambda day, today: day in self.kept,
                                    self._warm, lambda: self.quiet, (OSError,))
        self.warmer.enabled = True

    def _warm(self, day, today):
        if day in self.fail:
            raise OSError("capture file unreadable")
        self.warmed.append((day, today))
        self.kept.add(day)

    def request(self, today=TODAY):
        self.warmer.on_request(today)
        if self.warmer.thread is not None:
            self.warmer.thread.join()


def test_off_until_enabled():
    rig = Rig()
    rig.warmer.enabled = False
    rig.request()
    assert rig.warmed == [] and rig.warmer.thread is None


def test_every_day_is_built_once_newest_first():
    rig = Rig()
    rig.request()
    rig.request()
    assert rig.warmed == [(d, TODAY) for d in DAYS]


def test_only_the_newest_day_is_built_in_the_trading_day_and_the_rest_after_it():
    rig = Rig(quiet=False)
    rig.request()
    rig.request()
    assert rig.warmed == [(DAYS[0], TODAY)]
    rig.quiet = True
    rig.request()
    assert [d for d, _ in rig.warmed] == DAYS


def test_the_list_stops_when_the_trading_day_starts():
    rig = Rig()
    build = rig.warmer.warm

    def until_the_open(day, today):
        build(day, today)
        rig.quiet = day != DAYS[1]

    rig.warmer.warm = until_the_open
    rig.request()
    assert [d for d, _ in rig.warmed] == DAYS[:2]
    rig.quiet = True
    rig.request()
    assert [d for d, _ in rig.warmed] == DAYS


def test_a_kept_day_is_not_built_again_on_the_next_date():
    rig = Rig()
    rig.request()
    rig.kept.discard(DAYS[1])  # an input of that day changed
    rig.request(TODAY + timedelta(days=1))
    assert rig.warmed[len(DAYS):] == [(DAYS[1], TODAY + timedelta(days=1))]


def test_a_request_while_a_day_is_built_starts_no_second_thread():
    rig = Rig()
    build, threads = rig.warmer.warm, []

    def asked_meanwhile(day, today):
        rig.warmer.on_request(TODAY)
        rig.warmer.on_request(TODAY + timedelta(days=1))
        threads.append(rig.warmer.thread)
        build(day, today)

    rig.warmer.warm = asked_meanwhile
    rig.request()
    assert len(threads) == len(DAYS) and len(set(threads)) == 1


def test_no_past_day_warms_nothing():
    rig = Rig(days=[])
    rig.request()
    rig.request()
    assert rig.warmed == []


def test_a_failed_day_is_logged_never_raised_and_the_next_is_built(capsys):
    rig = Rig(fail=(DAYS[0],))
    rig.request()
    assert [d for d, _ in rig.warmed] == DAYS[1:]
    err = capsys.readouterr().err
    assert f"could not warm past day {DAYS[0].isoformat()}: OSError" in err
    assert "capture file unreadable" not in err  # the exception's text is never logged


def test_days_that_cannot_be_listed_are_logged(capsys):
    rig = Rig()

    def fails(today):
        raise OSError("no such folder")

    rig.warmer.days = fails
    rig.request()
    rig.request()
    err = capsys.readouterr().err
    assert err.count("could not list the past days to build: OSError") == 1
