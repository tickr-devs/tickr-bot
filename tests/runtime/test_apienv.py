"""The API's own env file on the server: only the listed names, never the bot's whole file."""

from __future__ import annotations

import stat

import pytest

from tickr.runtime import apienv

# Made-up values only.
VALUES = {"KEY": "k", "SECRET": "s 1", "ACCOUNT": "a"}


@pytest.fixture
def values(monkeypatch):
    for name, value in VALUES.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("MISSING", raising=False)


def _run(monkeypatch, tmp_path, listed: str | None) -> int:
    if listed is None:
        monkeypatch.delenv(apienv.NAMES_VARIABLE, raising=False)
    else:
        monkeypatch.setenv(apienv.NAMES_VARIABLE, listed)
    return apienv.main(["--out", str(tmp_path / "env")])


def test_only_the_listed_names_are_written(values, monkeypatch, tmp_path, capsys):
    assert _run(monkeypatch, tmp_path, "KEY,SECRET,MISSING") == 0
    out = tmp_path / "env"
    assert out.read_text("utf-8") == "KEY='k'\nSECRET='s 1'\n"
    assert stat.S_IMODE(out.stat().st_mode) == apienv.FILE_MODE
    assert capsys.readouterr().out == "apienv: 2 of 3 variables written\n"


def test_an_empty_list_writes_an_empty_file(values, monkeypatch, tmp_path):
    assert _run(monkeypatch, tmp_path, "") == 0
    assert (tmp_path / "env").read_text("utf-8") == ""


@pytest.mark.parametrize("listed", [None, "KEY,BAD-NAME", "$(id)", "1KEY"])
def test_a_missing_list_or_a_bad_name_writes_nothing(values, monkeypatch, tmp_path, capsys,
                                                     listed):
    assert _run(monkeypatch, tmp_path, listed) == 1
    assert not (tmp_path / "env").exists()
    assert capsys.readouterr().err.startswith("apienv: ")


@pytest.mark.parametrize("value", ["it's", "two\nlines"])
def test_a_value_the_file_cannot_quote_is_refused_by_name(values, monkeypatch, tmp_path, capsys,
                                                          value):
    monkeypatch.setenv("KEY", value)
    assert _run(monkeypatch, tmp_path, "KEY") == 1
    assert not (tmp_path / "env").exists()
    assert capsys.readouterr().err == "apienv: KEY: value holds a single quote or a newline\n"


def test_a_missing_folder_is_refused(values, monkeypatch, tmp_path):
    monkeypatch.setenv(apienv.NAMES_VARIABLE, "KEY")
    assert apienv.main(["--out", str(tmp_path / "absent" / "env")]) == 1
