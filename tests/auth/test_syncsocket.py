"""tickr-auth's half of the snapshot transport (auth/syncsocket.py): the API's uid gets the
store's snapshot; any other peer gets nothing; the socket is made only where it is safe."""

from __future__ import annotations

import json
import os
import socket
import stat
import tomllib
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from tickr.auth import config, syncsocket
from tickr.auth.sync import snapshot

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


@pytest.fixture
def server(cfg, setup, tmp_path):
    store, _ = setup
    folder = tmp_path / "sync"
    folder.mkdir()
    lines: list[str] = []
    rules = replace(cfg.sync, enabled=True, socket_dir=str(folder), reader_uid=os.getuid(),
                    reader_gid=os.stat(folder).st_gid)
    built = syncsocket.SnapshotServer(rules, store, lines.append, lambda: NOW)
    built.lines = lines
    yield built
    built.close()


def ask(path) -> bytes:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(5)
        conn.connect(str(path))
        got = b""
        while chunk := conn.recv(4096):
            got += chunk
        return got


def test_the_api_s_uid_gets_the_snapshot_and_the_socket_is_owner_and_group_only(server, setup):
    server.bind()
    assert stat.S_IMODE(os.stat(server.path).st_mode) == syncsocket.SOCKET_MODE
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.connect(str(server.path))
        server.answer_one()
        got = b""
        while chunk := conn.recv(4096):
            got += chunk
    assert json.loads(got) == snapshot(setup[0], NOW)
    assert server.lines == []


def test_another_uid_is_closed_without_a_byte_and_logged(server):
    server.rules = replace(server.rules, reader_uid=os.getuid() + 1)
    server.bind()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.connect(str(server.path))
        server.answer_one()
        assert conn.recv(4096) == b""
    assert server.lines == [f"auth sync: refused a peer with uid {os.getuid()}\n"]


def test_no_connection_within_the_timeout_answers_nothing(server):
    server.rules = replace(server.rules, answer_timeout_seconds=1)
    server.bind()
    server.answer_one()
    assert server.lines == []


def test_a_stale_socket_is_replaced_and_anything_else_is_refused(server, tmp_path):
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(server.path))
    stale.close()
    server.bind()  # the leftover socket of an earlier run
    server.path.unlink()
    server.path.write_text("not a socket")
    with pytest.raises(syncsocket.SyncSocketError, match="not a socket"):
        server.bind()
    link = tmp_path / "link"
    link.symlink_to(server.rules.socket_dir)
    server.rules = replace(server.rules, socket_dir=str(link))
    with pytest.raises(syncsocket.SyncSocketError, match="not a folder"):
        server.bind()


def test_a_running_server_answers_and_stops(server):
    server.rules = replace(server.rules, answer_timeout_seconds=1)
    thread = server.start()
    assert json.loads(ask(server.path))["accounts"]
    server.stop()
    thread.join(timeout=3)
    assert not thread.is_alive()
    assert not server.path.exists()
    with pytest.raises(FileNotFoundError):
        ask(server.path)


def test_a_socket_outside_the_reader_s_group_is_refused_and_removed(server):
    server.rules = replace(server.rules, reader_gid=server.rules.reader_gid + 1)
    with pytest.raises(syncsocket.SyncSocketError, match="setgid"):
        server.bind()
    assert not server.path.exists()


def test_the_shipped_switch_is_on_and_the_socket_path_is_checked(cfg):
    assert config.load(config.Path(config.__file__).parents[3] / "config" / "auth.toml"
                       ).sync.enabled
    raw = config.tomllib.loads(config.Path(config.__file__).parents[3].joinpath(
        "config", "auth.toml").read_text("utf-8"))
    for key, value, cause in (("socket_dir", "run/sync", "socket_dir"),
                              ("socket_dir", "/run/sync/", "socket_dir"),
                              ("socket_file", "a/b.sock", "socket_file"),
                              ("socket_file", "x" * config.SUN_PATH_MAX, "over")):
        bad = {**raw, "sync": {**raw["sync"], key: value}}
        with pytest.raises(config.ConfigError, match=cause):
            config.parse(bad, cfg.root)


def test_the_uids_match_across_the_two_configs():
    root = config.Path(config.__file__).parents[3]
    auth = config.load(root / "config" / "auth.toml", root=root)
    image = (root / ".github" / "workflows" / "server-image.yml").read_text("utf-8")
    assert f'TICKR_UID: "{auth.sync.reader_uid}"' in image
    assert f'TICKR_GID: "{auth.sync.reader_gid}"' in image
    bot = tomllib.loads((root / "config" / "bot.toml").read_text("utf-8"))
    assert f'TICKR_AUTH_UID: "{bot["api"]["auth_sync_uid"]}"' in image
    assert bot["api"]["auth_sync_socket"] == f"{auth.sync.socket_dir}/{auth.sync.socket_file}"
    assert bot["api"]["auth_sync_enroll_socket"] \
        == f"{auth.sync.socket_dir}/{auth.sync.enroll_socket_file}"
    assert bot["api"]["auth_sync_deployment"] == auth.sync.deployment
    assert bot["api"]["auth_sync_recipient"] == auth.sync.recipient
