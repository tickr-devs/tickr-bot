"""The settings files sit next to bot.toml: a tool started from another working folder (the
server image runs its jobs in /app/data) still reads the ones beside the --config it was given."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tickr import config
from tickr.backtest import __main__ as backtest_cli
from tickr.backtest.errors import BacktestError

from .helpers import ROOT


def test_beside_takes_the_given_path_or_the_file_next_to_the_config(tmp_path):
    bot = tmp_path / "etc" / "bot.toml"
    assert config.beside(bot, None, "backtest.toml") == tmp_path / "etc" / "backtest.toml"
    given = tmp_path / "elsewhere.toml"
    assert config.beside(bot, given, "backtest.toml") == given


def test_nightly_reads_the_settings_beside_its_config_from_any_working_folder(
        tmp_path, monkeypatch, capsys):
    seen: list[Path] = []

    def load_settings(path: Path):
        seen.append(path)
        raise BacktestError("stop here")

    monkeypatch.setattr(backtest_cli, "load_settings", load_settings)
    monkeypatch.chdir(tmp_path)  # no config/ here, as in the image's /app/data
    code = backtest_cli.main(["--config", str(ROOT / "config" / "bot.toml"), "nightly",
                              "--out", str(tmp_path / "nightly")])
    assert code == 2 and "stop here" in capsys.readouterr().err
    assert seen == [ROOT / "config" / "backtest.toml"]
    assert seen[0].is_file()


@pytest.mark.parametrize("flag", ["--settings", "--replay-settings"])
def test_a_settings_path_given_on_the_command_line_wins(tmp_path, monkeypatch, capsys, flag):
    monkeypatch.chdir(tmp_path)
    missing = tmp_path / "missing.toml"
    code = backtest_cli.main(["--config", str(ROOT / "config" / "bot.toml"), flag, str(missing),
                              "nightly", "--out", str(tmp_path / "nightly")])
    assert code == 2 and "missing.toml" in capsys.readouterr().err


def _stop_at_load(monkeypatch, module, name: str, error: type[Exception]) -> list[Path]:
    """Replace `module.name` (a settings loader) by one that records the path and refuses."""
    seen: list[Path] = []

    def load(path: Path, *_args):
        seen.append(path)
        raise error("stop here")

    monkeypatch.setattr(module, name, load)
    return seen


def test_the_advisor_reads_both_settings_beside_its_config(tmp_path, monkeypatch, capsys):
    from tickr.advisor import __main__ as advisor_cli
    from tickr.replay.errors import ReplayError
    from tickr.research.errors import ResearchError

    research = _stop_at_load(monkeypatch, advisor_cli, "load_research_settings", ResearchError)
    replay = _stop_at_load(monkeypatch, advisor_cli, "load_settings", ReplayError)
    monkeypatch.chdir(tmp_path)
    bot = str(ROOT / "config" / "bot.toml")
    def client(_settings):  # no model is reached: the loader refuses first
        return object()

    assert advisor_cli.main(["--config", bot, "--days", "2026-12-04"], client) == 2
    assert research == [ROOT / "config" / "research.toml"]
    assert advisor_cli.main(["--config", bot, "--backtest", str(tmp_path / "results"),
                             "--backtest-data", str(tmp_path / "data")], client) == 2
    assert replay == [ROOT / "config" / "replay.toml"]
    assert all(p.is_file() for p in research + replay)
    assert capsys.readouterr().err.count("stop here") == 2


def test_the_replay_reads_its_settings_beside_its_config(tmp_path, monkeypatch, capsys):
    from tickr.replay import __main__ as replay_cli
    from tickr.replay.errors import ReplayError

    seen = _stop_at_load(monkeypatch, replay_cli, "load_settings", ReplayError)
    monkeypatch.chdir(tmp_path)
    code = replay_cli.main(["--config", str(ROOT / "config" / "bot.toml"),
                            "--bars", str(tmp_path / "bars.jsonl"), "--strategy", "x",
                            "--values", str(tmp_path / "values.toml"), "--out", str(tmp_path)])
    assert code == 2 and "stop here" in capsys.readouterr().err
    assert seen == [ROOT / "config" / "replay.toml"]


def test_research_reads_the_replay_settings_beside_its_config(tmp_path, monkeypatch, capsys):
    from tickr.replay.errors import ReplayError
    from tickr.research import __main__ as research_cli

    seen = _stop_at_load(monkeypatch, research_cli, "load_settings", ReplayError)
    monkeypatch.chdir(tmp_path)
    code = research_cli.main(["whatif", "--config", str(ROOT / "config" / "bot.toml"),
                              "--bars", str(tmp_path / "bars.jsonl"), "--out", str(tmp_path),
                              "--decisions", str(tmp_path / "decisions.jsonl")])
    assert code == 2 and "stop here" in capsys.readouterr().err
    assert seen == [ROOT / "config" / "replay.toml"]


@pytest.mark.parametrize(("line", "unfit", "cause"), [
    ("nightly_start_sessions = 20", "nightly_start_sessions = 1", "lab_replay_sessions"),
    ("nightly_min_free_disk_mb = 5000", "nightly_min_free_disk_mb = 1", "min_free_disk_mb"),
])
def test_nightly_refuses_settings_that_do_not_fit_the_bot_before_any_source(
        tmp_path, monkeypatch, capsys, line, unfit, cause):
    monkeypatch.setattr(backtest_cli, "_history", lambda *_a: pytest.fail("a source was built"))
    shipped = (ROOT / "config" / "backtest.toml").read_text("utf-8")
    assert line in shipped
    settings = tmp_path / "backtest.toml"
    settings.write_text(shipped.replace(line, unfit), "utf-8")
    out = tmp_path / "nightly"
    code = backtest_cli.main(["--config", str(ROOT / "config" / "bot.toml"),
                              "--settings", str(settings), "nightly", "--out", str(out)])
    assert code == 2 and f"does not fit {cause}" in capsys.readouterr().err
    assert f"does not fit {cause}" in json.loads((out / "nightly.json").read_text())["cause"]
