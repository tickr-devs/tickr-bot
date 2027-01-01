"""tickr.serverconfig: one server's bot.toml, made from the release's file and its own values."""

import json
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


@pytest.mark.parametrize("name", SERVERS)
def test_every_server_takes_its_broker_key_from_the_site(name):
    """The switch is the release's: a further server never starts with an env file key."""
    base = _values((ROOT / "config" / "bot.toml").read_text("utf-8"))
    made = _values(serverconfig.text_for(name, ROOT))
    switch = ("environments.sandbox.credential_state_file", "api.web_broker_keys_enabled",
              "broker_keys.grant_key_file")
    assert all(base[key] for key in switch)
    assert [made[key] for key in switch] == [base[key] for key in switch]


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


@pytest.mark.parametrize("left_out", [True, False], ids=["left out", "the first server's"])
@pytest.mark.parametrize("key", ["api.remote_signin_audience", "offsite_alarm.telegram_text"])
def test_a_server_must_say_its_own_address_and_alarm_text(release, key, left_out):
    own = _own(release)
    first = _values((release / "config" / "bot.toml").read_text("utf-8"))[key]
    name = key.partition(".")[2]
    lines = own.read_text("utf-8").splitlines()
    (at,) = [i for i, line in enumerate(lines) if line.startswith(f"{name} = ")]
    lines[at] = "" if left_out else f"{name} = {json.dumps(first)}"
    own.write_text("\n".join(lines), "utf-8")
    with pytest.raises(ConfigError, match=f"{key} must be this server's own"):
        serverconfig.text_for("second", release)


@pytest.mark.parametrize("new", ["", 'revoke_pull_url = ""'])
def test_a_server_must_say_where_it_fetches_its_revoke_events(release, new):
    own = _own(release)
    old = 'revoke_pull_url = "https://api.tickr.bot/auth/v1/bot/events"'
    text = own.read_text("utf-8")
    assert old in text
    own.write_text(text.replace(old, new), "utf-8")
    with pytest.raises(ConfigError, match="api.revoke_pull_url must be set"):
        serverconfig.text_for("second", release)


@pytest.mark.parametrize("old,new,refusal", [
    ("revoke_port = 0", 'revoke_port = "no"', "revoke_port"),
    ("revoke_port = 0", "revoke_port = 1979-05-27", "api.revoke_port must be text"),
    ("remote_signin_accounts = []", "remote_signin_accounts = [1979-05-27]",
     "api.remote_signin_accounts must be text"),
    # what the API would refuse at its start, after the release is installed
    ("revoke_port = 0", "revoke_port = 8767", "revoke_port must be 0 or a port of its own"),
    ("web_session_enabled = false", "web_session_enabled = true", "needs remote_signin_accounts"),
    ('bound_session_origin = "https://second.tickr.bot"',
     'bound_session_origin = "https://second.tickr.bot/"', "nothing after it"),
    ('"https://second.tickr.bot/web"', '["https://second.tickr.bot/web"]', "web_signin_audience"),
    ("https://second.tickr.bot/web", "https://second.tickr.bot", "must all differ"),
    ("https://second.tickr.bot/places", "https://second.tickr.bot/web", "must all differ"),
    ("https://second.tickr.bot/broker", "https://second.tickr.bot/web", "must all differ"),
])
def test_a_value_the_bot_refuses_is_refused_here(release, old, new, refusal):
    own = _own(release)
    text = own.read_text("utf-8")
    assert old in text
    own.write_text(text.replace(old, new, 1), "utf-8")
    with pytest.raises(ConfigError, match=refusal):
        serverconfig.text_for("second", release)


@pytest.mark.parametrize("old,new,refusal", [
    ("\n[api]\n", "\n[api\n", "bot.toml"),
    ("\nweb_signin_audience = ", "\n# web_signin_audience = ", "web_signin_audience"),
])
def test_a_broken_base_file_is_one_cause(release, old, new, refusal):
    base = release / "config" / "bot.toml"
    text = base.read_text("utf-8")
    assert text.count(old) == 1
    base.write_text(text.replace(old, new), "utf-8")
    with pytest.raises(ConfigError, match=refusal):
        serverconfig.text_for("second", release)


@pytest.mark.parametrize("name", ["bot.toml", "servers/second.toml"])
def test_a_file_that_cannot_be_read_is_one_cause(release, name):
    path = release / "config" / name
    path.unlink()
    path.mkdir()
    with pytest.raises(ConfigError, match=f"{path.name}: unreadable"):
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
