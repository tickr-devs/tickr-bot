"""Which container sees which part of the broker keys entered on the site (docs/broker-keys.md):
compose.yaml, its values from render-systemd, the worker's own compose file and the deploy's
broker read."""

from __future__ import annotations

import os
import re
from dataclasses import replace
from pathlib import Path

import pytest

from tickr import config as config_module
from tickr.config import ConfigError, key_variables
from tickr.runtime import systemd

from .test_systemd import _deploy, _nothing_changed

ROOT = Path(__file__).resolve().parents[2]
WHOLE = {"KEYS_STATE", "KEYS_SOCKET", "KEYS_HANDOVER", "KEYS_REPORT"}


@pytest.fixture
def cfg(config_path):
    return config_module.load(config_path)


def _entered(cfg, state: str = "/srv/tickr-keys/state/sandbox.json", name: str = "sandbox"):
    env = replace(cfg.environments[name], credential_state_file=state)
    return replace(cfg, environments={**cfg.environments, name: env})


def _values(cfg) -> dict[str, str]:
    return systemd.compose_values(cfg, "/srv/tickr/data", "registry.example/tickr-bot:abc")


def _block(name: str) -> str:
    """The text of a service or an x- block of compose.yaml."""
    text = (ROOT / "ops/docker/compose.yaml").read_text("utf-8")
    indent = "" if name.startswith("x-") else "  "
    block = re.search(rf"(?ms)^{indent}{name}:[^\n]*\n(.*?)(?=^{indent}[a-z][a-z-]*:|\Z)", text)
    assert block is not None, name
    return block.group(1)


def _mounts(service: str) -> dict[str, bool]:
    """The key folders a service mounts, and whether each is read-only: its own list, or that of
    the first block it merges (YAML replaces a list, never extends it)."""
    block = _block(service)
    if "    volumes:\n" not in block:
        first = re.search(r"<<: (?:\[)?\*([a-z-]+)", block)
        assert first is not None
        block = _block(f"x-{first.group(1)}")
    mounts = {}
    for volume in block.split("- type: ")[1:]:
        named = re.search(r"source: (\$\{TICKR_(KEYS_[A-Z]+):\?[^}]*\})\n", volume)
        if named:
            assert f"target: {named.group(1)}\n" in volume
            assert "create_host_path: ${TICKR_KEYS_OFF:?" in volume
            mounts[named.group(2)] = "read_only: true\n" in volume
    return mounts


def test_the_api_sees_the_socket_and_the_state_but_never_the_key():
    assert _mounts("api") == {"KEYS_SOCKET": True, "KEYS_STATE": True}
    assert "TICKR_KEY_FILES" not in _block("api")


@pytest.mark.parametrize("job", ["preflight", "bot", "watchdog"])
def test_the_jobs_that_use_the_account_get_the_key_and_no_socket(job):
    assert _mounts(job) == {"KEYS_STATE": True, "KEYS_HANDOVER": True, "KEYS_REPORT": False}


@pytest.mark.parametrize("job", ["chart-feed", "backtest-ai", "previous-closes", "maintain",
                                 "nightly-fetch"])
def test_every_other_job_gets_nothing(job):
    assert _mounts(job) == {}


def test_with_the_keys_in_the_env_file_nothing_is_required_or_loaded(cfg):
    values = _values(cfg)
    assert values["TICKR_KEYS_OFF"] == "true"
    assert values["TICKR_KEY_FILES"] == values["TICKR_KEY_NAMES"] == ""
    assert {name for name in WHOLE if values[f"TICKR_{name}"].startswith("/")} == WHOLE


def test_a_key_from_the_site_is_loaded_and_its_folders_are_required(cfg):
    for name in cfg.environments:  # the running one or not: the bot may start in either
        values = _values(_entered(cfg, name=name))
        assert (values["TICKR_KEYS_OFF"], values["TICKR_KEY_FILES"], values["TICKR_KEY_NAMES"]) == (
            "false", f"/run/tickr-keys/handover/{name}.env", ",".join(key_variables(cfg, name)))
    both = cfg
    for name in cfg.environments:
        both = _entered(both, f"/srv/tickr-keys/state/{name}.json", name=name)
    values = _values(both)
    assert values["TICKR_KEY_FILES"].split(",") == [
        f"/run/tickr-keys/handover/{name}.env" for name in cfg.environments]
    assert len(set(values["TICKR_KEY_NAMES"].split(","))) == 5 * len(cfg.environments)


def test_two_environments_never_share_a_key_variable(cfg):
    one, two = cfg.webull_connections
    shared = replace(cfg.webull_connections[two],
                     account_variable=cfg.webull_connections[one].account_variable)
    changed = replace(_entered(cfg), webull_connections={**cfg.webull_connections, two: shared})
    with pytest.raises(ConfigError, match="one variable"):
        _values(changed)


@pytest.mark.parametrize("change", [
    {"report_dir": "/run/tickr-keys/handover"}, {"socket_dir": "run/socket"},
    {"handover_dir": "/"}, {"report_dir": "/run/../report"}, {"state_dir": "/srv/a b"}])
def test_key_folders_that_cannot_be_mounted_apart_are_refused(cfg, change):
    with pytest.raises(ConfigError):
        _values(replace(cfg, broker_keys=replace(cfg.broker_keys, **change)))


def test_no_container_compose_starts_can_gain_rights():
    shared = _block("x-tickr")
    assert "  cap_drop:\n    - ALL\n" in shared
    assert "  security_opt:\n    - no-new-privileges:true\n" in shared
    text = (ROOT / "ops/docker/compose.yaml").read_text("utf-8")
    services = re.findall(r"(?m)^  ([a-z][a-z-]*):\n", text.split("\nservices:\n")[1])
    assert "api" in services and "bot" in services
    for service in services:
        assert re.search(r"<<: (\*tickr|\[.*\*tickr\])\n", _block(service)), service
    for widening in ("privileged:", "cap_add:", "user:"):
        assert not re.search(rf"(?m)^\s*{widening}", text), widening
    assert text.count("cap_drop:") == text.count("security_opt:") == 1


def test_the_worker_runs_apart_from_the_bot_with_the_folders_of_the_config(cfg):
    text = (ROOT / "ops/keys/compose.yaml").read_text("utf-8")
    assert "\nname: tickr-keys\n" in text and "ports:" not in text
    assert "    read_only: true\n" in text and "    cap_drop:\n      - ALL\n" in text
    assert '    user: "${TICKR_KEYS_UID:?' in text
    writable = {re.search(r"target: (\S+)", v).group(1) for v in text.split("- type: ")[1:]
                if "        read_only: true\n" not in v}
    assert writable == {"/srv/tickr-keys", "/run/tickr-keys"}
    keys = cfg.broker_keys
    assert {str(Path(p).parent) for p in (keys.store_dir, keys.state_dir)} == {"/srv/tickr-keys"}
    assert {str(Path(p).parent) for p in (keys.socket_dir, keys.handover_dir,
                                          keys.report_dir)} == {"/run/tickr-keys"}


@pytest.mark.parametrize("service", ["api", "preflight", "bot", "watchdog"])
def test_what_asks_the_gate_reads_the_owner_authorization_and_cannot_write_it(service):
    block = _block(service)
    if "    volumes:\n" not in block:
        block = _block("x-with-key")
    (mount,) = [v for v in block.split("- type: ") if "target: /app/authorization\n" in v]
    assert "source: ${TICKR_AUTHORIZATION_HOST:?" in mount and "read_only: true\n" in mount


def test_the_authorization_folder_is_the_one_the_config_reads(cfg):
    assert _values(cfg)["TICKR_AUTHORIZATION_HOST"] == cfg.runtime.authorization_host_dir
    for folder in ("authorization", "/", "/srv/../x"):
        with pytest.raises(ConfigError, match="authorization_host_dir"):
            _values(replace(cfg, runtime=replace(cfg.runtime, authorization_host_dir=folder)))
    name = next(n for n, e in cfg.environments.items() if e.authorization_file)
    for file in ("data/record.toml", "authorization/x/record.toml", "/authorization/record.toml"):
        moved = replace(cfg.environments[name], authorization_file=file)
        with pytest.raises(ConfigError, match="authorization_file"):
            _values(replace(cfg, environments={**cfg.environments, name: moved}))


KEYS_UID = 4242  # the credentials worker's account; no real one is needed


def _deploy_with_keys(tmp_path, **changed: str):
    """A deploy with keys from the site, whose key folders `stat` shows as the docs' table has them
    but for `changed` (folder name to "uid:gid mode")."""
    own = f"{os.getuid()}:{os.getgid()}"
    shown = {"state": f"{KEYS_UID}:{KEYS_UID} 755", "socket": f"{KEYS_UID}:{os.getgid()} 2750",
             "handover": f"{KEYS_UID}:{os.getgid()} 2750", "report": f"{own} 755", **changed}
    cases = "".join(f"  '%n %u:%g %a /k/{name}') echo '/k/{name} {found}' ;;\n"
                    for name, found in shown.items())
    fake = tmp_path / "bin"
    fake.mkdir(parents=True)
    (fake / "stat").write_text(
        "#!/bin/sh\nshift\ncase \"$*\" in\n"
        f"  '%u /k/state') echo {shown['state'].split(':')[0]} ;;\n"
        f'{cases}  *) exec /usr/bin/stat -c "$@" ;;\nesac\n', "utf-8")
    (fake / "stat").chmod(0o755)
    return _deploy(tmp_path, flat=True, KEY_FILE="/k/handover/sandbox.env",
                   PATH=f"{fake}:/usr/bin:/bin")


def test_the_deploys_broker_read_uses_the_key_the_bot_would(tmp_path):
    (tmp_path / "plain").mkdir()
    assert _deploy(tmp_path / "plain", flat=True).returncode == 0
    log = (tmp_path / "plain" / "docker.log").read_text("utf-8")
    assert "TICKR_KEY_FILES" not in log
    done = _deploy_with_keys(tmp_path / "keys")
    assert done.returncode == 0, done.stderr
    (read,) = [line for line in (tmp_path / "keys" / "docker.log").read_text().splitlines()
               if line.endswith("require-flat")]
    assert "-e TICKR_KEY_FILES=/k/handover/sandbox.env -e TICKR_KEY_NAMES=A,B " in read
    for folder in ("/k/handover", "/k/state"):
        assert f"type=bind,source={folder},target={folder},readonly" in read


@pytest.mark.parametrize("folder", ["state", "socket", "handover"])
def test_a_deploy_refuses_key_folders_docker_made_as_root(tmp_path, folder):
    done = _deploy_with_keys(tmp_path, **{folder: "0:0 755"})
    assert done.returncode == 1
    assert f"refused: keys-folder-unsafe: /k/{folder} must" in done.stderr
    _nothing_changed(tmp_path)
    assert "require-flat" not in (tmp_path / "docker.log").read_text("utf-8")


@pytest.mark.parametrize(("folder", "found"), [
    ("state", f"{os.getuid()}:{os.getgid()} 755"), ("state", f"{KEYS_UID}:{KEYS_UID} 777"),
    ("report", f"{KEYS_UID}:{KEYS_UID} 755"),
    ("handover", f"{KEYS_UID}:{os.getgid()} 750"), ("socket", f"{KEYS_UID}:{KEYS_UID} 2750")])
def test_a_deploy_refuses_a_key_folder_open_to_the_wrong_account(tmp_path, folder, found):
    done = _deploy_with_keys(tmp_path, **{folder: found})
    assert done.returncode == 1 and f"keys-folder-unsafe: /k/{folder} " in done.stderr
    _nothing_changed(tmp_path)
