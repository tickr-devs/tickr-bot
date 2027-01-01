from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

from tickr import cli, overrides
from tickr import config as config_module
from tickr.runtime import __main__ as runtime_main
from tickr.runtime.__main__ import main
from tickr.runtime.preflight import (
    Check,
    CheckName,
    PreflightCause,
    PreflightResult,
    record_path,
)


def _records(out: str) -> list[dict]:
    return [json.loads(line) for line in out.splitlines() if line.startswith("{")]


def test_preflight_failure_alerts_and_returns_1(config_path, capsys):
    # The copied repo has no data folder, so preflight fails on any date.
    assert main(["--config", str(config_path), "preflight"]) == 1
    records = _records(capsys.readouterr().out)
    assert records[0]["record"] == "preflight" and records[0]["cause"] == "data-dir-missing"
    assert records[1]["record"] == "alert" and records[1]["kind"] == "preflight-failed"


def test_preflight_invalid_config_still_alerts(config_path, capsys):
    text = config_path.read_text("utf-8").replace("[risk]", "[riskk]", 1)
    config_path.write_text(text, "utf-8")
    assert main(["--config", str(config_path), "preflight"]) == 2
    records = _records(capsys.readouterr().out)
    assert records[1]["kind"] == "preflight-failed"
    assert records[1]["delivery"] in ("no-notifier", "shown", "failed")


def test_run_bot_refuses_without_command(config_path, capsys):
    assert main(["--config", str(config_path), "run-bot"]) == 2


def test_run_bot_does_not_start_when_preflight_fails(config_path, tmp_path, capsys):
    marker = tmp_path / "started"
    code = main(["--config", str(config_path), "run-bot", "--", sys.executable, "-c",
                 f"open({str(marker)!r}, 'w')"])
    assert code == 1 and not marker.exists()
    alert = _records(capsys.readouterr().out)[-1]
    assert alert["kind"] == "bot-did-not-start"


@pytest.mark.parametrize("command", [["preflight"], ["run-bot", "--", sys.executable, "-c", ""]])
def test_a_start_refused_only_by_the_operators_stop_raises_no_alert(config_path, monkeypatch,
                                                                    capsys, command):
    cfg = config_module.load(config_path)
    check = Check(CheckName.STOP_MARKER, False, "stopped", PreflightCause.STOPPED_BY_OPERATOR)
    result = PreflightResult((check,), session_today=True, environment=cfg.environment_name,
                             config=cfg, config_path=config_path)
    monkeypatch.setattr(runtime_main, "run_preflight", lambda *a, **k: result)
    assert main(["--config", str(config_path), *command]) == 1
    assert [r["record"] for r in _records(capsys.readouterr().out)] == ["preflight"]


def _ready_preflight(monkeypatch, config_path):
    cfg = config_module.load(config_path)
    check = Check(CheckName.CONFIG, True, "ok")
    result = PreflightResult((check,), session_today=True, environment=cfg.environment_name,
                             config=cfg, config_path=config_path)
    monkeypatch.setattr(runtime_main, "run_preflight", lambda *a, **k: result)


def test_run_bot_crash_alerts_and_is_not_relaunched(config_path, monkeypatch, tmp_path, capsys):
    _ready_preflight(monkeypatch, config_path)
    counter = tmp_path / "runs"
    code = main(["--config", str(config_path), "run-bot", "--", sys.executable, "-c",
                 f"open({str(counter)!r}, 'a').write('x'); raise SystemExit(7)"])
    assert code == 7 and counter.read_text() == "x"
    records = _records(capsys.readouterr().out)
    assert records[-2]["record"] == "bot-exit" and records[-2]["return_code"] == 7
    assert records[-1]["kind"] == "bot-crashed"


def test_run_bot_clean_exit(config_path, monkeypatch, capsys):
    _ready_preflight(monkeypatch, config_path)
    assert main(["--config", str(config_path), "run-bot", "--", sys.executable, "-c",
                 "pass"]) == 0
    assert _records(capsys.readouterr().out)[-1]["record"] == "bot-exit"


def test_run_bot_starts_when_only_the_strategy_is_refused(config_path, monkeypatch, tmp_path,
                                                          capsys):
    cfg = config_module.load(config_path)
    checks = (Check(CheckName.CONFIG, True, "ok"),
              Check(CheckName.STRATEGY, False, "needs 5 prior sessions",
                    PreflightCause.STRATEGY_REFUSED))
    result = PreflightResult(checks, session_today=True, environment=cfg.environment_name,
                             config=cfg, config_path=config_path)
    monkeypatch.setattr(runtime_main, "run_preflight", lambda *a, **k: result)
    marker = tmp_path / "started"
    assert main(["--config", str(config_path), "run-bot", "--", sys.executable, "-c",
                 f"open({str(marker)!r}, 'w')"]) == 0
    assert marker.exists()
    alert = next(r for r in _records(capsys.readouterr().out) if r["record"] == "alert")
    assert alert["kind"] == "preflight-failed"


def test_alert_command(config_path, capsys):
    # No notifier here (tests/conftest.py): recorded, but nobody was told, so not 0.
    assert main(["--config", str(config_path), "alert", "bot-crashed", "test"]) == 1
    record = _records(capsys.readouterr().out)[0]
    assert record["kind"] == "bot-crashed" and record["text"] == "test"


def test_token_probe_alerts_when_the_token_waits_for_the_owner(config_path, monkeypatch, capsys):
    from tickr.broker import webull

    cfg = config_module.load(config_path)
    monkeypatch.setattr(webull, "check_token", lambda cfg, on_token_pending: on_token_pending())
    assert runtime_main.TOKEN_PROBE(config_path)(cfg) is None
    (alert,) = _records(capsys.readouterr().out)
    assert alert["record"] == "alert" and alert["kind"] == "token-needs-confirmation"
    assert str(cfg.connection.token_check_duration_seconds) in alert["text"]


def test_token_probe_returns_the_refusal_cause(config_path, monkeypatch, capsys):
    from tickr.broker import webull

    def refuse(cfg, on_token_pending):
        raise webull.AdapterConfigError("token initialisation failed: token create failed")

    monkeypatch.setattr(webull, "check_token", refuse)
    probe = runtime_main.TOKEN_PROBE(config_path)
    cause = probe(config_module.load(config_path))
    assert cause == "token initialisation failed: token create failed"
    monkeypatch.setattr(webull, "check_token", lambda cfg, hook: 1 / 0)
    assert probe(config_module.load(config_path)) == "ZeroDivisionError"
    assert _records(capsys.readouterr().out) == []


def test_preflight_writes_its_record_for_the_apps(config_path, monkeypatch):
    _ready_preflight(monkeypatch, config_path)
    cfg = config_module.load(config_path)
    (cfg.root / cfg.run.data_dir).mkdir(parents=True)
    assert main(["--config", str(config_path), "preflight"]) == 0
    record = json.loads(record_path(cfg).read_text("utf-8"))
    assert record["schema_version"] == 1 and record["job"] == "preflight"
    assert record["outcome"] == "ready" and record["cause"] is None
    assert record["checks"] == [{"name": "config", "passed": True, "cause": None}]
    assert "config_path" not in record and "data_dir" not in record


def test_bot_job_preflight_record_names_its_job(config_path, monkeypatch):
    _ready_preflight(monkeypatch, config_path)
    cfg = config_module.load(config_path)
    (cfg.root / cfg.run.data_dir).mkdir(parents=True)
    assert main(["--config", str(config_path), "run-bot", "--", sys.executable, "-c",
                 "pass"]) == 0
    assert json.loads(record_path(cfg).read_text("utf-8"))["job"] == "bot-start"


def test_real_preflight_record_holds_no_path_or_digest(config_path):
    cfg = config_module.load(config_path)
    data = cfg.root / cfg.run.data_dir
    data.mkdir(parents=True)
    main(["--config", str(config_path), "preflight"])
    text = record_path(cfg).read_text("utf-8")
    record = json.loads(text)
    assert record["checks"] and all(set(c) == {"name", "passed", "cause"} for c in record["checks"])
    for secret_ish in (str(cfg.root), str(data), cfg.digest):
        assert secret_ish not in text


def test_preflight_record_never_creates_the_data_folder(config_path):
    cfg = config_module.load(config_path)
    assert main(["--config", str(config_path), "preflight"]) == 1
    assert not (cfg.root / cfg.run.data_dir).exists()


def test_preflight_record_write_failure_does_not_change_the_outcome(config_path, monkeypatch,
                                                                    capsys):
    _ready_preflight(monkeypatch, config_path)
    cfg = config_module.load(config_path)
    (cfg.root / cfg.run.data_dir).mkdir(parents=True)

    def refuse(path, text):
        raise PermissionError(path)

    monkeypatch.setattr(runtime_main.contract, "write_atomic", refuse)
    assert main(["--config", str(config_path), "preflight"]) == 0
    records = _records(capsys.readouterr().out)
    assert {"record": "preflight-record-failed", "error": "PermissionError"} in records


def test_any_record_failure_never_stops_the_bot_start(config_path, monkeypatch, tmp_path, capsys):
    _ready_preflight(monkeypatch, config_path)

    def broken(*args):
        raise ValueError("bad record")

    monkeypatch.setattr(runtime_main, "record_text", broken)
    marker = tmp_path / "started"
    cfg = config_module.load(config_path)
    (cfg.root / cfg.run.data_dir).mkdir(parents=True)
    assert main(["--config", str(config_path), "run-bot", "--", sys.executable, "-c",
                 f"open({str(marker)!r}, 'w')"]) == 0
    assert marker.exists()
    records = _records(capsys.readouterr().out)
    assert {"record": "preflight-record-failed", "error": "ValueError"} in records


class _Channel:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    def notify(self, title: str, text: str) -> None:
        if self.error is not None:
            raise self.error


def test_a_test_alert_without_telegram_fails_and_names_the_variables(config_path, capsys):
    # tests/conftest.py gives every test no notifier, as a `docker exec` shell has.
    assert main(["--config", str(config_path), "alert", "preflight-failed", "test"]) == 1
    captured = capsys.readouterr()
    assert _records(captured.out)[0]["delivery"] == "no-notifier"
    assert "TICKR_TELEGRAM_BOT_TOKEN" in captured.err and "run --rm preflight" in captured.err


def _channels(monkeypatch, **channels):
    from tickr.runtime.alerts import Channels
    monkeypatch.setattr(runtime_main, "default_notifier",
                        lambda *a, **k: Channels((), tuple(channels.items())))


def test_a_test_alert_telegram_showed_is_0(config_path, monkeypatch, capsys):
    _channels(monkeypatch, telegram=_Channel(), feed=_Channel())
    assert main(["--config", str(config_path), "alert", "preflight-failed", "test"]) == 0
    shown = {r.get("channel") for r in _records(capsys.readouterr().out)
             if r["delivery"] == "shown"}
    assert shown == {"telegram", "feed"}


def test_a_test_alert_with_a_failed_channel_is_1(config_path, monkeypatch, capsys):
    from tickr.runtime.alerts import NotifyError
    _channels(monkeypatch, telegram=_Channel(), push=_Channel(NotifyError("HTTP 410")))
    assert main(["--config", str(config_path), "alert", "preflight-failed", "test"]) == 1


def test_a_test_alert_only_the_feed_showed_is_1(config_path, monkeypatch, capsys):
    from tickr.runtime.alerts import NotifyError
    _channels(monkeypatch, telegram=_Channel(NotifyError("HTTP 401")), feed=_Channel())
    assert main(["--config", str(config_path), "alert", "preflight-failed", "test"]) == 1


def _main_channel(config_path, name):
    text = config_path.read_text("utf-8")
    config_path.write_text(text.replace('main_channel = "telegram"', f'main_channel = "{name}"'),
                           "utf-8")


@pytest.mark.parametrize(("showed", "code"), [("push", 0), ("telegram", 1)])
def test_a_test_alert_counts_only_where_the_main_channel_showed_it(config_path, monkeypatch, showed,
                                                                   code):
    _main_channel(config_path, "push")
    _channels(monkeypatch, **{showed: _Channel(), "feed": _Channel()})
    assert main(["--config", str(config_path), "alert", "preflight-failed", "test"]) == code


def test_a_test_alert_without_the_push_as_the_main_channel_names_its_variables(config_path, capsys):
    _main_channel(config_path, "push")
    assert main(["--config", str(config_path), "alert", "preflight-failed", "test"]) == 1
    names = config_module.load(config_path).alerts
    err = capsys.readouterr().err
    assert names.apns_key_variable in err and names.bot_token_variable not in err


def test_an_unknown_main_channel_is_refused(config_path):
    _main_channel(config_path, "mail")
    with pytest.raises(config_module.ConfigError, match="main_channel must be one of"):
        config_module.load(config_path)


@pytest.mark.parametrize("values", [
    {}, {"risk.max_open_positions": "7", "risk.max_daily_loss_usd": "400"}], ids=["none", "two"])
def test_the_bots_start_names_the_settings_changed_from_the_apps(config_path, monkeypatch, capsys,
                                                                 values):
    from tickr.runtime import service

    class Started(Exception):
        """The start got past the line: the test needs no more of it."""

    def started(cfg):
        raise Started

    root = config_path.parent.parent
    shutil.copy(Path(__file__).resolve().parents[2] / "config" / "settings_schema.toml",
                config_path.parent)
    owner = overrides.location(config_path.read_bytes(), root)
    owner.parent.mkdir(parents=True, exist_ok=True)
    if values:
        owner.write_text(overrides.text_of(values), "utf-8")
    monkeypatch.setattr(service, "strategy_id", started)
    with pytest.raises(Started):
        cli._run(config_path)
    line = "settings: changed from the apps, over the config file: "
    shown = [t.removeprefix(line) for t in capsys.readouterr().err.splitlines()
             if t.startswith(line)]
    assert shown == ([", ".join(f"{k} = {values[k]}" for k in sorted(values))] if values else [])
