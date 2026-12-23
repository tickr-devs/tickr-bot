"""The owner authorization's writer: what it names, and that the gate accepts exactly that."""

import json
import shutil
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tickr import cli, config
from tickr.live import authorize

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)
STATE = "key-state.json"


def _edit(text: str, header: str, *pairs: tuple[str, str]) -> str:
    head, tail = text.split(header, 1)
    for old, new in pairs:
        assert old in tail
        tail = tail.replace(old, new, 1)
    return head + header + tail


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repo whose gated environment is loaded, enabled, and has a committed site key."""
    shutil.copytree(ROOT / "config", tmp_path / "config")
    path = tmp_path / "config" / "bot.toml"
    shipped = config.load(path)
    name = next(n for n, e in shipped.environments.items() if e.requires_owner_authorization)
    folder = tmp_path / "keys"
    folder.mkdir()
    text = path.read_text("utf-8").replace(f'environment = "{shipped.environment_name}"',
                                           f'environment = "{name}"', 1)
    text = text.replace(f'state_dir = "{shipped.broker_keys.state_dir}"',
                        f'state_dir = "{folder}"', 1)
    text = _edit(text, f"[environments.{name}]", ("trading_enabled = false",
                                                 "trading_enabled = true"),
                 ('credential_state_file = ""', f'credential_state_file = "{folder / STATE}"'))
    path.write_text(text, "utf-8")
    cfg = config.load(path)
    monkeypatch.setenv(cfg.environment.generation_variable, "3")
    commit(cfg)
    return cfg


def commit(cfg: config.Config, **changes: object) -> None:
    record = {"format": config.CREDENTIAL_STATE_FORMAT, "environment": cfg.environment_name,
              "owner": "1", "generation": 3, "issued": 3, "account_digest": "ab" * 32,
              "key_last4": "7Q2F", "account_label": "Margin", "pending": None,
              "changing_since": None, **changes}
    Path(cfg.environment.credential_state_file).write_text(json.dumps(record), "utf-8")


def test_the_written_record_opens_the_gate_for_this_key_only(repo):
    assert not config.trading_gate(repo).open
    authorize.write(authorize.draft(repo, repo.environment_name, NOW))
    assert config.trading_gate(repo).open
    path = repo.root / repo.environment.authorization_file
    assert path.stat().st_mode & 0o777 == 0o644
    commit(repo, account_digest="cd" * 32)
    assert not config.trading_gate(repo).open


def test_the_revision_only_rises(repo):
    name = repo.environment_name
    first = authorize.draft(repo, name, NOW)
    authorize.write(first)
    assert authorize.draft(repo, name, NOW - timedelta(days=9)).revision == first.revision + 1
    first.path.unlink()
    assert authorize.draft(repo, name, NOW + timedelta(seconds=1)).revision > first.revision


def test_a_key_that_is_changing_or_missing_cannot_be_authorized(repo):
    for change in ({"pending": "replace"}, {"generation": 0}, {"environment": "elsewhere"}):
        commit(repo, **change)
        with pytest.raises(authorize.AuthorizeRefused):
            authorize.draft(repo, repo.environment_name, NOW)


def test_what_needs_or_can_hold_no_authorization_is_refused(repo):
    name, env = repo.environment_name, repo.environment
    other = next(n for n in repo.environments if n != name)
    for cfg, asked in (
            (repo, "none"), (repo, other),
            *((replace(repo, environments={**repo.environments, name: replace(env, **change)}),
               name) for change in ({"trading_enabled": False}, {"authorization_file": ""},
                                    {"credential_state_file": ""}))):
        with pytest.raises(authorize.AuthorizeRefused):
            authorize.draft(cfg, asked, NOW)


def test_a_damaged_record_is_never_replaced_unseen(repo):
    path = repo.root / repo.environment.authorization_file
    path.parent.mkdir()
    path.write_text("not = = toml", "utf-8")
    with pytest.raises(authorize.AuthorizeRefused, match="unreadable"):
        authorize.draft(repo, repo.environment_name, NOW)


@pytest.mark.parametrize("typed", [True, False])
def test_the_command_writes_only_when_the_name_is_typed(repo, monkeypatch, typed):
    name = repo.environment_name
    monkeypatch.setattr("builtins.input", lambda _: name if typed else "yes")
    code = cli.main(["--config", str(repo.root / "config" / "bot.toml"),
                     "authorize-environment", name])
    assert (code, config.trading_gate(repo).open) == ((0, True) if typed else (1, False))
