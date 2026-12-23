"""The committed key on its way to the bot's start: the worker's file (broker/keyhandover.py), the
container entrypoint that loads it, and the token's place (broker/webull/keytoken.py)."""

from __future__ import annotations

import os
import subprocess
from dataclasses import astuple, replace
from pathlib import Path

import pytest

from tickr.broker.enrollment import Candidate
from tickr.broker.keyhandover import Handover, HandoverRefused, Names, handed
from tickr.broker.keystore import StoredKey
from tickr.broker.webull import keytoken

NAMES = Names("T_APP_KEY", "T_APP_SECRET", "T_ACCOUNT", "T_TOKEN", "T_GENERATION")
KEY = StoredKey(Candidate("app-$HOME-`id`", 'secret "x" \\ $(id)'), "ACC-1", "TOKEN-1")
ENTRYPOINT = Path(__file__).parents[2] / "ops" / "docker" / "entrypoint.sh"
KEY_NAMES = ",".join(astuple(NAMES))
SHOW = ("for n in T_APP_KEY T_APP_SECRET T_ACCOUNT T_TOKEN T_GENERATION; do "
        'eval "v=\\${$n-unset}"; printf "%s\\n" "$v"; done')


@pytest.fixture
def folder(tmp_path):
    made = tmp_path / "handover"
    made.mkdir(mode=0o750)
    return made


@pytest.fixture
def handover(folder):
    return Handover(folder, "paper", NAMES, folder.stat().st_gid)


def _start(tmp_path, folder, names=("paper.env",), key_names=KEY_NAMES, show=SHOW):
    """What a container's job sees: the env file holds an older key."""
    env_file = tmp_path / "env"
    env_file.write_text("T_APP_KEY='old'\nT_APP_SECRET='old'\nT_ACCOUNT='old'\n")
    return subprocess.run(
        ["sh", str(ENTRYPOINT), "sh", "-c", show], capture_output=True, text=True, check=False,
        env={"PATH": "/usr/bin:/bin", "TICKR_ENV_FILE": str(env_file),
             "TICKR_KEY_FILES": ",".join(str(folder / name) for name in names),
             "TICKR_KEY_NAMES": key_names})


def test_the_start_reads_exactly_the_key_that_was_handed_over(handover, folder, tmp_path):
    handover.give(3, KEY)
    done = _start(tmp_path, folder)
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout.splitlines() == [KEY.candidate.app_key, KEY.candidate.app_secret, "ACC-1",
                                        "TOKEN-1", "3"]
    assert (folder / "paper.env").stat().st_mode & 0o777 == 0o640
    assert [path.name for path in folder.iterdir()] == ["paper.env"]


def test_the_bot_reads_only_the_number_of_the_key_its_next_start_loads(handover, folder):
    assert handed(folder, "paper", NAMES.generation) is None  # no key
    handover.give(3, KEY)
    assert handed(folder, "paper", NAMES.generation) == 3
    assert handed(folder, "other", NAMES.generation) is None
    assert handed(folder, "paper", "T_OTHER") is None
    for text in (b"T_GENERATION='x'\n", b"T_GENERATION=''\n", b"\xff"):
        (folder / "paper.env").write_bytes(text)
        assert handed(folder, "paper", NAMES.generation) is None


def test_a_key_without_a_token_leaves_the_variable_empty(handover, folder, tmp_path):
    handover.give(3, KEY)
    handover.give(4, StoredKey(KEY.candidate, "ACC-2", None))
    assert _start(tmp_path, folder).stdout.splitlines()[2:] == ["ACC-2", "", "4"]


def test_after_a_withdrawal_no_key_at_all_reaches_the_start(handover, folder, tmp_path):
    handover.give(3, KEY)
    handover.withdraw()
    handover.withdraw()  # again does no harm
    done = _start(tmp_path, folder)
    assert done.returncode == 0 and "no broker key was handed over" in done.stderr
    assert done.stdout.splitlines() == ["unset"] * 5  # the env file's older key neither


@pytest.mark.parametrize("first_there", [True, False])
def test_each_environments_key_is_loaded_whether_the_other_is_there_or_not(
        handover, folder, tmp_path, first_there):
    other = Names(*(name.replace("T_", "O_") for name in astuple(NAMES)))
    if first_there:
        handover.give(3, KEY)
    Handover(folder, "other", other, folder.stat().st_gid).give(
        7, StoredKey(KEY.candidate, "ACC-9", "TOKEN-9"))
    done = _start(tmp_path, folder, ("paper.env", "other.env"),
                  ",".join(astuple(NAMES) + astuple(other)), SHOW + "; " + SHOW.replace("T_", "O_"))
    lines = done.stdout.splitlines()
    assert done.returncode == 0 and lines[5:] == [
        KEY.candidate.app_key, KEY.candidate.app_secret, "ACC-9", "TOKEN-9", "7"]
    if first_there:
        assert (lines[2:5], done.stderr) == (["ACC-1", "TOKEN-1", "3"], "")
    else:
        assert lines[:5] == ["unset"] * 5 and f"{folder / 'paper.env'} is missing" in done.stderr


@pytest.mark.parametrize("names", ["", "T_APP_KEY,1X", "T_APP_KEY,X;id"])
def test_a_start_that_cannot_tell_the_keys_variables_is_refused(handover, folder, tmp_path, names):
    handover.give(3, KEY)
    done = _start(tmp_path, folder, key_names=names)
    assert (done.returncode, done.stdout) == (2, "") and "TICKR_KEY_NAMES" in done.stderr


@pytest.mark.parametrize("names", [
    replace(NAMES, token=NAMES.account), replace(NAMES, app_key="X; id"),
    replace(NAMES, app_key="X=1"), replace(NAMES, account=""), replace(NAMES, account="1X"),
    replace(NAMES, account="X\n")])
def test_names_the_shell_would_misread_are_refused(folder, names):
    with pytest.raises(HandoverRefused, match="shell variable names"):
        Handover(folder, "paper", names, 0)


@pytest.mark.parametrize("environment", ["", "../paper", "a b", "paper\n"])
def test_an_environment_that_cannot_name_a_file_is_refused(folder, environment):
    with pytest.raises(HandoverRefused, match="cannot name a file"):
        Handover(folder, environment, NAMES, 0)


@pytest.mark.parametrize("generation,key", [
    (0, KEY), (1, StoredKey(KEY.candidate, "A'; id; '", None)),
    (1, StoredKey(KEY.candidate, "A\nX=1", None)), (1, StoredKey(KEY.candidate, "A", "T'")),
    (1, StoredKey(KEY.candidate, "", None))])
def test_what_the_start_could_misread_is_never_written(handover, folder, generation, key):
    with pytest.raises(HandoverRefused, match="cannot be written"):
        handover.give(generation, key)
    assert list(folder.iterdir()) == []


def test_a_folder_others_can_enter_or_of_another_group_is_refused(folder):
    gid = folder.stat().st_gid
    with pytest.raises(HandoverRefused, match="bot's group"):
        Handover(folder, "paper", NAMES, gid + 1).give(1, KEY)
    folder.chmod(0o755)
    with pytest.raises(HandoverRefused, match="open to every account"):
        Handover(folder, "paper", NAMES, gid).give(1, KEY)
    folder.chmod(0o770)
    with pytest.raises(HandoverRefused, match="group can write"):
        Handover(folder, "paper", NAMES, gid).give(1, KEY)
    assert list(folder.iterdir()) == []


def test_a_folder_that_is_a_link_or_of_another_account_is_refused(handover, folder, tmp_path,
                                                                  monkeypatch):
    link = tmp_path / "link"
    link.symlink_to(folder)
    with pytest.raises(HandoverRefused, match="not a folder"):
        Handover(link, "paper", NAMES, folder.stat().st_gid).give(1, KEY)
    mine = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: mine + 1)
    with pytest.raises(HandoverRefused, match="another account"):
        handover.give(1, KEY)
    assert list(folder.iterdir()) == []


def test_a_failed_write_keeps_the_key_that_was_there_and_names_nothing(handover, folder,
                                                                       monkeypatch):
    handover.give(3, KEY)
    before = (folder / "paper.env").read_bytes()

    def broken(*_args):
        raise OSError(f"no space for {KEY.candidate.app_secret}")

    monkeypatch.setattr(os, "replace", broken)
    with pytest.raises(HandoverRefused, match="could not be handed") as refused:
        handover.give(4, KEY)
    assert refused.value.__context__ is None
    assert (folder / "paper.env").read_bytes() == before
    assert [path.name for path in folder.iterdir()] == ["paper.env"]


def test_the_token_follows_the_generation(tmp_path):
    token = tmp_path / "token.txt"
    keytoken.place(tmp_path, None, "T-0")  # keys from the env file: the folder is the SDK's alone
    assert not token.exists()
    keytoken.place(tmp_path, "1", "T-1")
    assert token.read_text() == "T-1\n0\nNORMAL\n" and token.stat().st_mode & 0o777 == 0o600
    token.write_text("T-1b\n9\nNORMAL\n")  # Webull renewed it
    keytoken.place(tmp_path, "1", "T-1")
    assert token.read_text().startswith("T-1b\n")
    keytoken.place(tmp_path, "2", "T-2")
    assert token.read_text().startswith("T-2\n")
    keytoken.place(tmp_path, "3", "")
    assert not token.exists()


def test_a_start_without_a_generation_drops_the_token_of_the_key_before(tmp_path):
    keytoken.place(tmp_path, "1", "T-1")
    keytoken.place(tmp_path, None, None)
    assert list(tmp_path.iterdir()) == []


def test_a_damaged_marker_is_another_generation(tmp_path):
    keytoken.place(tmp_path, "1", "T-1")
    (tmp_path / keytoken.GENERATION_FILE).write_bytes(b"\xff1")
    keytoken.place(tmp_path, "1", "T-1b")
    assert (tmp_path / "token.txt").read_text().startswith("T-1b\n")
    assert (tmp_path / keytoken.GENERATION_FILE).read_text() == "1"


def test_the_token_is_on_disk_before_its_marker(tmp_path, monkeypatch):
    done = []
    fsync, rename = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (done.append("sync"), fsync(fd)))
    monkeypatch.setattr(os, "replace", lambda a, b: (done.append(Path(b).name), rename(a, b)))
    keytoken.place(tmp_path, "1", "T-1")
    assert done == ["sync", "token.txt", "sync", "sync", "generation", "sync"]


def test_a_start_that_stopped_halfway_places_the_token_again(tmp_path, monkeypatch):
    keytoken.place(tmp_path, "1", "T-1")
    write = keytoken._write

    def only_the_token(path, text):
        if path.name == keytoken.GENERATION_FILE:
            raise OSError("stopped")
        write(path, text)

    monkeypatch.setattr(keytoken, "_write", only_the_token)
    with pytest.raises(OSError, match="stopped"):
        keytoken.place(tmp_path, "2", "T-2")
    monkeypatch.undo()
    keytoken.place(tmp_path, "2", "T-2")
    assert (tmp_path / "token.txt").read_text().startswith("T-2\n")
    assert (tmp_path / keytoken.GENERATION_FILE).read_text() == "2"
