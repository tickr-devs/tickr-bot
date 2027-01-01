"""The assembled credentials worker (broker/keyprocess.py): real grants, envelopes, sockets, sealed
files and handover, a scripted Webull check, and the bot played by its report."""

from __future__ import annotations

import base64
import io
import json
import os
import signal
import socket
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization

from tickr.broker import keyprocess, keyreport
from tickr.broker.enrollment import BrokerAccount, EnrollmentRefused, TokenState
from tickr.broker.keyentry import Opener
from tickr.broker.keysocket import ANSWER_FORMAT, REQUEST_FORMAT
from tickr.broker.keystate import KeyState
from tickr.config import ConfigError, load

from .test_keyworker import ISSUER, NOW, OPENER, PAIR, RULES, WORKER, Check, Desk, _select

ROOT = Path(__file__).parents[2]
FLAT, HOLDING = True, False


@pytest.fixture
def config(tmp_path, monkeypatch):
    shipped = load(ROOT / "config" / "bot.toml")
    name = shipped.environment_name
    for folder in ("socket", "handover", "report", "store", "data"):
        (tmp_path / folder).mkdir(mode=0o750)
    monkeypatch.setattr(keyprocess.version, "CODE_ROOT", tmp_path)
    (tmp_path / "grant.pem").write_bytes(ISSUER.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    keys = replace(shipped.broker_keys, grant_key_file="grant.pem", reader_uid=os.getuid(),
                   **{f"{f}_dir": str(tmp_path / f)
                      for f in ("socket", "handover", "report", "store")})
    made = replace(
        shipped, root=tmp_path, broker_keys=keys, run=replace(shipped.run, data_dir="data"),
        environments={"paper": replace(shipped.environments[name],
                                       credential_state_file=str(
                                           tmp_path / "data" / "keys.json"))},
        webull_connections={"paper": shipped.webull_connections[name]})
    pem = WORKER.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                               serialization.NoEncryption())
    for variable, value in ((keys.private_key_variable, pem), (keys.data_key_variable, b"d" * 32),
                            (keys.digest_key_variable, b"h" * 32)):
        monkeypatch.setenv(variable, base64.b64encode(value).decode())
    keyprocess.set_up(made, "paper")
    return made


@pytest.fixture
def desk(config):
    return keyprocess.build(config, lambda _name, _candidate: Check())[0][0]


@pytest.fixture
def site():
    return Desk()


@pytest.fixture
def state(config):
    return KeyState(config.root / "data" / "keys.json", "paper")


def _handed(config) -> dict[str, str] | None:
    file = Path(config.broker_keys.handover_dir) / "paper.env"
    if not file.exists():
        return None
    return {n: v.strip("'") for n, v in (line.split("=", 1)
                                         for line in file.read_text().splitlines())}


def _bot(config, generation, issued, flat=HOLDING, account_read=True, now=NOW):
    keyreport.write(Path(config.broker_keys.report_dir), keyreport.KeyReport(
        "paper", generation, account_read, issued, flat, now))


def _enter(desk, site, generation=None):
    """The owner enters a key and picks its account."""
    envelope = site.seal(generation)
    desk.worker.create(site.create(envelope, generation), envelope, NOW)
    desk.round(NOW)
    view = desk.worker.read(site.grant("read"), NOW).attempt
    return _select(desk.worker, site, view, generation)


def _ask(path: Path, action: str, grant: str) -> dict:
    """One request as the API sends it, over the socket the worker opened."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(5)
        conn.connect(str(path))
        conn.sendall(json.dumps({"format": REQUEST_FORMAT, "action": action,
                                 "grant": grant}).encode())
        conn.shutdown(socket.SHUT_WR)
        return json.loads(b"".join(iter(lambda: conn.recv(4096), b"")))


def _sealed(config) -> list[str]:
    return sorted(p.name for p in (Path(config.broker_keys.store_dir) / "paper").iterdir())


def test_the_grant_rules_of_these_tests_are_the_shipped_ones(config):
    keys, api = config.broker_keys, config.api
    assert (api.web_signin_issuer, keys.grant_audience, keys.grant_max_lifetime_seconds,
            keys.read_grant_max_lifetime_seconds, api.remote_signin_clock_skew_seconds) == (
        RULES.issuer, RULES.audience, RULES.max_lifetime_seconds,
        RULES.max_read_lifetime_seconds, RULES.clock_skew_seconds)


def test_broker_grants_follow_the_sites_issuer_not_the_apps(config):
    site, apps = "https://site-issuer.example", "https://app-issuer.example"
    moved = replace(config, api=replace(config.api, web_signin_issuer=site,
                                        remote_signin_issuer=apps))
    built = keyprocess.build(moved, lambda *_: Check())[0][0]
    assert built.worker._rules.issuer == site
    with pytest.raises(ConfigError, match="web_signin_issuer"):
        keyprocess.build(replace(config, api=replace(config.api, web_signin_issuer="")),
                         lambda *_: Check())


def test_a_key_is_handed_over_before_it_is_committed_and_settled_by_the_bot(config, desk, site,
                                                                           state):
    assert _enter(desk, site) == 1
    link, env = config.webull_connections["paper"], config.environments["paper"]
    assert _handed(config) == {
        link.app_key_variable: PAIR["app_key"], link.app_secret_variable: PAIR["app_secret"],
        link.account_variable: "ACC-0001-4821", link.access_token_variable: "TOKEN-1",
        env.generation_variable: "1"}
    desk.round(NOW)
    assert state.read().pending == "replace"  # no bot has shown anything
    _bot(config, 1, 1, account_read=False)
    desk.round(NOW)
    assert state.read().pending == "replace"  # it runs the key but has not read the account
    _bot(config, 1, 1)
    desk.round(NOW)
    assert (state.read().generation, state.read().pending) == (1, None)


def test_a_replacement_waits_for_a_bot_on_the_new_key(config, desk, site, state):
    _enter(desk, site)
    _bot(config, 1, 1)
    desk.round(NOW)
    assert _enter(desk, site, 1) == 2
    _bot(config, 1, 2)
    desk.round(NOW)
    assert state.read().pending == "replace" and _sealed(config) == ["1.key", "2.key"]
    _bot(config, 2, 2)
    desk.round(NOW)
    assert state.read().pending is None and _sealed(config) == ["2.key"]


def test_a_removal_waits_until_the_account_is_flat_after_it_began(config, desk, site, state):
    _enter(desk, site)
    _bot(config, 1, 1, FLAT)
    desk.round(NOW)
    desk.worker.remove(site.grant("remove", generation=1, mode="when_flat"), NOW)
    desk.round(NOW)  # the report is of the change before: entries were open when it was read
    assert state.read().generation == 1
    _bot(config, 1, 2, HOLDING)
    desk.round(NOW)
    assert state.read().generation == 1 and _handed(config) is not None
    _bot(config, 1, 2, FLAT)
    desk.round(NOW)
    assert state.read().generation == 0 and _handed(config) is None
    assert state.read().pending == "remove_when_flat"  # the bot still holds the key
    late = NOW + timedelta(seconds=config.broker_keys.report_max_age_seconds + 1)
    desk.round(late)  # nothing runs it any more
    assert state.read().pending is None and _sealed(config) == []


def test_after_a_restart_the_committed_key_is_handed_over_again(config, desk, site):
    _enter(desk, site)
    before = _handed(config)
    (Path(config.broker_keys.handover_dir) / "paper.env").unlink()  # a reboot: it was in memory
    keyprocess.build(config, lambda *_: Check())[0][0].hand_over()
    assert _handed(config) == before


def test_a_choice_that_could_not_be_committed_gives_the_bot_its_old_key_back(config, desk, site,
                                                                            state, monkeypatch):
    _enter(desk, site)
    _bot(config, 1, 1)
    desk.round(NOW)
    variable = config.environments["paper"].generation_variable

    def broken(*_args):
        raise OSError("no space")

    monkeypatch.setattr(KeyState, "install", broken)
    with pytest.raises(OSError, match="no space"):
        _enter(desk, site, 1)
    assert _handed(config)[variable] == "2"
    desk.round(NOW)
    assert _handed(config)[variable] == "1"


def test_the_running_worker_answers_and_survives_a_failed_round(config, monkeypatch):
    lines: list[str] = []
    [(desk, server)] = keyprocess.build(config, lambda *_: Check(), lines.append)
    stop = threading.Event()
    rounds = []

    def round_(_now):
        if rounds:
            stop.set()  # before the request: a worker that does not answer must not run forever
        rounds.append(None)
        rounds[-1] = _ask(server.path, "read", site.grant("read", iat=now, exp=now + 60))
        if len(rounds) == 1:
            raise RuntimeError(PAIR["app_secret"])

    site, now = Desk(), int(datetime.now(UTC).timestamp())
    monkeypatch.setattr(desk, "round", round_)
    keyprocess.run([(desk, server)], stop, 0, lines.append)
    nothing = {"format": ANSWER_FORMAT, "attempt": None, "generation": None, "pending": None}
    assert rounds == [nothing, nothing]
    assert lines == ["broker keys: a round failed (RuntimeError)\n"]


def test_nothing_starts_until_an_environment_takes_keys_from_the_site(config):
    shipped = replace(config, environments={"paper": replace(config.environments["paper"],
                                                             credential_state_file="")})
    unkeyed = replace(config, broker_keys=replace(config.broker_keys, grant_key_file=""))
    for wrong in (shipped, unkeyed):
        with pytest.raises(ConfigError, match="takes broker keys"):
            keyprocess.build(wrong, lambda *_: Check())


@pytest.mark.parametrize("value", [None, "", "not base64!", base64.b64encode(b"short").decode()])
def test_an_unusable_secret_is_named_never_shown(config, monkeypatch, value):
    name = config.broker_keys.data_key_variable
    monkeypatch.delenv(name) if value is None else monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError) as refused:
        keyprocess.build(config, lambda *_: Check())
    assert str(refused.value) == f"{name} is not set to a usable value"


def test_new_keys_are_usable_and_written_once(config, tmp_path, monkeypatch, capsys):
    out = tmp_path / "secrets.json"
    keyprocess.new_keys(config, out)
    assert out.stat().st_mode & 0o777 == 0o600 and capsys.readouterr().out == ""
    for name, value in json.loads(out.read_text()).items():
        monkeypatch.setenv(name, value)
    assert keyprocess.build(config, lambda *_: Check())
    assert Opener(keyprocess.secret(config.broker_keys.private_key_variable)).public_key() \
        != OPENER.public_key()
    with pytest.raises(FileExistsError):
        keyprocess.new_keys(config, out)


def test_a_set_up_environment_is_never_set_up_again(config, state):
    before = state.read()
    with pytest.raises(ConfigError, match="set up already"):
        keyprocess.set_up(config, "paper")
    assert state.read() == before
    with pytest.raises(ConfigError, match="names no"):
        keyprocess.set_up(config, "other")


def test_a_set_up_that_failed_can_be_run_again(config, state):
    state_file = config.root / "data" / "keys.json"
    state_file.unlink()
    store = Path(config.broker_keys.store_dir)
    (store / "paper").rmdir()
    store.rmdir()
    with pytest.raises(FileNotFoundError):
        keyprocess.set_up(config, "paper")
    assert not state_file.exists()
    store.mkdir()
    state_file.write_text("left by another set-up")
    with pytest.raises(keyprocess.KeyStateRefused, match="already exists"):
        keyprocess.set_up(config, "paper")
    assert list(store.iterdir()) == []
    state_file.unlink()
    keyprocess.set_up(config, "paper")
    assert state.read().generation == 0


@pytest.mark.parametrize("stored", [True, False])
def test_a_lost_state_is_not_made_again(config, desk, site, stored):
    if stored:
        _enter(desk, site)
    state_file = config.root / "data" / "keys.json"
    state_file.unlink()
    with pytest.raises(ConfigError, match="set up already"):
        keyprocess.set_up(config, "paper")
    assert not state_file.exists()


def _env_file(config, **changed: str | None) -> list[str]:
    """The bot's env file as tickr-secrets writes it, with its other names around the key."""
    link = config.webull_connections["paper"]
    values = {"A_TOKEN": "x", link.app_key_variable: PAIR["app_key"],
              link.app_secret_variable: PAIR["app_secret"],
              link.account_variable: "ANOTHER-ACCOUNT", **changed}
    return [f"{name}='{value}'\n" for name, value in values.items() if value is not None]


class TwoAccounts(Check):
    def accounts(self):
        return [BrokerAccount("ACC-0002-7710", "5XA17710", "Margin", True), *super().accounts()]


def _move(config, ending="4821", check=TwoAccounts, lines=None, said=None, waited=None):
    return keyprocess.move_in(
        config, "paper", ending, _env_file(config) if lines is None else lines,
        lambda *_: check(), ([] if said is None else said).append,
        ([] if waited is None else waited).append)


def test_the_env_files_key_moves_into_the_sealed_store(config, state):
    said, waited = [], []
    assert _move(config, said=said, waited=waited) == 1
    link, env = config.webull_connections["paper"], config.environments["paper"]
    assert _handed(config) == {
        link.app_key_variable: PAIR["app_key"], link.app_secret_variable: PAIR["app_secret"],
        link.account_variable: "ACC-0001-4821", link.access_token_variable: "TOKEN-1",
        env.generation_variable: "1"}
    record = state.read()
    assert (record.owner, record.generation, record.pending, record.key_last4) == (
        "1", 1, "replace", PAIR["app_key"][-4:])
    assert waited == [config.broker_keys.loop_seconds] and len(said) == 1
    assert not any(part in "".join(said) for part in PAIR.values())
    desk = keyprocess.build(config, lambda *_: Check())[0][0]  # the worker started after it
    _bot(config, 1, 1)
    desk.round(NOW)
    assert state.read().pending is None
    with pytest.raises(EnrollmentRefused, match="connected already"):
        _move(config)


@pytest.mark.parametrize(("ending", "refused"), [
    ("0000", "0 of the key's accounts end in 0000: Margin · •••• 7710, Margin · •••• 4821"),
    ("21", "last 4 characters"), (" 482", "last 4 characters"), ("", "last 4 characters")])
def test_a_move_needs_the_ending_of_one_of_the_keys_accounts(config, state, ending, refused):
    with pytest.raises((ConfigError, EnrollmentRefused), match=refused):
        _move(config, ending)
    assert state.read().issued == 0 and _sealed(config) == [] and _handed(config) is None


def test_a_move_that_could_not_store_the_key_can_be_run_again(config, state, monkeypatch):
    with monkeypatch.context() as broken:
        broken.setattr(keyprocess.SealedKeyStore, "put",
                       lambda *_: (_ for _ in ()).throw(OSError("no space")))
        with pytest.raises(EnrollmentRefused, match="could not be stored"):
            _move(config)
    assert (state.read().generation, state.read().pending) == (0, None)
    assert _move(config) == 2  # the number of the failed change is never given out again


def test_a_move_of_a_key_the_broker_refuses_changes_nothing(config, state):
    class Refused(Check):
        def poll(self):
            return TokenState.REFUSED

    with pytest.raises(EnrollmentRefused, match="the broker refused the key"):
        _move(config, check=Refused)
    assert state.read().issued == 0 and _sealed(config) == []


def test_an_env_file_without_a_usable_key_is_refused_by_name_only(config):
    link = config.webull_connections["paper"]
    secret = link.app_secret_variable
    whole = _env_file(config)
    for lines in (_env_file(config, **{secret: None}), _env_file(config, **{secret: ""}),
                  [*whole, *whole], [*_env_file(config, **{secret: None}),
                                     f"{secret}={PAIR['app_secret']}\n"]):
        with pytest.raises(ConfigError, match=f"{secret}|{link.app_key_variable}") as refused:
            _move(config, lines=lines)
        assert not any(part in str(refused.value) for part in PAIR.values())


def test_a_key_moves_only_while_no_worker_runs_and_for_one_owner(config, state):
    [(_, server)] = keyprocess.build(config, lambda *_: Check())
    server.start()
    try:
        with pytest.raises(ConfigError, match="the worker is running"):
            _move(config)
    finally:
        server.stop()
    two = replace(config, api=replace(config.api, remote_signin_accounts=("1", "2")))
    with pytest.raises(ConfigError, match="exactly one owner"):
        _move(two)
    assert state.read().issued == 0


def test_a_socket_left_by_a_killed_worker_does_not_stop_the_move(config):
    [(_, server)] = keyprocess.build(config, lambda *_: Check())
    with socket.socket(socket.AF_UNIX) as left:
        left.bind(str(server.path))
    assert server.path.is_socket()
    assert _move(config) == 1


def test_the_move_command_reads_the_env_file_from_its_input(config, command, monkeypatch, capsys):
    monkeypatch.setattr(keyprocess, "_webull", lambda _config: lambda *_: Check())
    monkeypatch.setattr(keyprocess.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr("sys.stdin", io.StringIO("".join(_env_file(config))))
    assert command("move-in", "paper", "--account-ending", "4821") == 0
    shown = capsys.readouterr()
    assert "generation 1" in shown.out
    assert not any(part in shown.out + shown.err for part in PAIR.values())
    assert command("move-in", "paper", "--account-ending", "4821") == 1
    assert capsys.readouterr().err.count("\n") == 1


@pytest.fixture
def command(config, monkeypatch):
    monkeypatch.setattr(keyprocess, "load", lambda _path: config)
    monkeypatch.setattr(signal, "signal", lambda *_: None)
    return lambda *args: keyprocess.main(list(args))


def test_serve_runs_every_desk_until_told_to_stop(config, command, monkeypatch):
    ran = []
    monkeypatch.setattr(keyprocess, "run", lambda desks, _stop, seconds: ran.append(
        ([server.path.name for _, server in desks], seconds)))
    assert command("serve") == 0
    assert ran == [(["paper.sock"], config.broker_keys.loop_seconds)]


def test_the_public_key_is_printed(command, capsys):
    assert command("public-key") == 0
    assert capsys.readouterr().out.strip() == OPENER.public_key()


def _no_folder(config, _monkeypatch):
    (Path(config.broker_keys.store_dir) / "paper").rmdir()


def _no_socket(config, _monkeypatch):
    (Path(config.broker_keys.socket_dir) / "paper.sock").write_text("not a socket")


def _not_a_key(config, monkeypatch):
    monkeypatch.setenv(config.broker_keys.private_key_variable, base64.b64encode(b"x").decode())


def _bad_grant_key(config, _monkeypatch):
    (config.root / "grant.pem").write_text("not a key")


def _binary_grant_key(config, _monkeypatch):
    (config.root / "grant.pem").write_bytes(b"\x30\x82\xff")


@pytest.mark.parametrize("broken", [_no_folder, _no_socket, _not_a_key, _bad_grant_key,
                                    _binary_grant_key])
def test_a_command_that_cannot_work_says_why_in_one_line(config, command, monkeypatch, capsys,
                                                         broken):
    broken(config, monkeypatch)
    assert command("serve") == 1
    said = capsys.readouterr().err
    assert said.startswith("broker keys: ") and said.count("\n") == 1


def test_an_unreadable_config_is_said_the_same_way(tmp_path, capsys):
    (tmp_path / "bot.toml").write_text("[run]\n")
    assert keyprocess.main(["--config", str(tmp_path / "bot.toml"), "public-key"]) == 1
    assert capsys.readouterr().err.startswith("broker keys: missing sections")
