"""The server's bot restart and start requests: `request-restart` and `request-start`."""

from __future__ import annotations

import json
import os
import stat
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from tickr import config as config_module
from tickr.runtime import restartrequest
from tickr.runtime.__main__ import main
from tickr.runtime.restartrequest import RequestCause, RestartRequestRefused

AT = datetime(2026, 11, 26, 15, 35, 0, tzinfo=UTC)


def test_the_request_holds_its_utc_time_and_cause(tmp_path):
    path = tmp_path / "restart-request"
    restartrequest.write_request(path, AT, "watchdog")
    assert json.loads(path.read_text("utf-8")) == {
        "requested_at": "2026-11-26T15:35:00+00:00", "cause": "watchdog"}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["restart-request"]  # no temp file left


def test_the_write_is_a_rename_of_a_complete_temp_file(tmp_path, monkeypatch):
    path = tmp_path / "restart-request"
    seen = []
    real = os.replace

    def spy(src, dst):
        # The temp file is in the same folder (so the rename is atomic), never named like the
        # request the path unit watches, and already complete when it is renamed.
        seen.append((Path(src).parent, Path(src).name, Path(src).read_text("utf-8")))
        assert not path.exists()
        real(src, dst)

    monkeypatch.setattr(restartrequest.os, "replace", spy)
    restartrequest.write_request(path, AT, "watchdog")
    assert len(seen) == 1
    folder, name, text = seen[0]
    assert folder == tmp_path and name != path.name and name.startswith(".")
    assert text == restartrequest.request_text(AT, "watchdog")


def test_a_later_request_replaces_a_waiting_one(tmp_path):
    path = tmp_path / "restart-request"
    restartrequest.write_request(path, AT, "first")
    restartrequest.write_request(path, AT + timedelta(minutes=1), "second")
    assert json.loads(path.read_text("utf-8"))["cause"] == "second"


def test_a_missing_control_folder_is_refused_and_never_created(tmp_path):
    path = tmp_path / "control" / "restart-request"
    with pytest.raises(RestartRequestRefused) as refused:
        restartrequest.write_request(path, AT, "watchdog")
    assert refused.value.cause is RequestCause.CONTROL_FOLDER_MISSING
    assert not (tmp_path / "control").exists()


@pytest.mark.parametrize("cause", ["", "two words", "line\nbreak", 'quo"te'])
def test_an_unsafe_cause_is_refused(tmp_path, cause):
    with pytest.raises(RestartRequestRefused) as refused:
        restartrequest.write_request(tmp_path / "restart-request", AT, cause)
    assert refused.value.cause is RequestCause.CAUSE_INVALID
    assert list(tmp_path.iterdir()) == []


def test_a_failed_write_is_refused_and_leaves_nothing(tmp_path, monkeypatch):
    def broken(src, dst):
        raise PermissionError("denied")

    monkeypatch.setattr(restartrequest.os, "replace", broken)
    with pytest.raises(RestartRequestRefused) as refused:
        restartrequest.write_request(tmp_path / "restart-request", AT, "watchdog")
    assert refused.value.cause is RequestCause.WRITE_FAILED
    assert list(tmp_path.iterdir()) == []


def test_the_time_must_be_utc():
    with pytest.raises(ValueError):
        restartrequest.request_text(AT.astimezone(timezone(timedelta(hours=-5))), "x")
    with pytest.raises(ValueError):
        restartrequest.request_text(AT.replace(tzinfo=None), "x")


def _set_request_file(config_path: Path, value: str) -> None:
    text = config_path.read_text("utf-8")
    old = 'server_restart_request_file = "control/restart-request"'
    assert old in text
    config_path.write_text(text.replace(old, f"server_restart_request_file = {value!r}".replace(
        "'", '"')), "utf-8")


@pytest.mark.parametrize("value", ["/abs/restart-request", "../restart-request",
                                   "restart-request"])
def test_the_configured_file_must_sit_in_a_folder_inside_data_dir(config_path, value):
    _set_request_file(config_path, value)
    cfg = config_module.load(config_path)
    with pytest.raises(config_module.ConfigError):
        restartrequest.request_path(cfg)


def test_request_restart_command_writes_under_the_data_folder(config_path, capsys):
    cfg = config_module.load(config_path)
    path = cfg.root / cfg.run.data_dir / "control" / "restart-request"
    path.parent.mkdir(parents=True)
    assert main(["--config", str(config_path), "request-restart", "--cause", "watchdog"]) == 0
    row = json.loads(capsys.readouterr().out.strip())
    assert row["record"] == "request-restart" and row["requested"] is True
    assert json.loads(path.read_text("utf-8"))["cause"] == "watchdog"


def test_request_restart_command_refuses_without_the_control_folder(config_path, capsys):
    assert main(["--config", str(config_path), "request-restart", "--cause", "watchdog"]) == 1
    row = json.loads(capsys.readouterr().out.strip())
    assert row["requested"] is False and row["cause"] == "control-folder-missing"


def test_the_shipped_watchdog_restart_command_is_this_request(config_path, capsys):
    """config/bot.toml holds the server's command (the cutover): `python -m tickr.runtime`
    with the bot.toml compose mounts in every container, then request-restart."""
    cfg = config_module.load(config_path)
    command = list(cfg.runtime.watchdog_restart_command)
    assert command[:5] == ["python", "-m", "tickr.runtime", "--config", "/app/config/bot.toml"]
    compose = (Path(__file__).resolve().parents[2] / "ops/docker/compose.yaml").read_text("utf-8")
    assert "target: /app/config/bot.toml" in compose
    path = cfg.root / cfg.run.data_dir / "control" / "restart-request"
    path.parent.mkdir(parents=True)
    assert main(["--config", str(config_path), *command[5:]]) == 0
    assert json.loads(capsys.readouterr().out.strip())["requested"] is True
    assert json.loads(path.read_text("utf-8"))["cause"] == "watchdog"


# The start request (`request-start`, the server's [api] start_bot_command).


def _set_start_file(config_path: Path, value: str) -> None:
    text = config_path.read_text("utf-8")
    old = 'server_start_request_file = "control/start-request"'
    assert old in text
    config_path.write_text(text.replace(old, f"server_start_request_file = {value!r}".replace(
        "'", '"')), "utf-8")


@pytest.mark.parametrize("value", ["/abs/start-request", "../start-request", "start-request",
                                   "other/start-request", "control/restart-request"])
def test_the_start_file_must_be_another_file_in_the_restart_folder(config_path, value):
    _set_start_file(config_path, value)
    cfg = config_module.load(config_path)
    with pytest.raises(config_module.ConfigError, match="server_start_request_file"):
        restartrequest.start_request_path(cfg)


def test_request_start_command_writes_its_own_file(config_path, capsys):
    cfg = config_module.load(config_path)
    control = cfg.root / cfg.run.data_dir / "control"
    control.mkdir(parents=True)
    assert main(["--config", str(config_path), "request-start", "--cause", "start-bot"]) == 0
    row = json.loads(capsys.readouterr().out.strip())
    assert row["record"] == "request-start" and row["requested"] is True
    assert json.loads((control / "start-request").read_text("utf-8"))["cause"] == "start-bot"
    assert sorted(p.name for p in control.iterdir()) == ["start-request"]  # never a restart


@pytest.mark.parametrize("cause", ["", "two words"])
def test_request_start_command_refuses_an_unsafe_cause(config_path, capsys, cause):
    cfg = config_module.load(config_path)
    control = cfg.root / cfg.run.data_dir / "control"
    control.mkdir(parents=True)
    assert main(["--config", str(config_path), "request-start", "--cause", cause]) == 1
    row = json.loads(capsys.readouterr().out.strip())
    assert row["requested"] is False and row["cause"] == "cause-invalid"
    assert list(control.iterdir()) == []


def test_request_start_command_refuses_without_the_control_folder(config_path, capsys):
    assert main(["--config", str(config_path), "request-start", "--cause", "start-bot"]) == 1
    row = json.loads(capsys.readouterr().out.strip())
    assert row["requested"] is False and row["cause"] == "control-folder-missing"


def test_the_shipped_start_bot_command_is_this_request(config_path, capsys):
    """config/bot.toml holds the server's Start (the cutover): `python -m tickr.runtime` with
    the bot.toml compose mounts in every container, then request-start with cause start-bot."""
    cfg = config_module.load(config_path)
    command = list(cfg.api.start_bot_command)
    assert command == ["python", "-m", "tickr.runtime", "--config", "/app/config/bot.toml",
                       "request-start", "--cause", "start-bot"]
    path = cfg.root / cfg.run.data_dir / "control" / "start-request"
    path.parent.mkdir(parents=True)
    assert main(["--config", str(config_path), *command[5:]]) == 0
    assert json.loads(capsys.readouterr().out.strip())["requested"] is True
    assert json.loads(path.read_text("utf-8"))["cause"] == "start-bot"


# ---------------------------------------------------------------- the restart unit's day check


def test_a_request_from_todays_new_york_day_is_acted_on():
    text = restartrequest.request_text(AT, "watchdog")
    later = AT + timedelta(hours=8)  # 23:35 ET, still the same New York day
    assert restartrequest.check_today(text, later) == \
        "requested 2026-11-26T15:35:00+00:00 (watchdog)"


@pytest.mark.parametrize("now", [
    AT + timedelta(days=1),                       # the next day (a path unit reset the next day)
    datetime(2026, 11, 27, 5, 0, tzinfo=UTC),      # 00:00 ET of the next New York day
    AT - timedelta(days=1)])                       # a request dated after the clock
def test_a_request_from_another_new_york_day_is_refused(now):
    text = restartrequest.request_text(AT, "watchdog")
    with pytest.raises(RestartRequestRefused) as caught:
        restartrequest.check_today(text, now)
    assert caught.value.cause is RequestCause.REQUEST_NOT_TODAY
    assert "the bot is left as it is" in str(caught.value)


def test_the_new_york_day_not_the_utc_day_decides():
    # 2026-11-27 03:00 UTC is still 2026-11-26 in New York: the same day as AT.
    text = restartrequest.request_text(AT, "watchdog")
    assert restartrequest.check_today(text, datetime(2026, 11, 27, 3, 0, tzinfo=UTC))


@pytest.mark.parametrize("text", [
    "", "not json", "[]", '{"requested_at": "2026-11-26T15:35:00+00:00"}',
    '{"requested_at": "2026-11-26T15:35:00", "cause": "watchdog"}',          # no zone
    '{"requested_at": "2026-11-26T10:35:00-05:00", "cause": "watchdog"}',    # not UTC
    '{"requested_at": "2026-11-26T15:35:00+00:00", "cause": "two words"}',
    '{"requested_at": "2026-11-26T15:35:00+00:00", "cause": "watchdog", "extra": 1}',
    '{"requested_at": 5, "cause": "watchdog"}'])
def test_anything_but_one_request_line_is_unreadable_and_refused(text):
    with pytest.raises(RestartRequestRefused) as caught:
        restartrequest.check_today(text, AT)
    assert caught.value.cause is RequestCause.REQUEST_UNREADABLE


def test_check_today_command_exits_0_only_for_todays_request(tmp_path, capsys):
    taken = tmp_path / "restart-request.taken"
    taken.write_text(restartrequest.request_text(AT, "watchdog"), "utf-8")
    assert restartrequest.main(["check-today", str(taken)], clock=lambda: AT) == 0
    assert restartrequest.main(["check-today", str(taken)],
                               clock=lambda: AT + timedelta(days=1)) == 1
    assert "refused: request-not-today" in capsys.readouterr().err
    assert restartrequest.main(["check-today", str(tmp_path / "missing")],
                               clock=lambda: AT) == 1
    assert "refused: request-unreadable: FileNotFoundError" in capsys.readouterr().err
    assert restartrequest.main(["check-today"], clock=lambda: AT) == 2


def test_the_module_runs_as_the_restart_unit_calls_it(tmp_path):
    import subprocess
    import sys
    taken = tmp_path / "restart-request.taken"
    now = datetime.now(UTC)
    for at, code in ((now, 0), (now - timedelta(days=2), 1)):
        taken.write_text(restartrequest.request_text(at, "watchdog"), "utf-8")
        done = subprocess.run(
            [sys.executable, "-m", "tickr.runtime.restartrequest", "check-today", str(taken)],
            capture_output=True, text=True, check=False, env={"PATH": "/usr/bin:/bin"})
        assert done.returncode == code, done.stderr
