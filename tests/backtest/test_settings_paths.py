"""The settings files sit next to bot.toml: a tool started from another working folder (the
server image runs its jobs in /app/data) still reads the ones beside the --config it was given."""

from __future__ import annotations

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
