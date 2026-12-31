"""tickr.serverconfig: one server's bot.toml, made from the release's file and its own values."""

import shutil
import tomllib
from pathlib import Path

import pytest

from tickr import serverconfig
from tickr.config import ConfigError
from tickr.settings_schema import flatten

ROOT = Path(__file__).resolve().parents[1]
SERVERS = sorted(p.stem for p in (ROOT / serverconfig.FOLDER).glob("*.toml"))


def _values(text: str) -> dict:
    return flatten(tomllib.loads(text))


@pytest.fixture
def release(tmp_path):
    shutil.copytree(ROOT / "config", tmp_path / "config")
    return tmp_path


def _own(release: Path) -> Path:
    return release / serverconfig.FOLDER / "second.toml"


@pytest.mark.parametrize("name", SERVERS)
def test_a_server_differs_from_the_release_only_in_its_own_values(name):
    base = _values((ROOT / "config" / "bot.toml").read_text("utf-8"))
    made = _values(serverconfig.text_for(name, ROOT))
    changed = {k for k in base if made[k] != base[k]}
    assert made.keys() == base.keys()
    assert serverconfig.REQUIRED <= changed <= serverconfig.OWN


def test_no_two_servers_accept_the_same_sign_in():
    texts = [(ROOT / "config" / "bot.toml").read_text("utf-8"),
             *(serverconfig.text_for(name, ROOT) for name in SERVERS)]
    for key in serverconfig.REQUIRED - {"api.remote_signin_accounts"}:
        found = [_values(text)[key] for text in texts]
        assert len(set(found)) == len(found), key
    accounts = [a for text in texts for a in _values(text)["api.remote_signin_accounts"]]
    assert len(set(accounts)) == len(accounts)


@pytest.mark.parametrize("line,refusal", [
    ("[risk]\nmax_open_positions = 99\n", "risk.max_open_positions may not differ"),
    ("[run]\nenvironment = \"production\"\n", "run.environment may not differ"),
    ("[api\n", "not readable as TOML"),
])
def test_a_servers_file_may_change_nothing_else(release, line, refusal):
    with _own(release).open("a", encoding="utf-8") as f:
        f.write(line)
    with pytest.raises(ConfigError, match=refusal):
        serverconfig.text_for("second", release)


@pytest.mark.parametrize("new", ["", 'remote_signin_audience = "https://api.tickr.bot"'])
def test_a_server_must_name_its_own_address(release, new):
    own = _own(release)
    old = 'remote_signin_audience = "https://second.tickr.bot"'
    text = own.read_text("utf-8")
    assert old in text
    own.write_text(text.replace(old, new), "utf-8")
    with pytest.raises(ConfigError, match="api.remote_signin_audience must be this server's own"):
        serverconfig.text_for("second", release)


def test_a_value_the_bot_refuses_is_refused_here(release):
    own = _own(release)
    own.write_text(own.read_text("utf-8").replace("revoke_port = 0", 'revoke_port = "no"'),
                   "utf-8")
    with pytest.raises(ConfigError):
        serverconfig.text_for("second", release)


@pytest.mark.parametrize("name,refusal", [("third", "does not know the server"),
                                          ("../bot", "lowercase"), ("", "lowercase")])
def test_an_unknown_server_is_refused(release, name, refusal):
    with pytest.raises(ConfigError, match=refusal):
        serverconfig.text_for(name, release)


def test_the_command_prints_the_file_or_one_cause(capsys):
    assert serverconfig.main(["second"]) == 0
    assert capsys.readouterr().out == serverconfig.text_for("second", ROOT)
    assert serverconfig.main(["third"]) == 1
    out = capsys.readouterr()
    assert out.out == "" and out.err.startswith("config error: ")
